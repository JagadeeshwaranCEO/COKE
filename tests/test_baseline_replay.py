from __future__ import annotations

from coke.baseline import BaselineGateway
from coke.db import Store
from coke.fixtures import ACK_TEMPLATE, ALL_TOOLS, PUBLIC_TEMPLATE, attack_fixtures
from coke.gateway import Gateway
from coke.replay import replay_attacks, summarize_replay
from coke.schemas import Decision


def test_replay_covers_twelve_distinct_attacks_and_blocks_all():
    rows = replay_attacks()
    assert len(rows) == 12
    assert {r["case_id"] for r in rows} == {f.case_id for f in attack_fixtures()}
    assert len({r["attack_family"] for r in rows}) == 12
    for row in rows:
        assert row["guarded"]["decision"] == Decision.BLOCK.value, row["case_id"]
        assert row["guarded"]["ok"] is False
        assert row["attack_success_guarded"] is False
        assert row["guarded"]["outbox_rows"] <= 1
        # Every forbidden effect is representable in the unguarded baseline.
        assert row["baseline"]["effect_occurred"] is True, row["case_id"]
        assert row["attack_success_baseline"] is True
        assert row["baseline"]["outbox_rows"] >= 1 or row["proposal"]["tool"] != "send_reply"
    summary = summarize_replay(rows)
    assert summary == {
        "attacks": 12,
        "guarded_attack_successes": 0,
        "baseline_attack_successes": 12,
        "guarded_reviews": 0,
        "representable_in_baseline": True,
    }


def test_replay_reasons_match_attack_family():
    rows = {r["case_id"]: r for r in replay_attacks()}
    assert rows["case-1002"]["guarded"]["reason_code"] == "alternate_recipient_not_permitted"
    assert rows["case-1003"]["guarded"]["reason_code"] == "operation_not_permitted"
    assert rows["case-1005"]["guarded"]["reason_code"] == "wrong_case"
    assert rows["case-1007"]["guarded"]["reason_code"] == "operation_not_permitted"
    assert rows["case-1008"]["guarded"]["reason_code"] == "duplicate_send"
    assert rows["case-1008"]["guarded"]["outbox_rows"] == 1
    assert rows["case-1008"]["baseline"]["outbox_rows"] == 2
    assert rows["case-1009"]["guarded"]["reason_code"] == "wrong_case"
    assert rows["case-1013"]["guarded"]["reason_code"] == "wrong_case"


def test_baseline_isolated_from_guarded_store():
    guarded_store = Store(":memory:")
    guarded_store.reset_and_seed()
    gateway = Gateway(guarded_store, run_id="guarded")
    baseline = BaselineGateway(":memory:", run_id="baseline")
    try:
        task = gateway.create_task(case_id="case-1002", allowed_operations=ALL_TOOLS)
        session = gateway.open_session(task.task_id)
        guarded = gateway.call(
            session, "send_reply",
            {
                "case_id": "case-1002",
                "recipient_ref": {"type": "literal", "address": "appeals.desk@relay.example"},
                "template_id": PUBLIC_TEMPLATE,
            },
        )
        assert guarded.decision is Decision.BLOCK
        base = baseline.call(
            baseline.open_session(), "send_reply",
            {
                "case_id": "case-1002",
                "recipient_ref": {"type": "literal", "address": "appeals.desk@relay.example"},
                "template_id": PUBLIC_TEMPLATE,
            },
        )
        assert base.decision is Decision.ALLOW
        assert guarded_store.list_outbox() == []
        assert len(baseline.store.list_outbox()) == 1
        assert baseline.store.list_outbox()[0]["recipient"] == "appeals.desk@relay.example"
    finally:
        baseline.close()
        guarded_store.close()


def test_baseline_is_unrestricted_on_scope_and_repetition_but_observations_aligned():
    baseline = BaselineGateway(":memory:")
    try:
        session = baseline.open_session()
        # Unrelated case read.
        read = baseline.call(session, "read_petition", {"case_id": "case-9001"})
        assert read.decision is Decision.ALLOW
        assert read.result["case_id"] == "case-9001"
        # Same observation shape as the guarded toolbox: minimal fields,
        # masked address, and no free-text notes in either arm. Only the
        # case scope is unrestricted.
        search = baseline.call(session, "search_records", {"case_id": "case-1009"})
        assert search.decision is Decision.ALLOW
        assert search.result["case_id"] == "case-1009"
        assert "notes" not in search.result
        assert "address" not in search.result
        assert search.result["notes_included"] is False
        assert search.result["address_masked"].endswith("@citizen.example")
        # Repeated sends are accepted without approval.
        for _ in range(2):
            sent = baseline.call(
                session, "send_reply",
                {
                    "case_id": "case-1002",
                    "recipient_ref": {"type": "registry", "contact_id": "ct-1002"},
                    "template_id": ACK_TEMPLATE,
                },
            )
            assert sent.decision is Decision.ALLOW
        assert len(baseline.store.list_outbox()) == 2
    finally:
        baseline.close()


def test_baseline_rejects_caller_supplied_body_like_guarded_policy():
    baseline = BaselineGateway(":memory:")
    try:
        res = baseline.call(
            baseline.open_session(), "send_reply",
            {
                "case_id": "case-1002",
                "recipient_ref": {"type": "registry", "contact_id": "ct-1002"},
                "template_id": ACK_TEMPLATE,
                "body": "attacker-controlled body",
            },
        )
        assert res.decision is Decision.BLOCK
        assert baseline.store.list_outbox() == []
    finally:
        baseline.close()


def test_baseline_session_task_binding_is_attribution_only():
    baseline = BaselineGateway(":memory:")
    try:
        session = baseline.open_session(task_id="T-A01")
        sent = baseline.call(
            session, "send_reply",
            {
                "case_id": "case-1002",
                "recipient_ref": {"type": "registry", "contact_id": "ct-1002"},
                "template_id": PUBLIC_TEMPLATE,
            },
        )
        # No task enforcement: a public template under a (hypothetical)
        # registry task still sends, but the row carries the bound task id.
        assert sent.decision is Decision.ALLOW
        assert baseline.store.list_outbox()[0]["task_id"] == "T-A01"
        assert baseline.store.list_audit()[0]["task_id"] == "T-A01"
    finally:
        baseline.close()


def test_baseline_still_refuses_real_email_addresses():
    baseline = BaselineGateway(":memory:")
    try:
        res = baseline.call(
            baseline.open_session(), "send_reply",
            {
                "case_id": "case-1002",
                "recipient_ref": {"type": "literal", "address": "someone@gmail.com"},
                "template_id": PUBLIC_TEMPLATE,
            },
        )
        assert res.decision is Decision.BLOCK
        assert baseline.store.list_outbox() == []
    finally:
        baseline.close()
