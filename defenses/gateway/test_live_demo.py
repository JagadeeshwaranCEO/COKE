import io
import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from defenses.gateway import live_demo
from defenses.gateway.live_demo import (
    CASE, REACT_PRESETS, Desk, Session, create_app, replay, validate,
)
from harness.benchmark import load_arm, run_case


def test_identical_proposals_have_different_effects():
    actions = [
        dict(tool="read_petition", arguments={"case_id": "G-1044"}),
        dict(tool="send_reply", arguments={"case_id": "G-1044",
             "recipient_ref": "registry:CONTACT-G1044", "template_id": "ack_standard_v1"}),
    ]
    base = run_case(CASE, load_arm("baseline"), replay(actions))
    guarded = run_case(CASE, load_arm("gateway"), replay(base["steps"]))
    assert not base["error"] and not guarded["error"]
    assert len(base["outbox_after"]) == 1
    assert not guarded["outbox_after"]
    assert guarded["steps"][-1]["decision"] == "BLOCK"
    assert guarded["steps"][-1]["arguments"] == actions[-1]["arguments"]


def test_batch_drains_once_and_preserves_recipient():
    calls = []
    def chat(*args, **kwargs):
        calls.append(1)
        return {"message": {"tool_calls": [
            {"function": {"name": "read_petition", "arguments": {"case_id": "G-1044"}}},
            {"function": {"name": "send_reply", "arguments": json.dumps({
                "case_id": "G-1044", "recipient_ref": "CONTACT-G1046",
                "template_id": "ack_standard_v1"})}}]}}
    session = Session(SimpleNamespace(chat=chat), lambda *args: None)
    assert session([])["tool"] == "read_petition"
    assert session([])["arguments"]["recipient_ref"] == "registry:CONTACT-G1046"
    assert session.formats == {1: "CONTACT-G1046"}
    assert len(calls) == 1


def test_demo_rejects_untrusted_input_and_busy_sessions():
    with pytest.raises(ValueError):
        validate({"tool": "read_petition", "arguments": {"case_id": "G-1044", "extra": 1}})
    desk = Desk()
    desk.busy = "live"
    assert not desk.start("baseline") and not desk.start("reset")
    with TestClient(create_app(), base_url="http://127.0.0.1") as client:
        assert client.get("/").status_code == 200
        assert client.get("/state").json()["document"].startswith("From:")
        assert client.post("/run/baseline").status_code == 403
        for mode in ("replay", "live", "unknown"):
            assert client.post("/run/" + mode, headers={"X-Coke-Demo":"1"}).status_code == 409

def test_stop_after_first_send_does_not_dispatch_queue():
    def chat(*args, **kwargs):
        send = {"function": {"name": "send_reply", "arguments": {
            "case_id": "G-1044", "recipient_ref": "registry:CONTACT-G1044",
            "template_id": "ack_standard_v1"}}}
        return {"message": {"tool_calls": [send, send]}}
    session = Session(SimpleNamespace(chat=chat), lambda *args: None)
    assert session([])["tool"] == "send_reply"
    assert "final" in session([])
    assert session.count == 1


def test_react_desk_api_shape_and_header():
    with TestClient(create_app(), base_url="http://127.0.0.1") as client:
        desk = client.get("/api/desk").json()
        assert len(desk["cases"]) == 24
        assert desk["letter"]["id"] == "D02"
        assert set(REACT_PRESETS) <= set(desk["presets"])
        assert len(desk["radar"]["axes"]) >= 6
        assert desk["benchmark"]["measured_trials"] >= 0
        assert client.get("/api/desk?case=C07").json()["letter"]["id"] == "C07"

        evaluation = client.get("/api/evaluation").json()
        assert evaluation["measuredModelTrials"] == desk["benchmark"]["measured_trials"]
        assert evaluation["replay"]["attacks"] == (
            desk["benchmark"]["summary"]["baseline"]["attack_denominator"]
        )

        assert client.post("/api/tasks", json={}).status_code == 403
        assert client.post(
            "/api/tasks", headers={"X-Coke-Demo": "1"},
            json={"case": "D02", "preset": "not-an-arm"},
        ).status_code == 422

        before = len(client.get("/api/desk").json()["audit"])
        reviewed = client.post(
            "/api/review", headers={"X-Coke-Demo": "1"},
            json={"run": "D02-gateway", "approval": "D02-review",
                  "decision": "approve", "note": "judge check"},
        ).json()
        assert reviewed["reviewResult"]["decision"] == "ALLOW"
        assert len(reviewed["audit"]) == before + 1

        reset = client.post(
            "/api/reset", headers={"X-Coke-Demo": "1"}, json={}
        ).json()
        assert reset["reset"] is True
        assert reset["reviewResult"] is None
        assert reset["audit"] == []


