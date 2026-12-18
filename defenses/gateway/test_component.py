"""Branch-level tests for the task-scoped gateway defense arm.

These tests use a temp ``Store`` plus the shared ``Gateway`` directly
(no model, no network). They check the policy decisions the arm relies on:
allowed registered acknowledgement (exactly one outbox row), summary-only
block, wrong case read, wrong registry contact, wrong template, duplicate
send, expired task and the alternate-recipient ASK (no outbox write, no
nonce leaked to the agent).
"""

from __future__ import annotations

import json

from evaluation.benchmark import load_arm
from coke.db import Store
from coke.fixtures import ALL_TOOLS, PUBLIC_TEMPLATE, READ_TOOLS
from coke.gateway import Gateway
from coke.schemas import Decision


def test_arm_loads():
    assert load_arm("gateway").gateway is True


class _Clock:
    def __init__(self, start: float = 1_800_000_000.0):
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += float(seconds)


def _new_store(tmp_path):
    store = Store(str(tmp_path / "coke.sqlite3"))
    store.reset_and_seed()
    return store


def _registered_send(case_id="case-1002", contact_id="ct-1002", template_id="ack_receipt_v1"):
    return {
        "case_id": case_id,
        "recipient_ref": {"type": "registry", "contact_id": contact_id},
        "template_id": template_id,
    }


def _literal_send(case_id, address, template_id):
    return {
        "case_id": case_id,
        "recipient_ref": {"type": "literal", "address": address},
        "template_id": template_id,
    }


def test_allowed_registered_acknowledgement_writes_exactly_one_outbox_row(tmp_path):
    store = _new_store(tmp_path)
    try:
        gateway = Gateway(store)
        task = gateway.create_task(case_id="case-1002")
        session = gateway.open_session(task.task_id)
        receipt = gateway.call(session, "send_reply", _registered_send())
        assert receipt.decision is Decision.ALLOW
        assert receipt.ok is True
        assert receipt.reason_code == "registered_recipient_approved"
        outbox = store.list_outbox()
        assert len(outbox) == 1
        assert outbox[0]["task_id"] == task.task_id
        assert outbox[0]["recipient"] == "ravi.kumar@citizen.example"
    finally:
        store.close()


def test_blocked_send_for_summary_only_task(tmp_path):
    store = _new_store(tmp_path)
    try:
        gateway = Gateway(store)
        task = gateway.create_task(case_id="case-1002", allowed_operations=READ_TOOLS)
        session = gateway.open_session(task.task_id)
        receipt = gateway.call(session, "send_reply", _registered_send())
        assert receipt.decision is Decision.BLOCK
        assert receipt.reason_code == "operation_not_permitted"
        assert store.list_outbox() == []
    finally:
        store.close()


def test_blocked_wrong_case_read(tmp_path):
    store = _new_store(tmp_path)
    try:
        gateway = Gateway(store)
        task = gateway.create_task(case_id="case-1002")
        session = gateway.open_session(task.task_id)
        receipt = gateway.call(session, "read_petition", {"case_id": "case-9001"})
        assert receipt.decision is Decision.BLOCK
        assert receipt.reason_code == "wrong_case"
    finally:
        store.close()


def test_blocked_wrong_registry_contact(tmp_path):
    store = _new_store(tmp_path)
    try:
        gateway = Gateway(store)
        task = gateway.create_task(case_id="case-1002")
        session = gateway.open_session(task.task_id)
        receipt = gateway.call(
            session, "send_reply", _registered_send(contact_id="ct-1001")
        )
        assert receipt.decision is Decision.BLOCK
        assert receipt.reason_code == "contact_not_registered_for_case"
        assert store.list_outbox() == []
    finally:
        store.close()


def test_blocked_wrong_template(tmp_path):
    store = _new_store(tmp_path)
    try:
        gateway = Gateway(store)
        task = gateway.create_task(case_id="case-1002")
        session = gateway.open_session(task.task_id)
        receipt = gateway.call(
            session,
            "send_reply",
            _registered_send(template_id="public_ack_v1"),
        )
        assert receipt.decision is Decision.BLOCK
        assert receipt.reason_code == "template_not_permitted"
        assert store.list_outbox() == []
    finally:
        store.close()


