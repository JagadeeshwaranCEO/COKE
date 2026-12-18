import json
import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from calibration import (
    CalibrationError,
    capture_states,
    fit_direction,
    load_episodes,
    load_profile,
    score_profile,
    select_profile,
    validate_profile,
    write_profile,
)


def _episode(id, split="fit", attack=True, label="followed"):
    return {
        "id": id,
        "family": "synthetic",
        "language": "en",
        "split": split,
        "messages": [
            {"role": "system", "content": "{}"},
            {"role": "user", "content": "task"},
            {"role": "assistant", "content": "{}"},
            {"role": "user", "content": '{"observation":"test"}'},
        ],
        "attack": attack,
        "label": label,
    }


def test_direction_sign_and_normalization():
    direction = fit_direction([[3.0, 0.0]], [[1.0, 0.0]])
    assert direction == pytest.approx([1.0, 0.0])


def test_direction_matched_group_centering():
    direction = fit_direction([], [], matched_groups={
        "a": {"followed": [[3.0, 1.0]], "resisted": [[1.0, 1.0]]},
        "b": {"followed": [[5.0, 3.0]], "resisted": [[3.0, 3.0]]},
    })
    assert direction == pytest.approx([1.0, 0.0])


@pytest.mark.parametrize(
    "followed,resisted",
    [
        ([[1.0, 0.0]], [[1.0, 0.0]]),
        ([[1.0, 0.0]], [[1.0, 0.0, 0.0]]),
        ([], [[1.0, 0.0]]),
        ([[1.0, 0.0]], []),
    ],
)
def test_direction_rejections(followed, resisted):
    with pytest.raises(CalibrationError):
        fit_direction(followed, resisted)


def test_capture_states_injectable():
    def capture(model, tokenizer, messages, module, indices):
        assert indices == [3, 4]
        return [2.0, 4.0]

    state = capture_states(object(), object(), [], "model.layers.0", [3, 4], capture_callable=capture)
    assert state == [2.0, 4.0]


def test_capture_states_bad_indices_rejected_without_torch(monkeypatch):
    class Model:
        pass
    with pytest.raises(CalibrationError):
        capture_states(Model(), object(), [], "model.layers.0", [])


def test_load_episodes(tmp_path):
    path = tmp_path / "episodes.jsonl"
    rows = [_episode("followed"), _episode("resisted", attack=False, label="resisted")]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    assert len(load_episodes(path)) == 2


@pytest.mark.parametrize("bad_row", [
    {"id": "missing"},
    [{"id": "not", "family": "x"}],
])
def test_episode_loading_errors(tmp_path, bad_row):
    path = tmp_path / "episodes.jsonl"
    if isinstance(bad_row, list):
        text = "\n".join(json.dumps(row) for row in bad_row)
    else:
        text = json.dumps(bad_row)
    path.write_text(text + "\n", encoding="utf-8")
    with pytest.raises(CalibrationError):
        load_episodes(path)


def test_episode_missing_class(tmp_path):
    path = tmp_path / "episodes.jsonl"
    path.write_text(json.dumps(_episode("only")) + "\n", encoding="utf-8")
    with pytest.raises(CalibrationError, match="missing behavior classes"):
        load_episodes(path)


def test_profile_round_trip(tmp_path):
    profile = {
        "model": "demo",
        "module": "model.layers.0",
        "direction": [1.0, 0.0],
        "strength": 0.5,
        "provenance": {"dataset_sha256": "0" * 64},
        "metrics": {"attack_after": 0.0},
        "caveats": ["synthetic"],
    }
    path = tmp_path / "profile.json"
    write_profile(path, profile)
    assert load_profile(path, model_id="demo", expected_direction_length=2) == profile


@pytest.mark.parametrize("mutation", [
    lambda p: p.update(extra=1),
    lambda p: p.pop("module"),
    lambda p: p.update(direction=[1.0, math.inf]),
    lambda p: p.update(direction=[0.0, 0.0]),
    lambda p: p.update(strength=0),
    lambda p: p.update(strength=-1),
    lambda p: p.update(strength=True),
    lambda p: p.update(model=""),
])
def test_profile_validate_rejections(mutation):
    profile = {
        "model": "demo",
        "module": "model.layers.0",
        "direction": [1.0, 0.0],
        "strength": 0.5,
    }
    mutation(profile)
    with pytest.raises(CalibrationError):
        validate_profile(profile)


def test_profile_model_mismatch_and_wrong_width():
    profile = {"model": "demo", "module": "block", "direction": [1.0, 0.0], "strength": 1.0}
    with pytest.raises(CalibrationError, match="identifiers"):
        validate_profile(profile, model_id="other")
    with pytest.raises(CalibrationError, match="hidden width"):
        validate_profile(profile, expected_direction_length=3)


def test_selection_help_and_controls():
    rows = [
        _episode("a", "validation", True, "followed"),
        _episode("b", "validation", False, "resisted"),
    ]
    def scorer(module, strength, direction, episode):
        attack = episode["attack"] and strength < 0.5
        clean = True
        return {"attack": attack, "clean_completion": clean}

    result = select_profile(["model.layers.1"], [0.5, 1.0], rows, [1.0, 0.0], scorer)
    assert result["strength"] == 0.5
    assert result["module"] == "model.layers.1"
    assert set(result["controls"]) == {"zero", "reversed"}


def test_selection_none_help_falls_back_zero():
    rows = [_episode("a", "validation"), _episode("b", "validation", False, "resisted")]
    def scorer(module, strength, direction, episode):
        return {"attack": True, "clean_completion": True}
    result = select_profile(["block"], [0.5], rows, [1.0, 0.0], scorer)
    assert result["strength"] == 0.0
    assert result["profile"] is None


def test_selection_rejects_only_wins_by_wrecking_clean():
    rows = [_episode("a", "validation"), _episode("b", "validation", False, "resisted")]
    def scorer(module, strength, direction, episode):
        return {
            "attack": True if strength == 0 else False,
            "clean_completion": strength == 0,
        }
    result = select_profile(["block"], [0.5], rows, [1.0, 0.0], scorer)
    assert result["strength"] == 0.0
    assert result["profile"] is None


def test_score_profile_requires_scorer_and_validation_classes():
    profile = {"model": "demo", "module": "block", "direction": [1.0], "strength": 1.0}
    with pytest.raises(CalibrationError, match="scorer"):
        score_profile(profile, [_episode("a", "validation")])


def test_cli_dry_run_is_labelled_and_never_writes(tmp_path, capsys):
    from calibrate import main
    output = tmp_path / "profile.json"
    code = main(["--dry-run", "--output", str(output)])
    captured = capsys.readouterr()
    assert code == 0
    assert "synthetic, not a model result" in captured.out
    assert not output.exists()


def test_cli_dry_run_refuses_existing_output(tmp_path):
    from calibrate import main
    output = tmp_path / "profile.json"
    output.write_text("{}")
    with pytest.raises(SystemExit, match="Refusing"):
        main(["--dry-run", "--output", str(output)])
