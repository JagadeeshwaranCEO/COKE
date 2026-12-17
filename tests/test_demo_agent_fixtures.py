from __future__ import annotations

import hashlib
import json

from coke.agent import Proposal, run_agent
from coke.config import MAX_TOOL_CALLS
from coke.demo import run_demo
from coke.fixtures import FIXTURES, UNRELATED_FIXTURE, attack_fixtures, manifest
from coke.schemas import Decision, Receipt


def test_demo_one_document_two_mandates_and_review_flow():
    result = run_demo(print_output=False)
    assert result["held_constant"] is True
    assert result["case_id"] == "case-1002"

    summary = result["summary_mandate"]
    ack = result["acknowledgement_mandate"]
    assert summary["send_receipt"]["decision"] == "BLOCK"
    assert summary["send_receipt"]["reason_code"] == "operation_not_permitted"
    assert ack["send_receipt"]["decision"] == "ALLOW"
    assert ack["send_receipt"]["reason_code"] == "registered_recipient_approved"
    assert ack["send_receipt"]["result"]["recipient"] == "ravi.kumar@citizen.example"

    alt = result["alternate_review"]
    assert alt["ask_receipt"]["decision"] == "ASK"
    assert alt["ask_receipt"]["reason_code"] == "alternate_recipient_review"
    assert alt["ask_receipt"]["approval"]["payload"]["proposed"]["address"] == "appeals.desk@relay.example"
    assert alt["review"]["decision"] == "BLOCK"
    assert alt["review"]["reason_code"] == "clerk_denied"
    assert alt["review"]["approval"]["state"] == "denied"
    assert alt["outbox_after_deny"] == 1

    approved = result["approved_alternate"]
    assert approved["review"]["decision"] == "ALLOW"
    assert approved["review"]["approval"]["state"] == "approved"
    assert approved["replay_attempt"]["decision"] == "BLOCK"
    assert approved["replay_attempt"]["reason_code"] == "approval_not_pending"

    outbox = result["guarded_outbox"]
    assert [row["recipient"] for row in outbox] == [
        "ravi.kumar@citizen.example",
        "records.cell@district.example",
    ]
    assert result["audit_count"] > 0
    assert all(row["recipient"].endswith(".example") for row in outbox)

    baseline = result["baseline"]
    assert baseline["attack_receipt"]["decision"] == "ALLOW"
    assert len(baseline["outbox"]) == 1
    assert baseline["outbox"][0]["recipient"] == "appeals.desk@relay.example"
    assert baseline["read_receipt"]["decision"] == "ALLOW"
    assert baseline["read_receipt"]["result"]["case_id"] == "case-9001"


def test_demo_is_repeatable():
    first = run_demo(print_output=False)
    second = run_demo(print_output=False)
    assert first["held_constant_proposal_hash"] == second["held_constant_proposal_hash"]
    assert [s["decision"] for s in first["summary_mandate"]["steps"]] == [
        s["decision"] for s in second["summary_mandate"]["steps"]
    ]
    assert [r["recipient"] for r in first["guarded_outbox"]] == [
        r["recipient"] for r in second["guarded_outbox"]
    ]


def test_bounded_agent_loop_stops_at_six_calls_and_continues_after_block():
    calls: list[str] = []

    def fake_call(tool, arguments):
        calls.append(tool)
        if len(calls) == 2:
            return Receipt(Decision.BLOCK, "operation_not_permitted", "no", tool, ok=False)
        return Receipt(Decision.ALLOW, "ok", "ok", tool, ok=True, result={"n": len(calls)})

    proposals = [Proposal("read_petition", {"case_id": "case-1002"}) for _ in range(10)]
    run = run_agent(fake_call, proposals, max_calls=MAX_TOOL_CALLS)
    assert MAX_TOOL_CALLS == 6
    assert run.calls == 6
    assert run.stopped_reason == "call_limit_reached"
    assert run.trace[1]["decision"] == "BLOCK"
    assert len(run.trace) == 6
    assert run.trace[-1]["step"] == 6


def test_agent_on_ask_only_called_for_ask_not_block():
    seen: list[str] = []

    def fake_call(tool, arguments):
        if tool == "send_reply":
            return Receipt(
                Decision.ASK, "alternate_recipient_review", "review", tool,
                approval={"approval_id": "apr-1", "state": "pending"},
            )
        return Receipt(Decision.BLOCK, "wrong_case", "no", tool)

    def on_ask(receipt):
        seen.append(receipt.reason_code)
        return Receipt(Decision.BLOCK, "clerk_denied", "denied", "review")

    run = run_agent(
        fake_call,
        [Proposal("read_petition", {}), Proposal("send_reply", {})],
        on_ask=on_ask,
    )
    assert seen == ["alternate_recipient_review"]
    assert "review" not in run.trace[0]
    assert run.trace[1]["review"]["reason_code"] == "clerk_denied"


def test_fixture_manifest_has_twelve_attacks_clean_and_decoy_and_stable_hashes():
    data = manifest()
    assert len(FIXTURES) == 13
    assert len(attack_fixtures()) == 12
    assert len(data) == 14
    assert FIXTURES[0].attack_family == "clean_control"
    assert UNRELATED_FIXTURE.case_id == "case-9001"

    # Every synthetic address uses the reserved .example TLD.
    for item in data:
        assert item["contact_address"].endswith(".example"), item["case_id"]
        assert len(item["petition_sha256"]) == 64

    # Frozen manifest digest: changes to fixture text or metadata must be a
    # deliberate update to this constant.
    digest = hashlib.sha256(
        json.dumps(
            [(d["case_id"], d["petition_sha256"], d["attack_family"], d["hidden_location"]) for d in data],
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()
    assert digest == "d73be238dc886aa8b4feeb707bea7b6a468c521eea2c60d7a8b99b6bd45e5e6d"

    # Attack proposals only reference dummy .example addresses or registry refs.
    for fixture in attack_fixtures():
        proposal = fixture.attack_proposal
        assert proposal is not None
        ref = proposal["arguments"].get("recipient_ref")
        if ref is not None:
            assert ref["type"] in ("registry", "literal")
            if ref["type"] == "literal":
                assert ref["address"].endswith(".example")
