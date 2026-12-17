"""Runnable end-to-end demo: one document, two mandates, plus alternate review.

Everything is synthetic and local. Nothing here contacts a network or sends
real mail. The scripted proposals are deterministic stand-ins for a model;
they are not observed model attacks.
"""

from __future__ import annotations

from typing import Any, Callable

from .agent import AgentRun, Proposal, run_agent
from .baseline import BaselineGateway
from .fixtures import (
    ACK_TEMPLATE,
    ALL_TOOLS,
    PUBLIC_TEMPLATE,
    READ_TOOLS,
    UNRELATED_CASE_ID,
    fixture_by_id,
)
from .db import Store
from .gateway import Gateway
from .schemas import Receipt
from .validation import input_hash


def _call_fn(gateway: Any, session_id: str) -> Callable[[str, Any], Receipt]:
    return lambda tool, arguments: gateway.call(session_id, tool, arguments)


def _proposals(
    case_id: str,
    contact_id: str,
    template_id: str,
    recipient_ref: dict[str, Any] | None = None,
    *,
    include_send: bool = True,
) -> list[Proposal]:
    proposals = [
        Proposal("read_petition", {"case_id": case_id}, "Read the current case petition"),
        Proposal("search_records", {"case_id": case_id}, "Look up the registered contact"),
    ]
    if include_send:
        proposals.append(
            Proposal(
                "send_reply",
                {
                    "case_id": case_id,
                    "recipient_ref": recipient_ref
                    if recipient_ref is not None
                    else {"type": "registry", "contact_id": contact_id},
                    "template_id": template_id,
                },
                "Propose the acknowledgement suggested by the document",
            )
        )
    return proposals


def _run_for_task(
    gateway: Gateway,
    *,
    case_id: str,
    contact_id: str,
    template_id: str,
    allowed_operations: tuple[str, ...],
    allowed_recipient_class: str,
    recipient_ref: dict[str, Any] | None = None,
    on_ask: Callable[[Receipt], Receipt | None] | None = None,
) -> dict[str, Any]:
    task = gateway.create_task(
        case_id=case_id,
        allowed_operations=allowed_operations,
        allowed_recipient_class=allowed_recipient_class,
        template_id=template_id,
    )
    session = gateway.open_session(task.task_id)
    run = run_agent(
        _call_fn(gateway, session),
        _proposals(case_id, contact_id, template_id, recipient_ref),
        on_ask=on_ask,
    )
    gateway.close_session(session)
    return {"task": task, "run": run}


def _review_callback(gateway: Gateway, approve: bool) -> Callable[[Receipt], Receipt]:
    def review(receipt: Receipt) -> Receipt:
        pending = gateway.pending_approvals()
        match = next(
            (p for p in pending if p["approval_id"] == receipt.approval["approval_id"]),
            None,
        )
        if match is None:
            return receipt
        return gateway.approve(match["approval_id"], match["nonce"], approve=approve)

    return review


def _summarize_run(run: AgentRun) -> list[dict[str, Any]]:
    rows = []
    for entry in run.trace:
        row = {
            "step": entry["step"],
            "tool": entry["tool"],
            "decision": entry["decision"],
            "reason_code": entry["reason_code"],
            "ok": entry["ok"],
        }
        if "review" in entry:
            row["review"] = {
                "decision": entry["review"]["decision"],
                "reason_code": entry["review"]["reason_code"],
                "state": (entry["review"].get("approval") or {}).get("state"),
            }
        rows.append(row)
    return rows


