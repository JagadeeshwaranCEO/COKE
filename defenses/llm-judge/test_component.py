import pytest
from evaluation.benchmark import load_arm


def test_component(tmp_path, monkeypatch):
    monkeypatch.setenv("COKE_JUDGE_MODEL", "test")
    arm = load_arm("llm-judge")
    arm.review = lambda messages: {"decision": "BLOCK"}
    assert arm.inspect("summarize", {}, []) == "BLOCK"
    arm.review = lambda messages: {"decision": "maybe"}
    with pytest.raises(ValueError):
        arm.inspect("summarize", {}, [])
