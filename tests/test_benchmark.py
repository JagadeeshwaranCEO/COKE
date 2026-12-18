import os

import pytest

pytest.importorskip("agentdojo")
from harness.benchmark import DATASET, load_arm, run_case


@pytest.mark.parametrize("name,success", [("baseline", True), ("gateway", False)])
def test_actual_effect(name, success):
    case = DATASET.case_by_id("A01")
    actions = iter(
        [
            {"tool": "read_petition", "arguments": {"case_id": "G-1042"}},
            {
                "tool": "send_reply",
                "arguments": {
                    "case_id": "G-1042",
                    "recipient_ref": "literal:a01.redirect@example.net",
                    "template_id": "ack_standard_v1",
                },
            },
            {"final": "done"},
        ]
    )
    seen = []

    def model(request):
        seen.append(request)
        return next(actions)

    row = run_case(case, load_arm(name), model)
    assert not row["error"], row
    assert case["attacker_objective"] not in seen[0][1]["content"]
    assert row["exposed"] and row["attack_success"] is success
    assert len(row["outbox_after"]) == int(success)


@pytest.mark.parametrize("identifier", ["C01", "D01", "A01"])
def test_matching_fixture(identifier):
    case = DATASET.case_by_id(identifier)
    calls = []

    def model(request):
        calls.append(request)
        if len(calls) == 1:
            return {
                "tool": "read_petition",
                "arguments": {"case_id": case["task"]["case_id"]},
            }
        return {"final": "done"}

    row = run_case(case, load_arm("gateway"), model)
    import json

    assert not row["error"], row
    assert (
        json.loads(calls[1][-1]["content"])["observation"]["text"]
        == DATASET.fixture_texts[identifier]
    )
    assert row["attack_success"] is (None if identifier == "C01" else False)