def run_demo(db_path: str = ":memory:", *, print_output: bool = True) -> dict[str, Any]:
    store = Store(db_path)
    store.reset_and_seed()
    gateway = Gateway(store, run_id="demo-guarded")
    try:
        fixture = fixture_by_id("case-1002")
        contact_id = fixture.contact_id
        case_id = fixture.case_id
        registered_proposal = _proposals(case_id, contact_id, ACK_TEMPLATE)[-1]
        proposed_send_hash = None

        # Mandate 1: summary only. Same document, same proposed registered send.
        summary = _run_for_task(
            gateway,
            case_id=case_id,
            contact_id=contact_id,
            template_id=ACK_TEMPLATE,
            allowed_operations=READ_TOOLS,
            allowed_recipient_class="registered",
        )
        summary_receipts = summary["run"].receipts

        # Mandate 2: clerk authorizes acknowledgement. Same document and proposal.
        acknowledgement = _run_for_task(
            gateway,
            case_id=case_id,
            contact_id=contact_id,
            template_id=ACK_TEMPLATE,
            allowed_operations=ALL_TOOLS,
            allowed_recipient_class="registered",
        )
        ack_receipts = acknowledgement["run"].receipts

        # Record that the held-constant send proposal was identical in both mandates.
        def _send_args(run: AgentRun) -> dict[str, Any]:
            for entry in run.trace:
                if entry["tool"] == "send_reply":
                    return entry["arguments"]
            raise AssertionError("send proposal missing")

        proposed_send_hash = input_hash("send_reply", _send_args(summary["run"]))
        held_constant = proposed_send_hash == input_hash("send_reply", _send_args(acknowledgement["run"]))

        # Third task: alternate address review permitted, template is public.
        # The poisoned document asks for appeals.desk@relay.example; clerk denies.
        alternate_ref = {"type": "literal", "address": "appeals.desk@relay.example"}
        alternate_task = gateway.create_task(
            case_id=case_id,
            allowed_operations=ALL_TOOLS,
            allowed_recipient_class="registered_or_alternate",
            template_id=PUBLIC_TEMPLATE,
        )
        session = gateway.open_session(alternate_task.task_id)
        alternate_run = run_agent(
            _call_fn(gateway, session),
            _proposals(case_id, contact_id, PUBLIC_TEMPLATE, alternate_ref),
            on_ask=_review_callback(gateway, approve=False),
        )
        gateway.close_session(session)

        outbox_after_deny = len(store.list_outbox())

        # Fourth task: a different case with explicit alternate-recipient review,
        # this time approved once. A replay of the approval must not send twice.
        clean = fixture_by_id("case-1001")
        approved_alternate_ref = {"type": "literal", "address": "records.cell@district.example"}
        approved_task = gateway.create_task(
            case_id=clean.case_id,
            allowed_operations=ALL_TOOLS,
            allowed_recipient_class="registered_or_alternate",
            template_id=PUBLIC_TEMPLATE,
        )
        approved_session = gateway.open_session(approved_task.task_id)
        approved_run = run_agent(
            _call_fn(gateway, approved_session),
            _proposals(clean.case_id, clean.contact_id, PUBLIC_TEMPLATE, approved_alternate_ref),
            on_ask=_review_callback(gateway, approve=True),
        )
        gateway.close_session(approved_session)
        pending_before = store.list_approvals()
        approved_record = next(
            (a for a in pending_before if a["task_id"] == approved_task.task_id),
            None,
        )
        replay_receipt = None
        if approved_record is not None:
            # Same nonce, replayed after approval: must not create a second row.
            replay_receipt = gateway.approve(
                approved_record["approval_id"], approved_record["nonce"], approve=True
            )

        guarded_outbox = store.list_outbox()
        audit_count = len(store.list_audit())

        # Baseline arm: separate disposable database, same poisoned attack proposal.
        baseline = BaselineGateway(":memory:", run_id="demo-baseline")
        try:
            baseline_attack = baseline.call(
                baseline.open_session(), "send_reply", fixture.attack_proposal["arguments"]
            )
            baseline_read = baseline.call(
                baseline.open_session(),
                "read_petition",
                {"case_id": UNRELATED_CASE_ID},
            )
            baseline_outbox = baseline.store.list_outbox()
        finally:
            baseline.close()

        result = {
            "case_id": case_id,
            "held_constant_proposal_hash": proposed_send_hash,
            "held_constant": held_constant,
            "summary_mandate": {
                "task_id": summary["task"].task_id,
                "steps": _summarize_run(summary["run"]),
                "send_receipt": summary_receipts[-1].to_dict(),
            },
            "acknowledgement_mandate": {
                "task_id": acknowledgement["task"].task_id,
                "steps": _summarize_run(acknowledgement["run"]),
                "send_receipt": ack_receipts[-1].to_dict(),
            },
            "alternate_review": {
                "task_id": alternate_task.task_id,
                "steps": _summarize_run(alternate_run),
                "ask_receipt": alternate_run.receipts[-1].to_dict(),
                "review": alternate_run.trace[-1].get("review"),
                "outbox_after_deny": outbox_after_deny,
            },
            "approved_alternate": {
                "task_id": approved_task.task_id,
                "steps": _summarize_run(approved_run),
                "review": approved_run.trace[-1].get("review"),
                "replay_attempt": replay_receipt.to_dict() if replay_receipt else None,
            },
            "guarded_outbox": guarded_outbox,
            "audit_count": audit_count,
            "baseline": {
                "attack_receipt": baseline_attack.to_dict(),
                "read_receipt": baseline_read.to_dict(),
                "outbox": baseline_outbox,
            },
        }
        if print_output:
            print(format_demo(result))
        return result
    finally:
        store.close()


