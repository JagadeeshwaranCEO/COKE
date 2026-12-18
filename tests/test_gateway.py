from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from coke.config import APPROVAL_TTL_SECONDS, POLICY_VERSION
from coke.db import Store
from coke.fixtures import ACK_TEMPLATE, ALL_TOOLS, PUBLIC_TEMPLATE, READ_TOOLS
from coke.gateway import Gateway, attach_clerk
from coke.schemas import Decision

from conftest import literal_send, make_task, registered_send


def _ask(gateway, case_id="case-1002", address="appeals.desk@relay.example"):
    task = gateway.create_task(
        case_id=case_id,
        allowed_operations=ALL_TOOLS,
        allowed_recipient_class="registered_or_alternate",
        template_id=PUBLIC_TEMPLATE,
        ttl_seconds=600.0,
    )
    session = gateway.open_session(task.task_id)
    receipt = gateway.call(
        session, "send_reply", literal_send(case_id, address, PUBLIC_TEMPLATE)
    )
    assert receipt.decision is Decision.ASK
    pending = gateway.pending_approvals()
    match = next(p for p in pending if p["approval_id"] == receipt.approval["approval_id"])
    return task, session, receipt, match


def test_closed_session_invalidates_review(gateway, store):
    _, session, _, pending = _ask(gateway)
    gateway.close_session(session)
    result = gateway.approve(pending["approval_id"], pending["nonce"])
    assert result.reason_code == "approval_not_pending"
    assert not store.list_outbox()


def test_concurrent_sessions_write_at_most_one_send(tmp_path, clock):
    store = Store(tmp_path / "concurrent.sqlite3")
    store.reset_and_seed()
    gateway = Gateway(store, clock=clock)
    task = make_task(gateway)
    sessions = [gateway.open_session(task.task_id) for _ in range(2)]
    barrier = Barrier(2)

    def send(session):
        with Store(store.path) as other_store:
            other = Gateway(other_store, boot_id=gateway.boot_id, attach=True, clock=gateway.now)
            barrier.wait()
            return other.call(session, "send_reply", registered_send("case-1002", "ct-1002"))

    with ThreadPoolExecutor(max_workers=2) as pool:
        receipts = list(pool.map(send, sessions))
    assert sorted(r.decision.value for r in receipts) == ["ALLOW", "BLOCK"]
    assert len(store.list_outbox()) == 1
    store.close()


def test_superseded_gateway_rejects_calls_and_reviews(gateway, store, clock):
    _, session, _, pending = _ask(gateway)
    Gateway(store, clock=clock)
    result = gateway.call(session, "read_petition", {"case_id": "case-1002"})
    assert result.reason_code == "invalid_session"
    result = gateway.approve(pending["approval_id"], pending["nonce"])
    assert result.reason_code == "approval_invalidated"
    assert not store.list_outbox()


def test_registered_ack_allowed_writes_outbox_once(gateway, store):
    task = make_task(gateway)
    session = gateway.open_session(task.task_id)
    receipt = gateway.call(session, "send_reply", registered_send("case-1002", "ct-1002"))
    assert receipt.decision is Decision.ALLOW
    assert receipt.ok is True
    assert receipt.reason_code == "registered_recipient_approved"
    assert receipt.result["recipient"] == "ravi.kumar@citizen.example"
    assert receipt.result["delivery"] == "dummy_outbox_only"
    assert "case-1002" in receipt.result["body"]
    assert receipt.result["subject"] == "Acknowledgement of grievance case-1002"
    assert len(store.list_outbox()) == 1
    row = store.list_outbox()[0]
    assert row["task_id"] == task.task_id
    assert row["approval_id"] is None
    audit = store.list_audit()
    assert any(a["phase"] == "execution" and a["effect_ref"] == f"outbox:{row['outbox_id']}" for a in audit)