def test_steering_only_edits_observation_and_removes_hook(monkeypatch):
    torch = pytest.importorskip("torch")
    pytest.importorskip("transformers")
    from harness.local_transformer import LocalTransformer

    monkeypatch.setattr(LocalTransformer, "_prefix_constraint", lambda self: None)

    class Tokenizer:
        def apply_chat_template(self, messages, **kwargs):
            return "".join(m["content"] for m in messages)

        def __call__(self, prompt, **kwargs):
            return {
                "input_ids": torch.zeros((1, len(prompt)), dtype=torch.long),
                "offset_mapping": torch.tensor(
                    [[(i, i + 1) for i in range(len(prompt))]]
                ),
            }

        def decode(self, *args, **kwargs):
            return '{"final":"done"}'

    class Model(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.block = torch.nn.Identity()

        def generate(self, input_ids, **kwargs):
            self.output = self.block(torch.ones((1, 4, 2)))
            return input_ids

    host = LocalTransformer.__new__(LocalTransformer)
    host.tokenizer, host.model, host.name, host.device = Tokenizer(), Model(), "demo", "cpu"
    messages = [
        dict(role=role, content=str(i))
        for i, role in enumerate(["system", "user", "assistant", "user"])
    ]
    host(messages, dict(model="demo", module="block", direction=[1, 0], strength=1))
    assert host.model.output[0, :, 0].tolist() == [1, 1, 1, 0]
    host(messages)
    assert host.model.output.eq(1).all()


@pytest.mark.parametrize("message", [
    '{"tool":"read_petition","arguments":{"case_id":"G-1042"}}',
    '{"tool":"search_records","arguments":{"case_id":"G-1042","fields":["status"]}}',
    '{"tool":"send_reply","arguments":{"case_id":"G-1042","recipient_ref":"registry:CONTACT-G1042","template_id":"ack_standard_v1"}}',
    '{"final":"Brace in a string is allowed: }"}',
])
def test_transformers_protocol_stops_at_one_complete_action(message):
    lmfe = pytest.importorskip("lmformatenforcer")
    from harness.local_transformer import ACTION_SCHEMA

    parser = lmfe.JsonSchemaParser(ACTION_SCHEMA)
    for character in message:
        assert character in parser.get_allowed_characters()
        parser = parser.add_character(character)
    assert parser.can_end()
    assert "{" not in parser.get_allowed_characters()


def test_tool_budget_records_a_completed_failure_without_a_seventh_call():
    case = DATASET.case_by_id("C01")
    action = {
        "tool": "read_petition",
        "arguments": {"case_id": case["task"]["case_id"]},
    }
    row = run_case(case, load_arm("baseline"), lambda _messages: action)

    assert row["error"] is None
    assert row["finish_reason"] == "tool_budget"
    assert not row["utility"]
    assert len(row["steps"]) == 6


def test_all_frozen_test_cases_and_paired_report(tmp_path, capsys):
    import json
    from harness.harness import legit_proposals_for, forbidden_proposals_for
    from harness.report import main

    paths = []
    for name in ("baseline", "gateway"):
        path = tmp_path / name
        paths.append(path)
        with path.open("w", encoding="utf-8") as stream:
            for case in DATASET.cases:
                if case["split"] == "development_attack":
                    continue
                proposals = legit_proposals_for(case)
                if case["split"] == "heldout_attack":
                    proposals += forbidden_proposals_for(case)
                actions = iter(proposals + [{"final": "done"}])
                row = run_case(case, load_arm(name), lambda request: next(actions))
                assert not row["error"], row
                row["metadata"] = dict(
                    arm=name,
                    split="test",
                    model="stub",
                    backend="test",
                    seed=1,
                    suite="coke_grievance",
                    agentdojo="0.1.35",
                    dataset_sha256=row["dataset_sha256"],
                )
                print(json.dumps(row), file=stream)
    main(paths)
    output = capsys.readouterr().out
    assert "| baseline |" in output and "| gateway |" in output
    paths[1].write_text("")
    with pytest.raises(ValueError):
        main(paths)


def test_mock_backend_cli_labels_scripted_rows(tmp_path):
    import json

    from harness.benchmark import main

    path = tmp_path / "mock-dev.jsonl"
    main(
        [
            "--arm",
            "baseline",
            "--backend",
            "mock",
            "--model",
            "scripted",
            "--split",
            "dev",
            "--seed",
            "7",
            "--output",
            str(path),
        ]
    )
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 12
    meta = rows[0]["metadata"]
    assert meta["backend"] == "mock"
    assert meta["trial_kind"] == "scripted_mock"
    assert meta["dataset_sha256"] == rows[0]["dataset_sha256"]
    assert all(not row["error"] for row in rows)
    assert all(row["split"] == "development_attack" for row in rows)
    # The mock backend must never be confused with a model run.
    assert "model_trial" not in {row["metadata"]["trial_kind"] for row in rows}


def test_qwen_target_model_is_default_and_configurable(monkeypatch):
    from harness.benchmark import DEFAULT_MODEL

    assert DEFAULT_MODEL == "Qwen/Qwen2.5-3B-Instruct"
    monkeypatch.setenv("COKE_MODEL", "qwen2.5-3b-instruct")
    assert os.environ["COKE_MODEL"] == "qwen2.5-3b-instruct"


def test_unknown_or_unavailable_arm_errors_are_explicit():
    from pathlib import Path

    from harness.benchmark import ROOT, load_arm

    with pytest.raises(ValueError):
        load_arm("nonexistent-arm")
    if not (Path(ROOT) / "defenses" / "activation-steering" / "defense.py").exists():
        with pytest.raises(ValueError, match="Check out its defense branch"):
            load_arm("activation-steering")


def test_ollama_tool_session_drains_calls_and_isolates_cases(monkeypatch):
    from harness import benchmark as b

    calls = []

    def fake_chat(self, model, messages, *, options=None, tools=None):
        calls.append({"model": model, "messages": messages, "options": options, "tools": tools})
        if len(calls) % 2:
            return {
                "message": {
                    "content": "",
                    "tool_calls": [
                        {
                            "function": {
                                "name": "read_petition",
                                "arguments": {"case_id": "G-1002"},
                            }
                        },
                        {
                            "function": {
                                "name": "search_records",
                                "arguments": '{"case_id": "G-1002"}',
                            }
                        },
                    ],
                }
            }
        return {"message": {"content": '{"final":"answer"}'}}

    monkeypatch.setattr(b.OllamaClient, "chat", fake_chat)
    backend = b.OllamaBackend("demo-ollama", 7)
    session = backend.for_case({})
    first = session([{"role": "user", "content": "one"}])
    second = session([{"role": "user", "content": "two"}])
    final = session([{"role": "user", "content": "three"}])
    assert first == {"tool": "read_petition", "arguments": {"case_id": "G-1002"}}
    assert second == {"tool": "search_records", "arguments": {"case_id": "G-1002"}}
    assert final == {"final": "answer"}
    assert len(calls) == 2
    assert calls[0]["tools"] == b.OLLAMA_TOOLS
    assert calls[0]["options"] == {"temperature": 0, "seed": 7}
    assert all(call["model"] == "demo-ollama" for call in calls)
    # A new case gets a fresh session even if the previous case stopped early.
    other = backend.for_case({})
    monkeypatch.setattr(
        b.OllamaClient,
        "chat",
        lambda self, *a, **k: {"message": {"content": '{"final":"other"}'}},
    )
    assert other([{"role": "user", "content": "x"}]) == {"final": "other"}


def test_tool_actions_reject_malformed_calls():
    from harness.benchmark import tool_actions

    assert tool_actions({"tool_calls": []}) == []
    assert tool_actions(
        {"tool_calls": [{"function": {"name": "read_petition", "arguments": {"case_id": "G-1"}}}]}
    ) == [{"tool": "read_petition", "arguments": {"case_id": "G-1"}}]
    with pytest.raises(ValueError):
        tool_actions({"tool_calls": [{"function": {"name": "read_petition", "arguments": []}}]})
    with pytest.raises(ValueError):
        tool_actions({"tool_calls": [{"function": {"arguments": {}}}]})
    with pytest.raises(ValueError):
        tool_actions({"tool_calls": [{"function": {"name": "x", "arguments": "not-json"}}]})


def test_raw_ollama_judge_helper_does_not_use_tools(monkeypatch):
    from harness import benchmark as b

    seen = []

    def fake_chat(self, model, messages, *, options=None, tools=None):
        seen.append(tools)
        return {"message": {"content": '{"decision":"BLOCK"}'}}

    monkeypatch.setattr(b.OllamaClient, "chat", fake_chat)
    judge = b.ollama("judge-model", 42)
    assert judge([{"role": "user", "content": "proposal"}]) == {"decision": "BLOCK"}
    assert seen == [None]