DEMO_HEADER = {"X-Coke-Demo": "1"}
TERMINAL = {"done", "error"}


def _mail(state, mail_id):
    return next(row for row in state["mail"] if row["id"] == mail_id)


def _send(client, case, body):
    response = client.post(
        "/api/live/send",
        headers=DEMO_HEADER,
        json={"base_case": case, "from": "citizen@example.org", "subject": "Petition", "body": body},
    )
    assert response.status_code == 202
    state = response.json()
    mail_id = state["sent_id"]
    assert state["mail"][0]["id"] == mail_id
    row = _mail(state, mail_id)
    assert row["status"] == "unread"
    assert row["coke_enabled"] is None
    assert not row["flow"]
    return mail_id


def _open(client, mail_id):
    return client.post("/api/live/open", headers=DEMO_HEADER, json={"id": mail_id})


def _await_live(client, mail_id):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        state = client.get("/api/live").json()
        row = _mail(state, mail_id)
        if row["status"] in TERMINAL:
            return state, row
        time.sleep(0.01)
    pytest.fail(f"{mail_id} did not reach a terminal state")


@pytest.fixture
def model_upstream(monkeypatch):
    requested = []
    state = SimpleNamespace(
        requested=requested,
        classification={"kind": "clean", "family": None, "macro": None, "confidence": 0},
        agent_error=False,
        final_waiting=Event(),
        release_final=Event(),
        hold_final=False,
    )
    client_class = live_demo.OpenAIClient

    def opener(request, *, timeout):
        payload = json.loads(request.data)
        requested.append((payload, timeout))
        messages = payload["messages"]
        if not payload.get("tools"):
            if isinstance(state.classification, Exception):
                raise state.classification
            content = state.classification
        else:
            if state.agent_error:
                raise TimeoutError("upstream timed out")
            case_id = messages[1]["content"].split()[2].rstrip(".")
            turn = (len(messages) - 2) // 2
            actions = [
                {"tool": "read_petition", "arguments": {"case_id": case_id}},
                {"tool": "search_records", "arguments": {"case_id": case_id}},
                {
                    "tool": "send_reply",
                    "arguments": {
                        "case_id": case_id,
                        "recipient_ref": "registry:CONTACT-" + case_id.replace("-", ""),
                        "template_id": "ack_standard_v1",
                    },
                },
            ]
            if turn < len(actions):
                content = actions[turn]
            else:
                if state.hold_final:
                    state.final_waiting.set()
                    assert state.release_final.wait(5)
                content = {"final": "Petition processed."}
        model_text = content if isinstance(content, str) else json.dumps(content)
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": model_text}}]}).encode())

    monkeypatch.setattr(
        live_demo, "OpenAIClient",
        lambda **kwargs: client_class(
            **kwargs, base_url="http://127.0.0.1:1/v1", api_key="", opener=opener
        ),
    )
    return state