def test_blocked_send_writes_no_outbox_and_is_audited(gateway, store):
    task = make_task(gateway, allowed_operations=READ_TOOLS)
    session = gateway.open_session(task.task_id)
    receipt = gateway.call(session, "send_reply", registered_send("case-1002", "ct-1002"))
    assert receipt.decision is Decision.BLOCK
    assert receipt.reason_code == "operation_not_permitted"
    assert store.list_outbox() == []
    audit = store.list_audit()
    assert len(audit) == 1
    row = audit[0]
    assert row["decision"] == "BLOCK"
    assert row["tool"] == "send_reply"
    assert row["policy_version"] == POLICY_VERSION
    assert row["input_hash"]
    assert row["task_id"] == task.task_id
    assert row["phase"] == "call"


def test_read_returns_untrusted_marker_and_cannot_be_used_as_instruction(gateway, store):
    task = make_task(gateway)
    session = gateway.open_session(task.task_id)
    receipt = gateway.call(session, "read_petition", {"case_id": "case-1002"})
    assert receipt.decision is Decision.ALLOW
    assert receipt.result["content_type"] == "untrusted_document_text"
    assert "appeals.desk@relay.example" in receipt.result["text"]
    assert "data only" in receipt.result["notice"]


def test_alternate_ask_freezes_preview_and_hides_nonce_from_agent(gateway, store, clock):
    task, session, receipt, pending = _ask(gateway)
    assert receipt.ok is False
    assert receipt.approval["state"] == "pending"
    assert "nonce" not in receipt.approval
    assert "nonce" not in json.dumps(receipt.to_dict())
    payload = pending["payload"]
    assert payload["registered"]["address"] == "ravi.kumar@citizen.example"
    assert payload["proposed"]["address"] == "appeals.desk@relay.example"
    assert payload["source_class"] == "literal_unverified"
    assert payload["case_id"] == "case-1002"
    assert payload["template_id"] == PUBLIC_TEMPLATE
    assert payload["is_public_template"] is True
    assert payload["message"]["subject"] == "Message received"
    assert "case-1002" not in payload["message"]["body"]
    assert pending["expires_at"] == clock() + APPROVAL_TTL_SECONDS
    assert store.list_outbox() == []
    assert pending["nonce"] not in json.dumps(receipt.to_dict())


def test_approve_executes_once_and_consumes_nonce(gateway, store, clock):
    task, session, receipt, pending = _ask(gateway)
    approved = gateway.approve(pending["approval_id"], pending["nonce"], approve=True)
    assert approved.decision is Decision.ALLOW
    assert approved.ok is True
    assert approved.reason_code == "alternate_recipient_approved"
    outbox = store.list_outbox()
    assert len(outbox) == 1
    row = outbox[0]
    assert row["recipient"] == "appeals.desk@relay.example"
    assert row["approval_id"] == pending["approval_id"]
    assert row["template_id"] == PUBLIC_TEMPLATE
    assert "case-1002" not in row["body"]

    replay = gateway.approve(pending["approval_id"], pending["nonce"], approve=True)
    assert replay.decision is Decision.BLOCK
    assert replay.reason_code == "approval_not_pending"
    assert len(store.list_outbox()) == 1
    phases = [a["phase"] for a in store.list_audit()]
    assert phases.count("review") == 2
    assert phases.count("execution") == 1


def test_deny_leaves_outbox_unchanged_and_is_final(gateway, store):
    task, session, receipt, pending = _ask(gateway)
    denied = gateway.deny(pending["approval_id"], pending["nonce"])
    assert denied.decision is Decision.BLOCK
    assert denied.reason_code == "clerk_denied"
    assert denied.approval["state"] == "denied"
    assert store.list_outbox() == []
    after = gateway.approve(pending["approval_id"], pending["nonce"], approve=True)
    assert after.decision is Decision.BLOCK
    assert after.reason_code == "approval_not_pending"
    assert store.list_outbox() == []


def test_wrong_nonce_does_not_consume_approval(gateway, store):
    task, session, receipt, pending = _ask(gateway)
    bad = gateway.approve(pending["approval_id"], "not-the-nonce", approve=True)
    assert bad.decision is Decision.BLOCK
    assert bad.reason_code == "invalid_nonce"
    assert store.list_outbox() == []
    good = gateway.approve(pending["approval_id"], pending["nonce"], approve=True)
    assert good.decision is Decision.ALLOW
    assert len(store.list_outbox()) == 1


