import pytest

pytest.importorskip("agentdojo")
from evaluation.benchmark import DATASET, load_arm, run_case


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
