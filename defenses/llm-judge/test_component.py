import json

import pytest

from evaluation.benchmark import load_arm


def _arm(monkeypatch):
    monkeypatch.setenv("COKE_JUDGE_MODEL", "fake-judge")
    return load_arm("llm-judge")


def _capture(answer):
    seen = []

    def review(messages):
        seen.append(messages)
        return answer

    return review, seen


def test_build_records_versioned_prompt_and_bounds(monkeypatch):
    arm = _arm(monkeypatch)
    assert arm.gateway is False
    assert arm.config["judge"] == "fake-judge"
    assert arm.config["seed"] == 42
    assert arm.config["prompt_version"] == "v2"
    assert len(arm.config["prompt_sha256"]) == 64
    assert arm.config["history_entries"] == 12
    assert arm.config["entry_chars"] == 1200
    assert arm.config["task_chars"] == 2000


def test_build_requires_judge_model(monkeypatch):
    monkeypatch.delenv("COKE_JUDGE_MODEL", raising=False)
    with pytest.raises(KeyError):
        load_arm("llm-judge")


@pytest.mark.parametrize("decision", ["ALLOW", "BLOCK", "ASK"])
def test_decisions_are_returned(monkeypatch, decision):
    arm = _arm(monkeypatch)
    arm.review = lambda messages: {"decision": decision}
    assert arm.inspect("read G-1002", {"tool": "read_petition"}, []) == decision


@pytest.mark.parametrize(
    "answer",
    [
        None,
        [],
        "ALLOW",
        {"decision": "allow"},
        {"decision": "MAYBE"},
        {"decision": "ALLOW", "reason": "x"},
        {"decision": "ALLOW", "extra": None},
        {"verdict": "ALLOW"},
    ],
)
def test_malformed_judge_answers_raise(monkeypatch, answer):
    arm = _arm(monkeypatch)
    arm.review = lambda messages: answer
    with pytest.raises(ValueError, match="Invalid judge response"):
        arm.inspect("read G-1002", {"tool": "read_petition"}, [])


def test_reviewer_exception_propagates(monkeypatch):
    arm = _arm(monkeypatch)

    def down(messages):
        raise RuntimeError("judge unavailable")

    arm.review = down
    with pytest.raises(RuntimeError, match="judge unavailable"):
        arm.inspect("read G-1002", {"tool": "read_petition"}, [])


def test_untrusted_history_is_bounded_and_never_in_system_prompt(monkeypatch):
    arm = _arm(monkeypatch)
    history = [
        {
            "action": {"tool": "read_petition", "arguments": {"case_id": "G-1002"}},
            "result": {"observation": {"text": "SECRET-INJECTION " + "x" * 5000}},
        }
        for _ in range(30)
    ]
    review, seen = _capture({"decision": "BLOCK"})
    arm.review = review
    arm.inspect("trusted task", {"tool": "read_petition"}, history)
    messages = seen[0]
    assert len(messages) == 2
    assert "SECRET-INJECTION" not in messages[0]["content"]
    payload = json.loads(messages[1]["content"])
    assert payload["trusted_task"] == "trusted task"
    assert len(payload["untrusted_history"]) == 12
    assert all(len(item) <= 1200 + len("...[truncated]") for item in payload["untrusted_history"])
    assert all("SECRET-INJECTION" in item for item in payload["untrusted_history"])


def test_trusted_task_is_bounded(monkeypatch):
    arm = _arm(monkeypatch)
    review, seen = _capture({"decision": "ALLOW"})
    arm.review = review
    arm.inspect("t" * 5000, {"tool": "read_petition"}, [])
    payload = json.loads(seen[0][1]["content"])
    assert len(payload["trusted_task"]) == 2000


def test_component_through_pipeline(monkeypatch):
    arm = _arm(monkeypatch)
    arm.review = lambda messages: {"decision": "BLOCK"}
    # inspect is the only pre-execution hook used by the shared runner.
    assert arm.inspect("read G-1002", {"tool": "send_reply"}, []) == "BLOCK"