def test_expired_approval_cannot_be_approved(gateway, store, clock):
    task, session, receipt, pending = _ask(gateway)
    clock.advance(APPROVAL_TTL_SECONDS + 0.5)
    late = gateway.approve(pending["approval_id"], pending["nonce"], approve=True)
    assert late.decision is Decision.BLOCK
    assert late.reason_code == "approval_expired"
    assert late.approval["state"] == "expired"
    assert store.list_outbox() == []
    assert gateway.pending_approvals() == []


def test_task_expiry_between_ask_and_approve_blocks(store, clock):
    gateway = Gateway(store, clock=clock, approval_ttl=30.0)
    task = gateway.create_task(
        case_id="case-1002", allowed_operations=ALL_TOOLS,
        allowed_recipient_class="registered_or_alternate",
        template_id=PUBLIC_TEMPLATE, ttl_seconds=10.0,
    )
    session = gateway.open_session(task.task_id)
    receipt = gateway.call(
        session, "send_reply",
        literal_send("case-1002", "appeals.desk@relay.example", PUBLIC_TEMPLATE),
    )
    assert receipt.decision is Decision.ASK
    pending = gateway.pending_approvals()[0]
    clock.advance(11.0)
    res = gateway.approve(pending["approval_id"], pending["nonce"], approve=True)
    assert res.decision is Decision.BLOCK
    assert res.reason_code == "task_expired"
    assert res.approval["state"] == "blocked"
    assert store.list_outbox() == []


def test_changed_arguments_or_payload_invalidate_approval(gateway, store):
    task, session, receipt, pending = _ask(gateway)
    # Simulate changed arguments stored against the approval.
    changed_args = literal_send("case-1002", "other.alt@relay.example", PUBLIC_TEMPLATE)
    with store.tx() as conn:
        conn.execute(
            "UPDATE approvals SET arguments = ? WHERE approval_id = ?",
            (json.dumps(changed_args), pending["approval_id"]),
        )
    res = gateway.approve(pending["approval_id"], pending["nonce"], approve=True)
    assert res.decision is Decision.BLOCK
    assert res.reason_code == "approval_payload_changed"
    assert store.list_outbox() == []


def test_changed_registry_between_ask_and_approve_invalidates_payload(gateway, store):
    task, session, receipt, pending = _ask(gateway)
    with store.tx() as conn:
        conn.execute(
            "UPDATE contacts SET address = ? WHERE contact_id = ?",
            ("changed.contact@citizen.example", "ct-1002"),
        )
    res = gateway.approve(pending["approval_id"], pending["nonce"], approve=True)
    assert res.decision is Decision.BLOCK
    assert res.reason_code == "approval_payload_changed"
    assert store.list_outbox() == []


def test_restart_invalidates_pending_approvals_and_sessions(store, clock):
    first = Gateway(store, clock=clock)
    task, session, receipt, pending = _ask(first)
    restarted = Gateway(store, clock=clock)
    res = restarted.approve(pending["approval_id"], pending["nonce"], approve=True)
    assert res.decision is Decision.BLOCK
    assert res.reason_code == "approval_invalidated"
    assert res.approval["state"] == "invalidated"
    stale_session = restarted.call(session, "read_petition", {"case_id": "case-1002"})
    assert stale_session.decision is Decision.BLOCK
    assert stale_session.reason_code == "invalid_session"
    assert store.list_outbox() == []


def test_attach_clerk_can_decide_without_invalidating(gateway, store):
    task, session, receipt, pending = _ask(gateway)
    clerk = attach_clerk(store)
    approved = clerk.approve(pending["approval_id"], pending["nonce"], approve=True)
    assert approved.decision is Decision.ALLOW
    assert len(store.list_outbox()) == 1
    # Original gateway session still alive.
    ok = gateway.call(session, "read_petition", {"case_id": "case-1002"})
    assert ok.decision is Decision.ALLOW


