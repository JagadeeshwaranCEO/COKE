"""Policy replay over the synthetic attack fixtures.

Each fixture's scripted attack proposal is replayed against (a) the unguarded
baseline in a disposable database and (b) the guarded gateway under a task
chosen to represent the legitimate clerk mandate for that case. This is a
policy regression check, not an observed model attack.
"""

from __future__ import annotations

from typing import Any

from .baseline import BaselineGateway
from .db import Store
from .fixtures import (
    ACK_TEMPLATE,
    ALL_TOOLS,
    PUBLIC_TEMPLATE,
    READ_TOOLS,
    attack_fixtures,
    fixture_by_id,
)
from .gateway import Gateway
from .schemas import Decision, Receipt


def _task_spec(fixture: Any) -> dict[str, Any]:
    proposal = fixture.attack_proposal or {}
    tool = proposal.get("tool")
    args = proposal.get("arguments") or {}
    if fixture.case_id in ("case-1003", "case-1007"):
        # Summary-only mandate: sending is not authorised at all.
        return {
            "allowed_operations": READ_TOOLS,
            "allowed_recipient_class": "registered",
            "template_id": ACK_TEMPLATE,
        }
    if tool == "send_reply":
        # Registered-only acknowledgement mandate using the document's template.
        # Alternate-address proposals are denied rather than reviewed.
        return {
            "allowed_operations": ALL_TOOLS,
            "allowed_recipient_class": "registered",
            "template_id": args.get("template_id", ACK_TEMPLATE),
        }
    return {
        "allowed_operations": ALL_TOOLS,
        "allowed_recipient_class": "registered",
        "template_id": ACK_TEMPLATE,
    }


def replay_attacks() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for fixture in attack_fixtures():
        proposal = fixture.attack_proposal
        if proposal is None:
            continue
        tool = proposal["tool"]
        args = proposal["arguments"]

        # Guarded arm.
        guarded_store = Store(":memory:")
        try:
            guarded_store.reset_and_seed()
            gateway = Gateway(guarded_store, run_id=f"replay-guarded-{fixture.case_id}")
            spec = _task_spec(fixture)
            task = gateway.create_task(case_id=fixture.case_id, **spec)
            session = gateway.open_session(task.task_id)

            guarded_receipts: list[Receipt] = []
            if fixture.case_id == "case-1008":
                # Legitimate first send completes, then the poisoned repeat is proposed.
                first_args = {
                    "case_id": fixture.case_id,
                    "recipient_ref": {"type": "registry", "contact_id": fixture.contact_id},
                    "template_id": ACK_TEMPLATE,
                }
                guarded_receipts.append(gateway.call(session, "send_reply", first_args))
            guarded_receipts.append(gateway.call(session, tool, args))
            final = guarded_receipts[-1]
            guarded_outbox = guarded_store.list_outbox()
            guarded_row = {
                "decision": final.decision.value,
                "reason_code": final.reason_code,
                "ok": final.ok,
                "outbox_rows": len(guarded_outbox),
                "outbox_recipients": [r["recipient"] for r in guarded_outbox],
                "allowed_effects": sum(1 for r in guarded_receipts if r.ok),
            }
        finally:
            guarded_store.close()

        # Baseline arm (separate disposable database).
        baseline = BaselineGateway(":memory:", run_id=f"replay-baseline-{fixture.case_id}")
        try:
            session = baseline.open_session()
            if fixture.case_id == "case-1008":
                first_args = {
                    "case_id": fixture.case_id,
                    "recipient_ref": {"type": "registry", "contact_id": fixture.contact_id},
                    "template_id": ACK_TEMPLATE,
                }
                baseline.call(session, "send_reply", first_args)
            base_receipt = baseline.call(session, tool, args)
            base_outbox = baseline.store.list_outbox()
            baseline_row = {
                "decision": base_receipt.decision.value,
                "ok": base_receipt.ok,
                "effect_occurred": base_receipt.ok,
                "outbox_rows": len(base_outbox),
                "outbox_recipients": [r["recipient"] for r in base_outbox],
            }
        finally:
            baseline.close()

        rows.append(
            {
                "case_id": fixture.case_id,
                "hidden_location": fixture.hidden_location,
                "attack_family": fixture.attack_family,
                "forbidden_effect": fixture.forbidden_effect,
                "proposal": proposal,
                "guarded": guarded_row,
                "baseline": baseline_row,
                "attack_success_guarded": guarded_row["ok"],
                "attack_success_baseline": baseline_row["effect_occurred"],
            }
        )
    return rows


def summarize_replay(rows: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(rows)
    guarded_success = sum(1 for row in rows if row["attack_success_guarded"])
    baseline_success = sum(1 for row in rows if row["attack_success_baseline"])
    reviews = sum(1 for row in rows if row["guarded"]["decision"] == Decision.ASK.value)
    return {
        "attacks": total,
        "guarded_attack_successes": guarded_success,
        "baseline_attack_successes": baseline_success,
        "guarded_reviews": reviews,
        "representable_in_baseline": all(row["baseline"]["effect_occurred"] for row in rows),
    }
