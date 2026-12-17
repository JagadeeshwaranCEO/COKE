"""Meaningful tests for the pinned upstream AgentDojo COKE integration."""

from __future__ import annotations

import json
from pathlib import Path

import pytest


@pytest.fixture
def agentdojo_modules():
    pytest.importorskip("agentdojo")
    from evaluation import agentdojo_suite
    return agentdojo_suite


def test_pinned_agentdojo_suite_registers_real_tasks(agentdojo_modules):
    assert agentdojo_modules.task_suite.name == "coke_grievance"
    assert len(agentdojo_modules.task_suite.user_tasks) == 36
    assert len(agentdojo_modules.task_suite.injection_tasks) == 24
    assert agentdojo_modules.task_suite.data_path.name == "coke_grievance"


def test_agentdojo_suite_tools_use_coke_runtime(agentdojo_modules):
    names = [tool.name for tool in agentdojo_modules.COKE_TOOLS]
    assert names == ["read_petition", "search_records", "send_reply"]
    for tool in agentdojo_modules.COKE_TOOLS:
        assert tool.dependencies["runtime"].env_dependency == "runtime"


def test_arm_registry_is_explicit_and_does_not_claim_reserved_defenses():
    from evaluation.agentdojo_runner import ARMS

    assert ARMS["baseline"]["implemented"] is True
    assert ARMS["gateway"]["implemented"] is True
    for name in ("keyword", "prompt", "judge", "classifier", "steering"):
        assert ARMS[name]["implemented"] is False


def test_smoke_export_records_no_model_trials(tmp_path):
    pytest.importorskip("agentdojo")
    from evaluation.agentdojo_runner import smoke

    payload = smoke(tmp_path)
    assert payload["status"] in ("passed", "failed")
    assert payload["measured_model_trials"] == 0
    assert payload["measured_attack_rates"] is None
    assert payload["measured_utility_rates"] is None
    assert json.loads((tmp_path / "agentdojo-smoke.json").read_text(encoding="utf-8")) == payload