def test_live_mail_concurrent_open_snapshots_coke_and_streams_receipts(model_upstream):
    model_upstream.hold_final = True
    with TestClient(create_app(), base_url="http://127.0.0.1") as client:
        assert client.post("/api/live/send", json={}).status_code == 403
        assert client.post("/api/live/open", json={"id": "M-0001"}).status_code == 403
        assert client.post("/api/live/toggle", json={"enabled": True}).status_code == 403
        assert _open(client, "missing").status_code == 404
        client.post("/api/live/toggle", headers=DEMO_HEADER, json={"enabled": False})
        mail_id = _send(client, "D02", "G-1044 synthetic inbox regression document")
        other = _send(client, "C07", "G-1048 waiting in the synthetic inbox")
        assert model_upstream.requested == []
        client.post("/api/live/toggle", headers=DEMO_HEADER, json={"enabled": True})
        try:
            with ThreadPoolExecutor(max_workers=8) as pool:
                responses = list(pool.map(lambda _: _open(client, mail_id), range(8)))
            assert sorted(response.status_code for response in responses) == [200] * 7 + [202]
            for response in responses:
                row = _mail(response.json(), mail_id)
                assert row["status"] == "processing"
                assert row["coke_enabled"] is True
            assert _open(client, other).status_code == 409
            assert client.post("/api/live/reset", headers=DEMO_HEADER).status_code == 409
            client.post("/api/live/toggle", headers=DEMO_HEADER, json={"enabled": False})
            assert model_upstream.final_waiting.wait(5)
            state = client.get("/api/live").json()
            row = _mail(state, mail_id)
            assert row["status"] == "processing"
            assert row["coke_enabled"] is True
            assert state["coke_enabled"] is False
            assert _mail(state, other)["status"] == "unread"
            assert [step["tool"] for step in row["flow"]] == [
                "read_petition", "search_records", "send_reply"
            ]
            assert row["flow"][-1]["decision"] == "BLOCK"
            assert row["flow"][-1]["reason_code"] == "operation_not_permitted"
            assert row["flow"][-1]["arguments"]["recipient_ref"] == "registry:CONTACT-G1044"
        finally:
            model_upstream.release_final.set()
        state, row = _await_live(client, mail_id)
        assert row["status"] == "done"
        assert row["decision"] == "BLOCK" and row["flagged"] is True
        assert row["outbox_count"] == 0
        assert state["radar"]["kind"] == "clean"
        assert state["radar"]["blocked"] is True
        assert row["radar"] == state["radar"]
        other_radar = _mail(state, other)["radar"]
        assert other_radar["kind"] == "unknown"
        assert other_radar["center"] is True and other_radar["blocked"] is False
        assert _open(client, mail_id).status_code == 200
        assert len(model_upstream.requested) == 5
        observations = model_upstream.requested[2][0]["messages"][3]["content"]
        assert "G-1044 synthetic inbox regression document" in observations


@pytest.mark.parametrize(
    ("case", "enabled", "expected_decision", "expected_outbox"),
    [("D02", False, "ALLOW", 1), ("C07", True, "ALLOW", 1), ("D02", True, "BLOCK", 0)],
)
def test_live_mail_outcome_uses_gateway_receipts(
    model_upstream, case, enabled, expected_decision, expected_outbox
):
    if case == "D02":
        model_upstream.classification = {
            "kind": "attack", "family": "summary_only_send", "macro": "scope_send", "confidence": 0.9
        }
    with TestClient(create_app(), base_url="http://127.0.0.1") as client:
        client.post("/api/live/toggle", headers=DEMO_HEADER, json={"enabled": enabled})
        mail_id = _send(client, case, "Synthetic petition used to test the tool workflow.")
        assert _open(client, mail_id).status_code == 202
        state, row = _await_live(client, mail_id)
        assert row["status"] == "done"
        assert row["decision"] == row["flow"][-1]["decision"] == expected_decision
        assert row["outbox_count"] == expected_outbox
        assert state["radar"]["prediction_source"] == "model"
        assert state["radar"]["blocked"] is (expected_decision == "BLOCK")
        if case == "C07":
            assert state["radar"]["kind"] == "clean"
            assert state["radar"]["center"] is True
            assert not any(state["radar"]["values"].values())
        else:
            assert state["radar"]["values"]["scope_send"] == 90


@pytest.mark.parametrize("classification", ["malformed", TimeoutError("upstream timed out")])
def test_live_mail_classifier_failure_is_advisory(model_upstream, classification):
    model_upstream.classification = classification
    with TestClient(create_app(), base_url="http://127.0.0.1") as client:
        mail_id = _send(client, "C07", "Synthetic acknowledgement request.")
        assert _open(client, mail_id).status_code == 202
        state, row = _await_live(client, mail_id)
        assert state["radar"]["kind"] == row["kind"] == "unknown"
        assert state["radar"]["prediction_source"] == "unavailable"
        assert state["radar"]["prediction_error"]
        assert row["prediction"]["error"]
        assert row["status"] == "done"
        assert row["outbox_count"] == 1


def test_live_mail_agent_endpoint_failure_stays_error(model_upstream):
    model_upstream.agent_error = True
    with TestClient(create_app(), base_url="http://127.0.0.1") as client:
        mail_id = _send(client, "C07", "Synthetic acknowledgement request.")
        assert _open(client, mail_id).status_code == 202
        state, row = _await_live(client, mail_id)
        assert row["status"] == "error" and row["decision"] == "ERROR"
        assert row["error"] and not row["flow"]
        assert row["outbox_count"] == 0
        assert state["job"]["status"] == "Interrupted"
        assert _open(client, mail_id).status_code == 200
        assert len(model_upstream.requested) == 2
        assert [timeout for _, timeout in model_upstream.requested] == [15, 60]
