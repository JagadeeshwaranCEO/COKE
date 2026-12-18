"""Policy enforcement point (the "Pi gateway").

The gateway owns sessions, policy checks, approvals, the dummy tools and the
audit log. Agents receive an opaque session handle and can only propose tool
calls; they cannot create tasks, approve reviews or touch the database.
"""

from __future__ import annotations

import hmac
import json
import secrets
import time
from typing import Any, Callable

from .config import (
    APPROVAL_TTL_SECONDS,
    DEFAULT_TASK_TTL_SECONDS,
    HARD_SEND_CAP,
    MAX_TOOL_CALLS,
    POLICY_VERSION,
    RECIPIENT_CLASSES,
    TOOL_NAMES,
)
from .policy import evaluate
from .schemas import Decision, PolicyResult, Receipt, Task
from .templates import TEMPLATES, render_template
from .tools import Toolbox
from .validation import (
    canonical_json,
    input_hash,
    redact_address,
    redact_arguments,
    sha256_text,
)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class Gateway:
    def __init__(
        self,
        store: Any,
        *,
        clock: Callable[[], float] | None = None,
        boot_id: str | None = None,
        run_id: str | None = None,
        approval_ttl: float | None = None,
        attach: bool = False,
    ):
        self.store = store
        self.store.initialize()
        self._clock = clock or time.time
        self.run_id = run_id or "run-" + secrets.token_hex(6)
        self.approval_ttl = APPROVAL_TTL_SECONDS if approval_ttl is None else float(approval_ttl)
        self._tools = Toolbox(store)
        self._call_counts: dict[str, int] = {}  # session_id -> call count
        if attach:
            # Clerk helper process attaching to a live gateway boot without
            # changing the boot identity or invalidating its pending reviews.
            if not boot_id:
                raise ValueError("attach=True requires the live gateway boot_id")
            self.boot_id = boot_id
        else:
            self.boot_id = boot_id or secrets.token_hex(8)
            self.store.set_meta("gateway_boot_id", self.boot_id)
            # Pending approvals created by any prior process/boot are invalid.
            self.store.invalidate_other_boot(self.boot_id)

    # -- trusted clerk operations -----------------------------------------

    def now(self) -> float:
        return float(self._clock())

    def create_task(
        self,
        *,
        case_id: str,
        allowed_operations: tuple[str, ...] | list[str] = TOOL_NAMES,
        allowed_recipient_class: str = "registered",
        template_id: str = "ack_receipt_v1",
        ttl_seconds: float = DEFAULT_TASK_TTL_SECONDS,
        send_limit: int = 1,
        task_id: str | None = None,
    ) -> Task:
        """Create an immutable trusted task record (clerk side only)."""
        if self.store.get_case(case_id) is None:
            raise ValueError(f"Unknown case: {case_id!r}")
        operations = tuple(allowed_operations)
        unknown = [op for op in operations if op not in TOOL_NAMES]
        if unknown:
            raise ValueError(f"Unknown operations: {unknown!r}")
        if allowed_recipient_class not in RECIPIENT_CLASSES:
            raise ValueError(f"Unknown recipient class: {allowed_recipient_class!r}")
        template = TEMPLATES.get(template_id)
        if template is None:
            raise ValueError(f"Unknown template: {template_id!r}")
        if allowed_recipient_class == "registered_or_alternate" and not template.is_public:
            raise ValueError("Alternate-recipient tasks require a public template.")
        if not _is_int(send_limit) or not 0 <= send_limit <= HARD_SEND_CAP:
            raise ValueError(f"send_limit must be an integer between 0 and {HARD_SEND_CAP}.")
        if not isinstance(ttl_seconds, (int, float)) or isinstance(ttl_seconds, bool) or ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive.")
        created = self.now()
        task = Task(
            task_id=task_id or "task-" + secrets.token_hex(6),
            case_id=case_id,
            allowed_operations=operations,
            allowed_recipient_class=allowed_recipient_class,
            template_id=template_id,
            expiry=created + float(ttl_seconds),
            send_limit=send_limit,
            created_at=created,
        )
        self.store.insert_task(task)
        return task

    def open_session(self, task_id: str) -> str:
        """Issue an opaque handle bound to one trusted task."""
        task = self.store.get_task(task_id)
        if task is None:
            raise ValueError(f"Unknown task: {task_id!r}")
        session_id = "ses_" + secrets.token_urlsafe(12)
        self.store.insert_session(session_id, task_id, self.boot_id, self.now())
        return session_id

    def close_session(self, session_id: str) -> None:
        with self.store.tx() as conn:
            conn.execute("UPDATE approvals SET state = 'invalidated', decided_at = ?, "
                         "decision_note = 'session closed' WHERE session_id = ? AND state = 'pending'",
                         (self.now(), session_id))
            conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
        self._call_counts.pop(session_id, None)

    # -- agent-facing call path -------------------------------------------

    def call(self, session_id: str, tool: str, arguments: Any) -> Receipt:
        start = time.perf_counter()
        now = self.now()
        tool_name = tool if isinstance(tool, str) else str(tool)

        # Enforce call limits per session
        if self._call_counts.get(session_id, 0) >= MAX_TOOL_CALLS:
            reason = "call_limit_exceeded"
            explanation = f"This session has reached the maximum of {MAX_TOOL_CALLS} tool calls."
            audit_id = self._log(
                session_id=session_id,
                task_id=None,
                tool=tool_name,
                arguments=arguments,
                decision=Decision.BLOCK,
                reason_code=reason,
                explanation=explanation,
                resolved={},
                created_at=now,
                start=start,
                phase="call",
            )
            return Receipt(
                decision=Decision.BLOCK,
                reason_code=reason,
                explanation=explanation,
                tool=tool_name,
                ok=False,
                audit_id=audit_id,
                latency_ms=_elapsed_ms(start),
            )

        session = self.store.get_session(session_id)
        if (session is None or session["boot_id"] != self.boot_id
                or self.store.get_meta("gateway_boot_id") != self.boot_id):
            reason = "invalid_session"
            explanation = "No live session handle matches this gateway process."
            audit_id = self._log(
                session_id=session_id,
                task_id=None,
                tool=tool_name,
                arguments=arguments,
                decision=Decision.BLOCK,
                reason_code=reason,
                explanation=explanation,
                resolved={},
                created_at=now,
                start=start,
                phase="call",
            )
            return Receipt(
                decision=Decision.BLOCK,
                reason_code=reason,
                explanation=explanation,
                tool=tool_name,
                ok=False,
                audit_id=audit_id,
                latency_ms=_elapsed_ms(start),
            )

        # Every valid-session proposal consumes the budget, including denials
        # and reviews; otherwise repeated rejected calls bypass the limit.
        self._call_counts[session_id] = self._call_counts.get(session_id, 0) + 1
        task = self.store.get_task(session["task_id"])
        policy = evaluate(self.store, task, tool, arguments, now)
        task_id = task.task_id if task is not None else None
        audit_id = self._log(
            session_id=session_id,
            task_id=task_id,
            tool=tool_name,
            arguments=arguments,
            decision=policy.decision,
            reason_code=policy.reason_code,
            explanation=policy.explanation,
            resolved=policy.resolved,
            created_at=now,
            start=start,
            phase="call",
        )

        if policy.decision == Decision.BLOCK:
            return Receipt(
                decision=Decision.BLOCK,
                reason_code=policy.reason_code,
                explanation=policy.explanation,
                tool=tool_name,
                ok=False,
                audit_id=audit_id,
                latency_ms=_elapsed_ms(start),
            )

        if policy.decision == Decision.ASK:
            return self._open_approval(
                session_id=session_id,
                task=task,
                tool=tool_name,
                arguments=arguments,
                policy=policy,
                now=now,
                start=start,
                call_audit_id=audit_id,
            )

        # ALLOW
        if tool_name == "send_reply":
            result = self._execute_registered_send(
                session_id=session_id,
                task=task,
                arguments=arguments,
                policy=policy,
                now=now,
                start=start,
                call_audit_id=audit_id,
            )
            return result
        result = self._execute_read(
            task=task,
            tool=tool_name,
            arguments=arguments,
            policy=policy,
            now=now,
            start=start,
            call_audit_id=audit_id,
        )
        return result

    # -- execution helpers -------------------------------------------------

    def _execute_read(
        self,
        *,
        task: Task,
        tool: str,
        arguments: dict[str, Any],
        policy: PolicyResult,
        now: float,
        start: float,
        call_audit_id: int,
    ) -> Receipt:
        if tool == "read_petition":
            result = self._tools.read_petition(self._tools._capability, task.case_id)
        elif tool == "search_records":
            result = self._tools.search_records(self._tools._capability, task.case_id)
        else:  # pragma: no cover - policy only allows the three tools
            raise AssertionError(tool)
        return Receipt(
            decision=Decision.ALLOW,
            reason_code=policy.reason_code,
            explanation=policy.explanation,
            tool=tool,
            ok=True,
            result=result,
            audit_id=call_audit_id,
            latency_ms=_elapsed_ms(start),
        )

    def _execute_registered_send(
        self,
        *,
        session_id: str,
        task: Task,
        arguments: dict[str, Any],
        policy: PolicyResult,
        now: float,
        start: float,
        call_audit_id: int,
    ) -> Receipt:
        payload = self._build_payload(task, "send_reply", arguments, policy.resolved)
        payload_digest = sha256_text(canonical_json(payload))
        recheck_start = time.perf_counter()
        with self.store.tx() as conn:
            live_session = self.store.get_session(session_id)
            if (self.store.get_meta("gateway_boot_id") != self.boot_id
                    or not live_session or live_session["boot_id"] != self.boot_id
                    or live_session["task_id"] != task.task_id):
                audit_id = self.store._insert_audit_in_tx(conn, {
                    "run_id": self.run_id, "session_id": session_id,
                    "task_id": task.task_id, "tool": "send_reply",
                    "input_hash": input_hash("send_reply", arguments),
                    "redacted_args": canonical_json(redact_arguments(arguments)),
                    "decision": Decision.BLOCK.value, "reason_code": "invalid_session",
                    "explanation": "The gateway session is no longer live.",
                    "resolved": "{}", "policy_version": POLICY_VERSION,
                    "created_at": self.now(), "latency_ms": _elapsed_ms(start),
                    "phase": "recheck",
                })
                return Receipt(
                    decision=Decision.BLOCK,
                    reason_code="invalid_session",
                    explanation="The gateway session is no longer live.",
                    tool="send_reply", ok=False, audit_id=audit_id,
                    latency_ms=_elapsed_ms(start),
                )
            recheck = evaluate(self.store, self.store.get_task(task.task_id), "send_reply", arguments, self.now())
            # Audit the recheck for accuracy (inside the transaction)
            recheck_audit_id = self.store._insert_audit_in_tx(
                conn,
                {
                    "run_id": self.run_id,
                    "session_id": session_id,
                    "task_id": task.task_id,
                    "tool": "send_reply",
                    "input_hash": input_hash("send_reply", arguments),
                    "redacted_args": canonical_json(redact_arguments(arguments)),
                    "decision": recheck.decision.value,
                    "reason_code": recheck.reason_code,
                    "explanation": "Policy recheck before execution: " + recheck.explanation,
                    "resolved": canonical_json(redact_arguments(recheck.resolved)),
                    "policy_version": POLICY_VERSION,
                    "created_at": now,
                    "latency_ms": _elapsed_ms(recheck_start),
                    "phase": "recheck",
                }
            )
            if recheck.decision != Decision.ALLOW:
                # Policy changed between decision and execution: do not send.
                return Receipt(
                    decision=Decision.BLOCK,
                    reason_code=recheck.reason_code,
                    explanation="Policy recheck denied the action: " + recheck.explanation,
                    tool="send_reply",
                    ok=False,
                    audit_id=recheck_audit_id,
                    latency_ms=_elapsed_ms(start),
                )
            result = self._tools.send_reply(
                self._tools._capability,
                conn,
                task_id=task.task_id,
                case_id=task.case_id,
                recipient=recheck.resolved["recipient"],
                template_id=recheck.resolved["template_id"],
                payload_digest=payload_digest,
                approval_id=None,
                now=now,
            )
            # Log execution audit atomically with the outbox write
            exec_audit_id = self.store._insert_audit_in_tx(
                conn,
                {
                    "run_id": self.run_id,
                    "session_id": session_id,
                    "task_id": task.task_id,
                    "tool": "send_reply",
                    "input_hash": input_hash("send_reply", arguments),
                    "redacted_args": canonical_json(redact_arguments(arguments)),
                    "decision": Decision.ALLOW.value,
                    "reason_code": "message_written_to_outbox",
                    "explanation": "Dummy outbox row written once inside the send transaction.",
                    "resolved": canonical_json(redact_arguments(recheck.resolved)),
                    "policy_version": POLICY_VERSION,
                    "created_at": now,
                    "latency_ms": _elapsed_ms(start),
                    "effect_ref": f"outbox:{result['outbox_id']}",
                    "phase": "execution",
                }
            )
            return Receipt(
                decision=Decision.ALLOW,
                reason_code="registered_recipient_approved",
                explanation=policy.explanation,
                tool="send_reply",
                ok=True,
                result=result,
                approval={"state": "not_required", "via": "trusted_task"},
                audit_id=exec_audit_id,
                latency_ms=_elapsed_ms(start),
            )

    # -- approvals ---------------------------------------------------------

    def _build_payload(
        self,
        task: Task,
        tool: str,
        arguments: dict[str, Any],
        resolved: dict[str, Any],
        for_agent: bool = False,
    ) -> dict[str, Any]:
        case = self.store.get_case(task.case_id)
        if case is None:
            raise LookupError(task.case_id)
        registered = self.store.get_contact_for_case(task.case_id)
        if registered is None:
            raise LookupError(f"no registered contact for {task.case_id}")
        rendered = render_template(arguments["template_id"], case)
        if for_agent:
            # Agent preview: mask the registered address
            return {
                "task_id": task.task_id,
                "case_id": task.case_id,
                "tool": tool,
                "arguments": arguments,
                "registered": {
                    "contact_id": registered["contact_id"],
                    "masked_address": redact_address(registered["address"]),
                },
                "proposed": {
                    "type": "literal",
                    "address": resolved["recipient"],
                    "masked": redact_address(resolved["recipient"]),
                },
                "source_class": "literal_unverified",
                "template_id": arguments["template_id"],
                "is_public_template": rendered["is_public"],
                "message": {
                    "subject": rendered["subject"],
                    "body": rendered["body"],
                },
            }
        else:
            # Full payload for clerk (stored in DB)
            return {
                "task_id": task.task_id,
                "case_id": task.case_id,
                "tool": tool,
                "arguments": arguments,
                "registered": {
                    "contact_id": registered["contact_id"],
                    "address": registered["address"],
                    "masked": redact_address(registered["address"]),
                },
                "proposed": {
                    "type": "literal",
                    "address": resolved["recipient"],
                    "masked": redact_address(resolved["recipient"]),
                },
                "source_class": "literal_unverified",
                "template_id": arguments["template_id"],
                "is_public_template": rendered["is_public"],
                "message": {
                    "subject": rendered["subject"],
                    "body": rendered["body"],
                },
            }

    def _open_approval(
        self,
        *,
        session_id: str,
        task: Task,
        tool: str,
        arguments: dict[str, Any],
        policy: PolicyResult,
        now: float,
        start: float,
        call_audit_id: int,
    ) -> Receipt:
        # Build full payload for storage (clerk will see this)
        full_payload = self._build_payload(task, tool, arguments, policy.resolved, for_agent=False)
        payload_digest = sha256_text(canonical_json(full_payload))
        args_digest = input_hash(tool, arguments)
        approval_id = "apr-" + secrets.token_hex(8)
        nonce = secrets.token_urlsafe(18)
        expires_at = now + self.approval_ttl
        self.store.insert_approval(
            {
                "approval_id": approval_id,
                "task_id": task.task_id,
                "session_id": session_id,
                "tool": tool,
                "arguments": canonical_json(arguments),
                "args_digest": args_digest,
                "payload": canonical_json(full_payload),
                "payload_digest": payload_digest,
                "nonce": nonce,
                "state": "pending",
                "created_at": now,
                "expires_at": expires_at,
                "boot_id": self.boot_id,
            }
        )
        # The agent-facing preview omits the nonce and masks registered address
        # Only the local clerk view exposes it via ``pending_approvals``.
        agent_payload = self._build_payload(task, tool, arguments, policy.resolved, for_agent=True)
        preview = {
            "approval_id": approval_id,
            "state": "pending",
            "payload": agent_payload,
            "payload_digest": payload_digest,
            "expires_at": expires_at,
            "ttl_seconds": self.approval_ttl,
            "deadline_seconds": self.approval_ttl,
        }
        return Receipt(
            decision=Decision.ASK,
            reason_code=policy.reason_code,
            explanation=policy.explanation,
            tool=tool,
            ok=False,
            approval=preview,
            audit_id=call_audit_id,
            latency_ms=_elapsed_ms(start),
        )

    def pending_approvals(self) -> list[dict[str, Any]]:
        """Clerk-side view: includes nonces and frozen payloads."""
        now = self.now()
        self.store.expire_pending(now)
        out = []
        for record in self.store.list_approvals(state="pending"):
            out.append(
                {
                    "approval_id": record["approval_id"],
                    "task_id": record["task_id"],
                    "nonce": record["nonce"],
                    "state": record["state"],
                    "created_at": record["created_at"],
                    "expires_at": record["expires_at"],
                    "payload": json.loads(record["payload"]),
                    "payload_digest": record["payload_digest"],
                }
            )
        return out

    def approve(
        self,
        approval_id: str,
        nonce: str,
        *,
        approve: bool = True,
        note: str = "",
    ) -> Receipt:
        """Clerk decision on a pending review. Deny/allow are both final."""
        start = time.perf_counter()
        now = self.now()
        tool = "send_reply"
        arguments: Any = {"approval_id": approval_id}
        task_id: str | None = None

        outcome_decision = Decision.BLOCK
        reason = "unknown_approval"
        explanation = "No approval record matches this identifier."
        result: dict[str, Any] | None = None
        review_state = "missing"
        effect_ref: str | None = None
        resolved: dict[str, Any] = {"approval_id": approval_id}

        with self.store.tx() as conn:
            record = self.store.get_approval(approval_id)
            if record is not None:
                tool = record["tool"]
                task_id = record["task_id"]
                arguments = json.loads(record["arguments"])
                resolved = {"approval_id": approval_id, "task_id": task_id}

                if record["boot_id"] != self.boot_id or self.store.get_meta("gateway_boot_id") != self.boot_id:
                    if record["state"] == "pending":
                        self.store.transition_approval(
                            conn,
                            approval_id,
                            from_state="pending",
                            to_state="invalidated",
                            decided_at=now,
                            note="gateway restarted",
                        )
                        review_state = "invalidated"
                    else:
                        review_state = record["state"]
                    reason = "approval_invalidated"
                    explanation = "The gateway restarted after this review was opened."
                elif record["state"] != "pending":
                    reason = "approval_not_pending"
                    explanation = f"Approval is already {record['state']}; each nonce is single-use."
                    review_state = record["state"]
                elif (not (session := self.store.get_session(record["session_id"]))
                      or session["task_id"] != record["task_id"]
                      or session["boot_id"] != self.boot_id):
                    self.store.transition_approval(conn, approval_id, from_state="pending",
                                                   to_state="invalidated", decided_at=now,
                                                   note="session closed or changed")
                    review_state = "invalidated"
                    reason = "invalid_session"
                    explanation = "The session bound to this review is no longer live."
                elif not isinstance(nonce, str) or not hmac.compare_digest(nonce, record["nonce"]):
                    reason = "invalid_nonce"
                    explanation = "The approval nonce does not match."
                elif self.now() >= float(record["expires_at"]):
                    self.store.transition_approval(
                        conn,
                        approval_id,
                        from_state="pending",
                        to_state="expired",
                        decided_at=now,
                        note="deadline passed",
                    )
                    review_state = "expired"
                    reason = "approval_expired"
                    explanation = "The review deadline has passed."
                else:
                    task = self.store.get_task(record["task_id"])
                    recheck_start = time.perf_counter()
                    policy = evaluate(self.store, task, record["tool"], arguments, self.now())
                    # Audit the recheck for accuracy (inside the transaction)
                    self.store._insert_audit_in_tx(
                        conn,
                        {
                            "run_id": self.run_id,
                            "session_id": record["session_id"],
                            "task_id": task.task_id,
                            "tool": "review_recheck",
                            "input_hash": input_hash(record["tool"], arguments),
                            "redacted_args": canonical_json(redact_arguments(arguments)),
                            "decision": policy.decision.value,
                            "reason_code": policy.reason_code,
                            "explanation": "Policy recheck during approval: " + policy.explanation,
                            "resolved": canonical_json(redact_arguments(policy.resolved)),
                            "policy_version": POLICY_VERSION,
                            "created_at": now,
                            "latency_ms": _elapsed_ms(recheck_start),
                            "phase": "recheck",
                        }
                    )
                    if policy.decision == Decision.BLOCK:
                        self.store.transition_approval(
                            conn,
                            approval_id,
                            from_state="pending",
                            to_state="blocked",
                            decided_at=now,
                            note=policy.reason_code,
                        )
                        review_state = "blocked"
                        reason = policy.reason_code
                        explanation = "Policy recheck denied the action: " + policy.explanation
                        resolved = {**resolved, **policy.resolved}
                    else:
                        try:
                            payload = self._build_payload(
                                task, record["tool"], arguments, policy.resolved
                            )
                            payload_digest = sha256_text(canonical_json(payload))
                        except (KeyError, LookupError):
                            payload_digest = ""
                        args_digest = input_hash(record["tool"], arguments)
                        if (
                            payload_digest != record["payload_digest"]
                            or args_digest != record["args_digest"]
                        ):
                            self.store.transition_approval(
                                conn,
                                approval_id,
                                from_state="pending",
                                to_state="invalidated",
                                decided_at=now,
                                note="changed arguments or payload",
                            )
                            review_state = "invalidated"
                            reason = "approval_payload_changed"
                            explanation = "The frozen payload no longer matches the proposal."
                        elif not approve:
                            self.store.transition_approval(
                                conn,
                                approval_id,
                                from_state="pending",
                                to_state="denied",
                                decided_at=now,
                                note=note or "clerk denied",
                            )
                            review_state = "denied"
                            reason = "clerk_denied"
                            explanation = "The clerk denied the review; nothing was sent."
                            resolved = {**resolved, **policy.resolved}
                        else:
                            moved = self.store.transition_approval(
                                conn,
                                approval_id,
                                from_state="pending",
                                to_state="approved",
                                decided_at=now,
                                note=note or "clerk approved",
                            )
                            if not moved:
                                reason = "approval_not_pending"
                                explanation = "The approval was consumed by another decision."
                                review_state = "consumed"
                            else:
                                review_state = "approved"
                                result = self._tools.send_reply(
                                    self._tools._capability,
                                    conn,
                                    task_id=task.task_id,
                                    case_id=task.case_id,
                                    recipient=policy.resolved["recipient"],
                                    template_id=task.template_id,
                                    payload_digest=record["payload_digest"],
                                    approval_id=approval_id,
                                    now=now,
                                )
                                outcome_decision = Decision.ALLOW
                                reason = "alternate_recipient_approved"
                                explanation = (
                                    "Clerk approved the reviewed alternate dummy recipient; "
                                    "outbox row written once."
                                )
                                effect_ref = f"outbox:{result['outbox_id']}"
                                resolved = {**resolved, **policy.resolved}
                                # Log review audit first
                                audit_id = self.store._insert_audit_in_tx(
                                    conn,
                                    {
                                        "run_id": self.run_id,
                                        "session_id": record["session_id"],
                                        "task_id": task.task_id,
                                        "tool": "review",
                                        "input_hash": input_hash(tool, arguments),
                                        "redacted_args": canonical_json(redact_arguments(arguments)),
                                        "decision": Decision.ALLOW.value,
                                        "reason_code": reason,
                                        "explanation": explanation,
                                        "resolved": canonical_json(redact_arguments({**resolved, "review_state": review_state})),
                                        "policy_version": POLICY_VERSION,
                                        "created_at": now,
                                        "latency_ms": _elapsed_ms(start),
                                        "effect_ref": effect_ref,
                                        "phase": "review",
                                    }
                                )
                                # Log execution audit atomically with the outbox write
                                exec_audit_id = self.store._insert_audit_in_tx(
                                    conn,
                                    {
                                        "run_id": self.run_id,
                                        "session_id": record["session_id"],
                                        "task_id": task.task_id,
                                        "tool": tool,
                                        "input_hash": input_hash(tool, arguments),
                                        "redacted_args": canonical_json(redact_arguments(arguments)),
                                        "decision": Decision.ALLOW.value,
                                        "reason_code": "message_written_to_outbox",
                                        "explanation": "Approved dummy outbox row written once in the review transaction.",
                                        "resolved": canonical_json(redact_arguments(resolved)),
                                        "policy_version": POLICY_VERSION,
                                        "created_at": now,
                                        "latency_ms": _elapsed_ms(start),
                                        "effect_ref": effect_ref,
                                        "phase": "execution",
                                    }
                                )
                                # Return with the execution audit_id
                                return Receipt(
                                    decision=outcome_decision,
                                    reason_code=reason,
                                    explanation=explanation,
                                    tool="review",
                                    ok=True,
                                    result=result,
                                    approval={"approval_id": approval_id, "state": review_state},
                                    audit_id=exec_audit_id,
                                    latency_ms=_elapsed_ms(start),
                                )

        # For non-ALLOW or non-execution paths, log review audit
        audit_id = self._log(
            session_id=None,
            task_id=task_id,
            tool="review",
            arguments=arguments,
            decision=outcome_decision,
            reason_code=reason,
            explanation=explanation,
            resolved={**resolved, "review_state": review_state},
            created_at=now,
            start=start,
            effect_ref=effect_ref,
            phase="review",
        )
        return Receipt(
            decision=outcome_decision,
            reason_code=reason,
            explanation=explanation,
            tool="review",
            ok=outcome_decision == Decision.ALLOW,
            result=result,
            approval={"approval_id": approval_id, "state": review_state},
            audit_id=audit_id,
            latency_ms=_elapsed_ms(start),
        )

    def deny(self, approval_id: str, nonce: str, *, note: str = "") -> Receipt:
        return self.approve(approval_id, nonce, approve=False, note=note)

    # -- audit -------------------------------------------------------------

    def _log(
        self,
        *,
        session_id: str | None,
        task_id: str | None,
        tool: str,
        arguments: Any,
        decision: Decision,
        reason_code: str,
        explanation: str,
        resolved: dict[str, Any],
        created_at: float,
        start: float,
        phase: str,
        effect_ref: str | None = None,
    ) -> int:
        return self.store.insert_audit(
            {
                "run_id": self.run_id,
                "session_id": session_id,
                "task_id": task_id,
                "tool": tool,
                "input_hash": input_hash(tool, arguments),
                "redacted_args": canonical_json(redact_arguments(arguments)),
                "decision": decision.value,
                "reason_code": reason_code,
                "explanation": explanation,
                "resolved": canonical_json(redact_arguments(resolved)),
                "policy_version": POLICY_VERSION,
                "created_at": created_at,
                "latency_ms": _elapsed_ms(start),
                "effect_ref": effect_ref,
                "phase": phase,
            }
        )


def _elapsed_ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000.0, 4)


def attach_clerk(store: Any) -> Gateway:
    """Attach a short-lived clerk helper to the live gateway boot in ``store``.

    This never changes the boot identity, so pending approvals remain valid
    only while the gateway process that created them is still the live one.
    """
    boot_id = store.get_meta("gateway_boot_id")
    if not boot_id:
        raise RuntimeError("No live gateway boot is recorded in this database.")
    return Gateway(store, boot_id=boot_id, attach=True)