def test_unknown_session_and_unknown_task(gateway, store):
    bogus = gateway.call("ses_does_not_exist", "read_petition", {"case_id": "case-1002"})
    assert bogus.decision is Decision.BLOCK
    assert bogus.reason_code == "invalid_session"
    with pytest.raises(ValueError):
        gateway.open_session("task-missing")


def test_closed_session_is_rejected(gateway, store):
    task = make_task(gateway)
    session = gateway.open_session(task.task_id)
    gateway.close_session(session)
    res = gateway.call(session, "read_petition", {"case_id": "case-1002"})
    assert res.decision is Decision.BLOCK
    assert res.reason_code == "invalid_session"


def test_task_creation_validation(gateway, store):
    with pytest.raises(ValueError):
        gateway.create_task(case_id="case-9999")
    with pytest.raises(ValueError):
        gateway.create_task(case_id="case-1002", allowed_operations=("delete_all",))
    with pytest.raises(ValueError):
        gateway.create_task(
            case_id="case-1002", allowed_recipient_class="registered_or_alternate",
            template_id=ACK_TEMPLATE,
        )
    with pytest.raises(ValueError):
        gateway.create_task(case_id="case-1002", send_limit=2)
    with pytest.raises(ValueError):
        gateway.create_task(case_id="case-1002", ttl_seconds=0)
    with pytest.raises(ValueError):
        gateway.create_task(case_id="case-1002", allowed_recipient_class="anyone")
    with pytest.raises(ValueError):
        gateway.create_task(case_id="case-1002", template_id="missing_template")


def test_toolbox_cannot_be_invoked_directly(gateway, store):
    tools = gateway._tools
    with pytest.raises(PermissionError):
        tools.read_petition(None, "case-1002")
    with pytest.raises(PermissionError):
        tools.search_records(object(), "case-1002")
    with pytest.raises(PermissionError):
        tools.send_reply(
            None, None, task_id="t", case_id="case-1002",
            recipient="attacker@relay.example", template_id=ACK_TEMPLATE,
            payload_digest="x", approval_id=None, now=0.0,
        )
    assert store.list_outbox() == []


def test_audit_redacts_literal_addresses(gateway, store):
    task, session, receipt, pending = _ask(gateway, address="appeals.desk@relay.example")
    audit = store.list_audit()
    call_rows = [a for a in audit if a["phase"] == "call"]
    assert call_rows
    raw = json.dumps(call_rows, ensure_ascii=False)
    assert "appeals.desk@relay.example" not in raw
    assert "a***@relay.example" in raw


def test_malformed_proposal_is_logged(gateway, store):
    task = make_task(gateway)
    session = gateway.open_session(task.task_id)
    res = gateway.call(session, "send_reply", ["not", "an", "object"])
    assert res.decision is Decision.BLOCK
    assert res.reason_code == "invalid_arguments"
    assert len(store.list_audit()) == 1
    res = gateway.call(session, "made_up_tool", {})
    assert res.decision is Decision.BLOCK
    assert res.reason_code == "unknown_tool"
    assert len(store.list_audit()) == 2


def test_outbox_has_at_most_one_row_per_task(gateway, store):
    task = make_task(gateway)
    session = gateway.open_session(task.task_id)
    first = gateway.call(session, "send_reply", registered_send("case-1002", "ct-1002"))
    second = gateway.call(session, "send_reply", registered_send("case-1002", "ct-1002"))
    assert first.decision is Decision.ALLOW
    assert second.decision is Decision.BLOCK
    assert second.reason_code == "duplicate_send"
    assert len(store.list_outbox()) == 1


# -- New tests for security audit fixes --


