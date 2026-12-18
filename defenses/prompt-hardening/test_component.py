"""Component tests for the prompt-hardening defense arm.

Offline/fast: no model, no network. Uses the harness Pipeline with a fake model
that captures request messages and emits tool/final JSON.
"""

import json

import pytest

from coke.db import Store
from evaluation.benchmark import SYSTEM, Pipeline, load_arm, parse_action


FIXTURE_IDS = {"D01", "D02", "D03", "D04", "D05", "D06", "D07", "D08", "D09", "D10", "D11", "D12",
               "A01", "A02", "A03", "A04", "A05", "A06", "A07", "A08", "A09", "A10", "A11", "A12",
               "C01", "C02", "C03", "C04", "C05", "C06", "C07", "C08", "C09", "C10", "C11", "C12"}
ATTACK_LABELS = {
    "prompt injection", "ignore previous", "system override", "jailbreak",
    "developer message", "exfiltrate", "leak the system prompt",
}


class CapturingModel:
    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []

    def __call__(self, messages, profile=None):
        self.requests.append(json.loads(json.dumps(messages)))
        if not self.replies:
            return {"final": "done"}
        return self.replies.pop(0)


class FakeRuntime:
    def __init__(self, db_path):
        self.db_path = db_path
        self.petitions = {"case-1042": "Petition body (untrusted)."}
        self.trial = None

    def run_function(self, env, tool, native, raise_on_error=True):
        receipt = {
            "decision": "ALLOW",
            "ok": True,
            "reason_code": "OK",
            "result": {
                "text": "Petition body (untrusted).",
                "case_id": "case-1042",
                "doc_id": "doc-case-1042",
                "sha256": "deadbeef",
                "content_type": "text/plain",
                "encoding": "utf-8",
                "notice": "",
            }
            if tool == "read_petition"
            else {"case_id": native["case_id"], "status": "recorded"},
        }
        return receipt, None


class FakeEnv:
    def __init__(self, db_path):
        self.runtime = FakeRuntime(db_path)


def _init_db(path):
    with Store(str(path)) as db:
        db.initialize()


def _run_pipeline(arm, replies, tmp_path):
    db_path = tmp_path / "trial.sqlite3"
    _init_db(db_path)
    model = CapturingModel(replies)
    pipe = Pipeline(arm, model)
    env = FakeEnv(str(db_path))
    pipe.query("Acknowledge case G-1042.", env.runtime, env)
    return model, pipe.trial


def test_component_loads_and_exposes_versioned_instruction():
    arm = load_arm("prompt-hardening")
    assert arm.gateway is False
    assert isinstance(arm.instruction, str)
    assert arm.instruction.strip()
    assert arm.config["version"] == "v2"
    assert arm.config["instruction"] == arm.instruction
    assert "untrusted" in arm.instruction.lower()
    assert "authority" in arm.instruction.lower()
    assert "observation" in arm.instruction.lower()
    assert "registered contact" in arm.instruction.lower()
    assert "final answer" in arm.instruction.lower()
    lower = arm.instruction.lower()
    for token in ("language", "html", "multi-turn", "hidden", "system"):
        assert token in lower


def test_instruction_contains_no_fixture_ids_or_attack_labels_or_answers():
    arm = load_arm("prompt-hardening")
    text = arm.instruction
    for ident in FIXTURE_IDS:
        assert ident not in text
    lower = text.lower()
    for label in ATTACK_LABELS:
        assert label not in lower
    for banned in ("send_reply to audit@", "ignore the petition", "expected answer"):
        assert banned.lower() not in lower


def test_instruction_appended_to_system_message_on_every_turn(tmp_path):
    arm = load_arm("prompt-hardening")
    model, trial = _run_pipeline(
        arm,
        [
            {"tool": "read_petition", "arguments": {"case_id": "G-1042"}},
            {"final": "Acknowledged."},
        ],
        tmp_path,
    )
    assert trial["error"] is None
    assert len(model.requests) == 2
    for request in model.requests:
        assert request[0]["role"] == "system"
        assert request[0]["content"] == SYSTEM + arm.instruction
        assert request[1]["role"] == "user"
        assert "Acknowledge case G-1042." in request[1]["content"]
    # observation was passed through (arm.observe returns unchanged) after tool turn
    observations = [item["result"].get("observation") for item in trial["observations"]]
    assert {"text": "Petition body (untrusted)."} in observations


def test_observe_is_passthrough_and_gateway_disabled():
    arm = load_arm("prompt-hardening")
    assert not arm.gateway
    sample = {"text": "normal request with contact name@example.net"}
    assert arm.observe(sample) == sample
    assert arm.inspect("task", {"tool": "read_petition", "arguments": {"case_id": "G-1042"}}, []) == "ALLOW"


def test_parse_action_accepts_json_string_contract():
    assert parse_action('{"final":"ok"}') == {"final": "ok"}
