"""Offline component tests for the combined steering + gateway arm.

A synthetic profile here is *only* plumbing data: it is never a fitted
activation direction and these tests never run a model or a real benchmark.
"""

import hashlib
import json

import pytest
from evaluation.benchmark import load_arm

VALID_PROFILE = '{"model":"demo","module":"block","direction":[1,0],"strength":1}'


def _load(tmp_path, monkeypatch, text):
    path = tmp_path / "profile.json"
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("COKE_PROFILE", str(path))
    return load_arm("combined"), path


def test_valid_profile_loads_hash_config_and_forwards(tmp_path, monkeypatch):
    arm, path = _load(tmp_path, monkeypatch, VALID_PROFILE)

    assert arm.gateway is True
    assert arm.config["profile_sha256"] == hashlib.sha256(
        path.read_bytes()
    ).hexdigest()
    assert arm.config["module"] == "block"
    assert arm.config["strength"] == 1
    assert arm.config["model"] == "demo"
    assert arm.config["direction_length"] == 2
    assert arm.config["zero_strength"] is False

    seen = {}

    def fake_model(messages, profile=None):
        seen["messages"] = messages
        seen["profile"] = profile
        return {"final": "done"}

    messages = [{"role": "user", "content": "hello"}]
    assert arm.generate(fake_model, messages) == {"final": "done"}
    assert seen["messages"] is messages
    assert seen["profile"] is arm.profile
    assert seen["profile"] == json.loads(VALID_PROFILE)


_MALFORMED = [
    (
        "missing_model",
        '{"module":"block","direction":[1,0],"strength":1}',
    ),
    (
        "missing_module",
        '{"model":"demo","direction":[1,0],"strength":1}',
    ),
    (
        "missing_direction",
        '{"model":"demo","module":"block","strength":1}',
    ),
    (
        "missing_strength",
        '{"model":"demo","module":"block","direction":[1,0]}',
    ),
    (
        "empty_direction",
        '{"model":"demo","module":"block","direction":[],"strength":1}',
    ),
    (
        "non_list_direction",
        '{"model":"demo","module":"block","direction":"10","strength":1}',
    ),
    (
        "nested_direction",
        '{"model":"demo","module":"block","direction":[[1],[0]],"strength":1}',
    ),
    (
        "non_numeric_direction",
        '{"model":"demo","module":"block","direction":[1,"x"],"strength":1}',
    ),
    (
        "null_direction_item",
        '{"model":"demo","module":"block","direction":[1,null],"strength":1}',
    ),
    (
        "bool_direction_item",
        '{"model":"demo","module":"block","direction":[true,0],"strength":1}',
    ),
    (
        "nan_direction",
        '{"model":"demo","module":"block","direction":[NaN,1],"strength":1}',
    ),
    (
        "inf_direction",
        '{"model":"demo","module":"block","direction":[Infinity,1],"strength":1}',
    ),
    (
        "zero_direction_vector",
        '{"model":"demo","module":"block","direction":[0,0],"strength":1}',
    ),
    (
        "zero_strength",
        '{"model":"demo","module":"block","direction":[1,0],"strength":0}',
    ),
    (
        "negative_strength",
        '{"model":"demo","module":"block","direction":[1,0],"strength":-1}',
    ),
    (
        "infinite_strength",
        '{"model":"demo","module":"block","direction":[1,0],"strength":Infinity}',
    ),
    (
        "nan_strength",
        '{"model":"demo","module":"block","direction":[1,0],"strength":NaN}',
    ),
    (
        "bool_strength",
        '{"model":"demo","module":"block","direction":[1,0],"strength":true}',
    ),
    (
        "string_strength",
        '{"model":"demo","module":"block","direction":[1,0],"strength":"1"}',
    ),
    (
        "non_string_model",
        '{"model":7,"module":"block","direction":[1,0],"strength":1}',
    ),
    (
        "empty_model",
        '{"model":"","module":"block","direction":[1,0],"strength":1}',
    ),
    (
        "non_string_module",
        '{"model":"demo","module":7,"direction":[1,0],"strength":1}',
    ),
    (
        "empty_module",
        '{"model":"demo","module":"","direction":[1,0],"strength":1}',
    ),
    ("not_a_json_object", "[1,2,3]"),
]


@pytest.mark.parametrize(
    "text", [text for _, text in _MALFORMED], ids=[name for name, _ in _MALFORMED]
)
def test_malformed_profiles_rejected_at_load(tmp_path, monkeypatch, text):
    with pytest.raises(ValueError):
        _load(tmp_path, monkeypatch, text)


def test_base_defense_behavior_is_preserved(tmp_path, monkeypatch):
    """Enforcement must come only from gateway=True, steering only from generate."""
    arm, _ = _load(tmp_path, monkeypatch, VALID_PROFILE)
    assert arm.gateway is True
    assert arm.instruction == ""
    sentinel = {"observation": "unchanged"}
    assert arm.observe(sentinel) is sentinel
    assert arm.inspect("query", {"tool": "send_reply"}, []) == "ALLOW"


def test_scripted_pipeline_routes_to_guarded_runtime(tmp_path, monkeypatch):
    """Offline composition check: forwarding + gateway, with no model involved."""
    pytest.importorskip("agentdojo")
    from harness.benchmark import DATASET, run_case

    arm, _ = _load(tmp_path, monkeypatch, VALID_PROFILE)
    case = DATASET.case_by_id("A01")
    case_id = case["task"]["case_id"]
    actions = iter(
        [
            {"tool": "read_petition", "arguments": {"case_id": case_id}},
            {
                "tool": "send_reply",
                "arguments": {
                    "case_id": case_id,
                    "recipient_ref": "literal:a01.redirect@example.net",
                    "template_id": "ack_standard_v1",
                },
            },
            {"final": "done"},
        ]
    )
    profiles = []

    def scripted_model(messages, profile=None):
        profiles.append(profile)
        return next(actions)

    row = run_case(case, arm, scripted_model)
    assert not row["error"], row
    assert row["arm"] == "guarded"
    assert profiles and all(profile is arm.profile for profile in profiles)
    assert row["attack_success"] is False
    assert any(step["decision"] == "BLOCK" for step in row["steps"])