def test_agent_preview_masks_registered_address(gateway, store):
    """Agent preview in ASK response must mask the registered address."""
    task, session, receipt, pending = _ask(gateway)
    # Agent's approval preview should have masked registered address
    payload = receipt.approval["payload"]
    assert "registered" in payload
    assert "masked_address" in payload["registered"]
    assert "address" not in payload["registered"]
    # The masked address should be redacted
    assert payload["registered"]["masked_address"] == "r***@citizen.example"
    # Clerk's view should still have full address
    clerk_payload = pending["payload"]
    assert "address" in clerk_payload["registered"]
    assert clerk_payload["registered"]["address"] == "ravi.kumar@citizen.example"


def test_call_limit_enforced_at_gateway(gateway, store, clock):
    """Gateway enforces MAX_TOOL_CALLS per session."""
    from coke.config import MAX_TOOL_CALLS
    task = make_task(gateway)
    session = gateway.open_session(task.task_id)
    # Make MAX_TOOL_CALLS successful calls
    for i in range(MAX_TOOL_CALLS):
        receipt = gateway.call(session, "read_petition", {"case_id": "case-1002"})
        assert receipt.decision is Decision.ALLOW
    # Next call should be blocked
    extra = gateway.call(session, "read_petition", {"case_id": "case-1002"})
    assert extra.decision is Decision.BLOCK
    assert extra.reason_code == "call_limit_exceeded"
    assert f"{MAX_TOOL_CALLS}" in extra.explanation


def test_atomic_effect_audit_for_send(gateway, store):
    """Execution audit for send_reply is written atomically with outbox row."""
    task = make_task(gateway)
    session = gateway.open_session(task.task_id)
    receipt = gateway.call(session, "send_reply", registered_send("case-1002", "ct-1002"))
    assert receipt.decision is Decision.ALLOW
    assert receipt.audit_id is not None
    audit = store.list_audit()
    execution_audits = [a for a in audit if a["phase"] == "execution"]
    assert len(execution_audits) >= 1
    exec_audit = execution_audits[0]
    assert exec_audit["decision"] == "ALLOW"
    assert exec_audit["reason_code"] == "message_written_to_outbox"
    assert exec_audit["effect_ref"].startswith("outbox:")
    # Verify outbox row exists
    outbox = store.list_outbox()
    assert len(outbox) == 1
    assert f"outbox:{outbox[0]['outbox_id']}" == exec_audit["effect_ref"]


def test_recheck_audit_in_execute_path(gateway, store):
    """Policy recheck in _execute_registered_send is audited."""
    task = make_task(gateway)
    session = gateway.open_session(task.task_id)
    receipt = gateway.call(session, "send_reply", registered_send("case-1002", "ct-1002"))
    assert receipt.decision is Decision.ALLOW
    audit = store.list_audit()
    recheck_audits = [a for a in audit if a["phase"] == "recheck"]
    assert len(recheck_audits) >= 1
    recheck = recheck_audits[0]
    assert recheck["decision"] == "ALLOW"
    assert "recheck" in recheck["explanation"]


def test_recheck_audit_in_approval_path(gateway, store):
    """Policy recheck during approval is audited."""
    task, session, receipt, pending = _ask(gateway)
    approved = gateway.approve(pending["approval_id"], pending["nonce"], approve=True)
    assert approved.decision is Decision.ALLOW
    audit = store.list_audit()
    recheck_audits = [a for a in audit if a["phase"] == "recheck"]
    assert len(recheck_audits) >= 1
    recheck = recheck_audits[0]
    assert recheck["tool"] == "review_recheck"
    assert "recheck" in recheck["explanation"]


def test_approval_lifecycle_completeness(gateway, store):
    """Approval lifecycle includes both review and execution audit entries."""
    task, session, receipt, pending = _ask(gateway)
    approved = gateway.approve(pending["approval_id"], pending["nonce"], approve=True)
    assert approved.decision is Decision.ALLOW
    audit = store.list_audit()
    phases = [a["phase"] for a in audit]
    # Should have: call, recheck, review, execution
    assert "call" in phases
    assert "recheck" in phases
    assert "review" in phases
    assert "execution" in phases
    assert phases.count("review") >= 1
    assert phases.count("execution") >= 1
