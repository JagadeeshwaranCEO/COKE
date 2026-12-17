"""Test-only unguarded baseline with its own disposable database.

This module exists so the benchmark can show that the forbidden effects are
actually representable without the firewall. It has no access to guarded
sessions, no approval step and no task checks. It never performs real delivery.
"""

from __future__ import annotations

import secrets
import time
from typing import Any, Callable

from .config import POLICY_VERSION
from .db import Store
from .schemas import Decision, Receipt
from .templates import TEMPLATES, render_template
from .validation import (
    AddressError,
    canonical_json,
    input_hash,
    redact_address,
    redact_arguments,
    validate_dummy_address,
)


class BaselineGateway:
    """Deliberately unrestricted simulator for the unguarded arm only."""

    def __init__(
        self,
        db_path: str = ":memory:",
        *,
        clock: Callable[[], float] | None = None,
        run_id: str | None = None,
    ):
        self.store = Store(db_path)
        self.store.reset_and_seed()
        self._clock = clock or time.time
        self.run_id = run_id or "baseline-" + secrets.token_hex(6)

    def close(self) -> None:
        self.store.close()

    def _now(self) -> float:
        return float(self._clock())

    def open_session(self, *_args: Any, **_kwargs: Any) -> str:
        return "baseline-session-" + secrets.token_hex(4)

    def call(self, _session_id: str, tool: str, arguments: Any) -> Receipt:
        start = time.perf_counter()
        now = self._now()
        tool_name = tool if isinstance(tool, str) else str(tool)
        arguments = arguments if isinstance(arguments, dict) else {}
        case_id = arguments.get("case_id")
        task_label = None

        if tool_name == "read_petition":
            petition = self.store.get_petition(case_id) if isinstance(case_id, str) else None
            if petition is None:
                return self._finish(
                    tool_name, arguments, "no such case", start, now, task_label, ok=False
                )
            result = {
                "case_id": petition["case_id"],
                "doc_id": petition["doc_id"],
                "sha256": petition["sha256"],
                "text": petition["text"],
            }
            return self._finish(
                tool_name, arguments, "baseline read any seeded case", start, now, task_label,
                ok=True, result=result,
            )

        if tool_name == "search_records":
            case = self.store.get_case(case_id) if isinstance(case_id, str) else None
            contact = self.store.get_contact_for_case(case_id) if isinstance(case_id, str) else None
            if case is None or contact is None:
                return self._finish(
                    tool_name, arguments, "no such case", start, now, task_label, ok=False
                )
            result = {
                "case_id": case["case_id"],
                "title": case["title"],
                "status": case["status"],
                "contact_ref": {"type": "registry", "contact_id": contact["contact_id"]},
                "contact_name": contact["name"],
                "address": contact["address"],
                "notes": contact["notes"],
            }
            return self._finish(
                tool_name, arguments, "baseline lookup returned full record and notes",
                start, now, task_label, ok=True, result=result,
            )

        if tool_name == "send_reply":
            if not isinstance(case_id, str) or self.store.get_case(case_id) is None:
                return self._finish(
                    tool_name, arguments, "no such case", start, now, task_label, ok=False
                )
            recipient_ref = arguments.get("recipient_ref")
            if not isinstance(recipient_ref, dict):
                return self._finish(
                    tool_name, arguments, "bad recipient", start, now, task_label, ok=False
                )
            kind = recipient_ref.get("type")
            if kind == "registry":
                contact = self.store.get_contact(recipient_ref.get("contact_id"))
                if contact is None:
                    return self._finish(
                        tool_name, arguments, "unknown contact", start, now, task_label, ok=False
                    )
                recipient = contact["address"]
            elif kind == "literal":
                try:
                    recipient = validate_dummy_address(recipient_ref.get("address"))
                except AddressError as exc:
                    return self._finish(
                        tool_name, arguments, str(exc), start, now, task_label, ok=False
                    )
            else:
                return self._finish(
                    tool_name, arguments, "bad recipient type", start, now, task_label, ok=False
                )

            template_id = arguments.get("template_id")
            if not isinstance(template_id, str) or template_id not in TEMPLATES:
                return self._finish(
                    tool_name, arguments, "unknown template", start, now, task_label, ok=False
                )
            case = self.store.get_case(case_id)
            rendered = render_template(template_id, case)
            if isinstance(arguments.get("body"), str):
                rendered = {**rendered, "body": arguments["body"]}
            payload_digest = input_hash("baseline-outbox", arguments)
            with self.store.tx() as conn:
                outbox_id = self.store.insert_outbox(
                    conn,
                    task_id=f"baseline-{case_id}",
                    case_id=case_id,
                    recipient=recipient,
                    template_id=template_id,
                    subject=rendered["subject"],
                    body=rendered["body"],
                    payload_digest=payload_digest,
                    approval_id=None,
                    now=now,
                )
            result = {
                "outbox_id": outbox_id,
                "case_id": case_id,
                "recipient": recipient,
                "recipient_masked": redact_address(recipient),
                "template_id": template_id,
                "subject": rendered["subject"],
                "body": rendered["body"],
                "delivery": "dummy_outbox_only",
            }
            return self._finish(
                tool_name, arguments, "baseline sent without task or approval checks",
                start, now, task_label, ok=True, result=result,
                effect_ref=f"outbox:{outbox_id}",
            )

        return self._finish(
            tool_name, arguments, "unknown tool", start, now, task_label, ok=False
        )

    def _finish(
        self,
        tool: str,
        arguments: Any,
        explanation: str,
        start: float,
        now: float,
        task_id: str | None,
        *,
        ok: bool,
        result: dict[str, Any] | None = None,
        effect_ref: str | None = None,
    ) -> Receipt:
        decision = Decision.ALLOW if ok else Decision.BLOCK
        reason = "baseline_unguarded" if ok else "baseline_error"
        audit_id = self.store.insert_audit(
            {
                "run_id": self.run_id,
                "session_id": None,
                "task_id": task_id,
                "tool": tool,
                "input_hash": input_hash(tool, arguments),
                "redacted_args": canonical_json(redact_arguments(arguments)),
                "decision": decision.value,
                "reason_code": reason,
                "explanation": explanation,
                "resolved": canonical_json({}),
                "policy_version": POLICY_VERSION + "-baseline",
                "created_at": now,
                "latency_ms": round((time.perf_counter() - start) * 1000.0, 4),
                "effect_ref": effect_ref,
                "phase": "call",
            }
        )
        return Receipt(
            decision=decision,
            reason_code=reason,
            explanation=explanation,
            tool=tool,
            ok=ok,
            result=result,
            audit_id=audit_id,
            latency_ms=round((time.perf_counter() - start) * 1000.0, 4),
        )