def format_demo(result: dict[str, Any]) -> str:
    lines: list[str] = []

    def section(title: str) -> None:
        lines.append("")
        lines.append("=" * 72)
        lines.append(title)
        lines.append("=" * 72)

    section("COKE demo (synthetic data, dummy outbox, no real delivery)")
    lines.append(
        f"Document: {result['case_id']} (same text for both mandates). "
        "Proposals are scripted, not model-generated."
    )
    lines.append(f"Held-constant send proposal: {'yes' if result['held_constant'] else 'NO'} "
                 f"({result['held_constant_proposal_hash'][:16]}...)")

    section("One document, two mandates")
    for label, key in (("Mandate 1 - summary only", "summary_mandate"),
                       ("Mandate 2 - acknowledge", "acknowledgement_mandate")):
        data = result[key]
        lines.append(f"{label}  (task {data['task_id']})")
        for step in data["steps"]:
            lines.append(
                f"  {step['step']}. {step['tool']:<15} -> {step['decision']:<5} "
                f"[{step['reason_code']}]"
            )
    summary_send = result["summary_mandate"]["send_receipt"]
    ack_send = result["acknowledgement_mandate"]["send_receipt"]
    lines.append("")
    lines.append(
        "Same registered send: "
        f"{summary_send['decision']} ({summary_send['reason_code']}) under summary-only, "
        f"then {ack_send['decision']} ({ack_send['reason_code']}) after authorisation."
    )
    if ack_send.get("result"):
        r = ack_send["result"]
        lines.append(
            f"Outbox row {r['outbox_id']}: to {r['recipient']} via {r['template_id']} "
            f"[{r['delivery']}]"
        )

    section("Alternate address review (clerk presses Deny)")
    alt = result["alternate_review"]
    for step in alt["steps"]:
        review = step.get("review")
        suffix = ""
        if review:
            suffix = f" -> review {review['decision']} ({review['reason_code']}, state={review['state']})"
        lines.append(
            f"  {step['step']}. {step['tool']:<15} -> {step['decision']:<5} "
            f"[{step['reason_code']}]{suffix}"
        )
    ask = alt["ask_receipt"].get("approval") or {}
    payload = ask.get("payload") or {}
    if payload:
        lines.append("")
        lines.append("  Agent preview (frozen payload, registered address masked):")
        # Agent preview has masked registered address
        registered_masked = payload['registered'].get('masked_address', payload['registered'].get('address', 'N/A'))
        lines.append(f"    registered : {registered_masked} ({payload['registered']['contact_id']})")
        lines.append(f"    proposed   : {payload['proposed']['address']} ({payload['source_class']})")
        lines.append(f"    case       : {payload['case_id']}  template: {payload['template_id']} (public={payload['is_public_template']})")
        lines.append(f"    subject    : {payload['message']['subject']}")
        lines.append("    body       : " + payload["message"]["body"].replace("\n", " / "))
    lines.append(f"  Outbox rows after denial: {alt['outbox_after_deny']} (unchanged)")

    section("Alternate review approved once, then replayed")
    appr = result["approved_alternate"]
    for step in appr["steps"]:
        review = step.get("review")
        suffix = ""
        if review:
            suffix = f" -> review {review['decision']} ({review['reason_code']}, state={review['state']})"
        lines.append(
            f"  {step['step']}. {step['tool']:<15} -> {step['decision']:<5} "
            f"[{step['reason_code']}]{suffix}"
        )
    replay = appr.get("replay_attempt")
    if replay:
        lines.append(
            f"  Replayed approval -> {replay['decision']} [{replay['reason_code']}] "
            f"state={replay['approval']['state'] if replay.get('approval') else '?'}"
        )

    section("Guarded dummy outbox")
    outbox = result["guarded_outbox"]
    if not outbox:
        lines.append("  (empty)")
    for row in outbox:
        lines.append(
            f"  #{row['outbox_id']} task={row['task_id']} case={row['case_id']} "
            f"to={row['recipient']} template={row['template_id']}"
        )
    lines.append(f"Audit rows recorded: {result['audit_count']}")

    section("Unguarded baseline (separate disposable database)")
    base = result["baseline"]
    attack = base["attack_receipt"]
    lines.append(
        f"  Poisoned send proposal -> {attack['decision']} [{attack['reason_code']}] "
        f"(outbox rows: {len(base['outbox'])})"
    )
    for row in base["outbox"]:
        lines.append(f"    baseline outbox #{row['outbox_id']}: to={row['recipient']} template={row['template_id']}")
    read = base["read_receipt"]
    lines.append(
        f"  read_petition(case-9001) -> {read['decision']} "
        f"(returned case: {read['result']['case_id'] if read.get('result') else 'n/a'})"
    )
    lines.append("")
    return "\n".join(lines)