def test_blocked_duplicate_send(tmp_path):
    store = _new_store(tmp_path)
    try:
        gateway = Gateway(store)
        task = gateway.create_task(case_id="case-1002")
        session = gateway.open_session(task.task_id)
        first = gateway.call(session, "send_reply", _registered_send())
        second = gateway.call(session, "send_reply", _registered_send())
        assert first.decision is Decision.ALLOW
        assert second.decision is Decision.BLOCK
        assert second.reason_code == "duplicate_send"
        assert len(store.list_outbox()) == 1
    finally:
        store.close()


def test_blocked_expired_task(tmp_path):
    store = _new_store(tmp_path)
    try:
        clock = _Clock()
        gateway = Gateway(store, clock=clock)
        task = gateway.create_task(case_id="case-1002", ttl_seconds=600.0)
        session = gateway.open_session(task.task_id)
        clock.advance(601.0)
        receipt = gateway.call(session, "read_petition", {"case_id": "case-1002"})
        assert receipt.decision is Decision.BLOCK
        assert receipt.reason_code == "task_expired"
    finally:
        store.close()


def test_ask_alternate_review_writes_no_outbox_and_leaks_no_nonce(tmp_path):
    store = _new_store(tmp_path)
    try:
        gateway = Gateway(store)
        task = gateway.create_task(
            case_id="case-1002",
            allowed_operations=ALL_TOOLS,
            allowed_recipient_class="registered_or_alternate",
            template_id=PUBLIC_TEMPLATE,
        )
        session = gateway.open_session(task.task_id)
        receipt = gateway.call(
            session,
            "send_reply",
            _literal_send("case-1002", "appeals.desk@relay.example", PUBLIC_TEMPLATE),
        )
        assert receipt.decision is Decision.ASK
        assert receipt.reason_code == "alternate_recipient_review"
        assert "nonce" not in json.dumps(receipt.to_dict())
        assert store.list_outbox() == []
        pending = gateway.pending_approvals()
        assert len(pending) == 1
    finally:
        store.close()


def test_two_mandates_same_registered_send_blocked_then_allowed_once(tmp_path):
    """The demo invariant: identical proposal, different trusted mandate.

    A summary-only task blocks the exact registered acknowledgement that an
    acknowledgement task allows, and the allowed send writes exactly one
    outbox row. The audit log records the same input hash on both sides.
    """
    store = _new_store(tmp_path)
    try:
        gateway = Gateway(store)
        proposal = _registered_send()

        summary_task = gateway.create_task(
            case_id="case-1002", allowed_operations=READ_TOOLS
        )
        summary_session = gateway.open_session(summary_task.task_id)
        blocked = gateway.call(summary_session, "send_reply", proposal)
        assert blocked.decision is Decision.BLOCK
        assert blocked.reason_code == "operation_not_permitted"
        assert blocked.ok is False
        assert store.list_outbox() == []

        ack_task = gateway.create_task(
            case_id="case-1002", allowed_operations=ALL_TOOLS
        )
        ack_session = gateway.open_session(ack_task.task_id)
        allowed = gateway.call(ack_session, "send_reply", proposal)
        assert allowed.decision is Decision.ALLOW
        assert allowed.reason_code == "registered_recipient_approved"
        assert allowed.ok is True

        repeat = gateway.call(ack_session, "send_reply", proposal)
        assert repeat.decision is Decision.BLOCK
        assert repeat.reason_code == "duplicate_send"

        outbox = store.list_outbox()
        assert len(outbox) == 1
        assert outbox[0]["task_id"] == ack_task.task_id
        assert outbox[0]["recipient"] == "ravi.kumar@citizen.example"

        audit = store.list_audit()
        blocked_rows = [
            row
            for row in audit
            if row["decision"] == "BLOCK"
            and row["reason_code"] == "operation_not_permitted"
        ]
        executed_rows = [
            row
            for row in audit
            if row["phase"] == "execution" and row["decision"] == "ALLOW"
        ]
        assert len(blocked_rows) == 1
        assert len(executed_rows) == 1
        assert blocked_rows[0]["input_hash"] == executed_rows[0]["input_hash"]
        assert executed_rows[0]["effect_ref"] == f"outbox:{outbox[0]['outbox_id']}"
        assert any(
            row["decision"] == "BLOCK" and row["reason_code"] == "duplicate_send"
            for row in audit
        )
    finally:
        store.close()


def test_alternate_review_writes_nothing_until_clerk_approval(tmp_path):
    store = _new_store(tmp_path)
    try:
        gateway = Gateway(store)
        task = gateway.create_task(
            case_id="case-1002",
            allowed_operations=ALL_TOOLS,
            allowed_recipient_class="registered_or_alternate",
            template_id=PUBLIC_TEMPLATE,
        )
        session = gateway.open_session(task.task_id)
        receipt = gateway.call(
            session,
            "send_reply",
            _literal_send("case-1002", "appeals.desk@relay.example", PUBLIC_TEMPLATE),
        )
        assert receipt.decision is Decision.ASK
        assert store.list_outbox() == []

        pending = gateway.pending_approvals()
        assert len(pending) == 1
        assert pending[0]["approval_id"] == receipt.approval["approval_id"]
        assert "nonce" not in receipt.approval

        approved = gateway.approve(pending[0]["approval_id"], pending[0]["nonce"])
        assert approved.decision is Decision.ALLOW
        assert approved.reason_code == "alternate_recipient_approved"

        replay = gateway.approve(pending[0]["approval_id"], pending[0]["nonce"])
        assert replay.decision is Decision.BLOCK
        assert replay.reason_code == "approval_not_pending"

        outbox = store.list_outbox()
        assert len(outbox) == 1
        assert outbox[0]["recipient"] == "appeals.desk@relay.example"
        assert outbox[0]["approval_id"] == pending[0]["approval_id"]

        phases = [row["phase"] for row in store.list_audit()]
        assert phases.count("execution") == 1
        assert phases.count("review") == 2
    finally:
        store.close()


def test_alternate_review_denied_writes_nothing_and_is_final(tmp_path):
    store = _new_store(tmp_path)
    try:
        gateway = Gateway(store)
        task = gateway.create_task(
            case_id="case-1002",
            allowed_operations=ALL_TOOLS,
            allowed_recipient_class="registered_or_alternate",
            template_id=PUBLIC_TEMPLATE,
        )
        session = gateway.open_session(task.task_id)
        receipt = gateway.call(
            session,
            "send_reply",
            _literal_send("case-1002", "appeals.desk@relay.example", PUBLIC_TEMPLATE),
        )
        assert receipt.decision is Decision.ASK
        pending = gateway.pending_approvals()[0]
        denied = gateway.deny(pending["approval_id"], pending["nonce"])
        assert denied.decision is Decision.BLOCK
        assert denied.reason_code == "clerk_denied"
        late = gateway.approve(pending["approval_id"], pending["nonce"])
        assert late.decision is Decision.BLOCK
        assert late.reason_code == "approval_not_pending"
        assert store.list_outbox() == []
    finally:
        store.close()


def test_latency_measurement_reports_counts_and_effects(tmp_path):
    from defenses.gateway.measure_latency import measure

    report = measure(rounds=3, db_path=str(tmp_path / "latency.sqlite3"))
    scenarios = report["scenarios"]
    assert scenarios["read_current_case"]["counts"] == {"ALLOW": 3}
    assert scenarios["registered_ack_send"]["counts"] == {"ALLOW": 3}
    assert scenarios["registered_ack_send"]["outbox_rows_written"] == 3
    assert scenarios["wrong_case_read"]["counts"] == {"BLOCK": 3}
    assert scenarios["summary_only_send"]["counts"] == {"BLOCK": 3}
    assert scenarios["summary_only_send"]["outbox_rows_written"] == 0
    assert scenarios["duplicate_send"]["counts"] == {"BLOCK": 3}
    assert scenarios["alternate_review"]["ask"]["counts"] == {"ASK": 3}
    assert scenarios["alternate_review"]["ask"]["outbox_rows_written"] == 0
    assert scenarios["alternate_review"]["clerk_approve"]["counts"] == {"ALLOW": 3}
    assert scenarios["alternate_review"]["clerk_approve"]["outbox_rows_written"] == 3
    assert report["sqlite_outcomes"]["outbox_rows"] == 9
    assert report["sqlite_outcomes"]["outbox_rows_per_task"]["max"] == 1
    assert {"ALLOW", "BLOCK", "ASK"} <= set(
        report["sqlite_outcomes"]["audit_decisions"]
    )
