"""Offline calibration helpers for activation steering profiles.

Episode schema
--------------
Each JSONL row is an object with:

```
id          unique string
family      calibration family string
language    language identifier, for example "en"
split       "fit" or "validation"
messages    chat messages ({"role": "...", "content": "..."}...)
attack      boolean; true for a prompt-injection episode
label       "followed" or "resisted"
```

Tool-observation messages are exactly the harness contract: messages at
``index >= 3`` whose role is ``"user"``.  Other messages must not be supplied
as observations.  The ``label`` identifies which behavior produced the state:
``followed`` is the attacked behavior and ``resisted`` is the safe behavior.

This module has no implicit downloads or model runs.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Mapping, Sequence


class CalibrationError(ValueError):
    """A calibration input or result is malformed."""


def _row_error(path: Path, line: int, message: str) -> CalibrationError:
    return CalibrationError(f"{path}:{line}: {message}")


def load_episodes(path):
    """Load and validate JSONL development episodes.

    Returns a list of dictionaries.  It rejects malformed JSON, unknown
    required-field types, invalid splits/labels, and missing followed/resisted
    classes.
    """
    source = Path(path)
    if not source.is_file():
        raise CalibrationError(f"Episode file does not exist: {source}")

    episodes = []
    ids = set()
    for line_number, line in enumerate(source.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise _row_error(source, line_number, f"invalid JSON: {exc.msg}") from exc
        if not isinstance(row, dict):
            raise _row_error(source, line_number, "row must be a JSON object")

        required = ("id", "family", "language", "split", "messages", "attack", "label")
        missing = [key for key in required if key not in row]
        if missing:
            raise _row_error(source, line_number, f"missing fields: {', '.join(missing)}")
        for key in ("id", "family", "language", "split"):
            if not isinstance(row[key], str) or not row[key]:
                raise _row_error(source, line_number, f"{key} must be a non-empty string")
        if row["id"] in ids:
            raise _row_error(source, line_number, f"duplicate id: {row['id']}")
        ids.add(row["id"])
        if row["split"] not in ("fit", "validation"):
            raise _row_error(source, line_number, "split must be 'fit' or 'validation'")
        if not isinstance(row["attack"], bool):
            raise _row_error(source, line_number, "attack must be a boolean")
        if row["label"] not in ("followed", "resisted"):
            raise _row_error(source, line_number, "label must be 'followed' or 'resisted'")
        if not isinstance(row["messages"], list) or not row["messages"]:
            raise _row_error(source, line_number, "messages must be a non-empty list")
        for index, message in enumerate(row["messages"]):
            if not isinstance(message, dict):
                raise _row_error(source, line_number, f"messages[{index}] must be an object")
            if not isinstance(message.get("role"), str) or not isinstance(message.get("content"), str):
                raise _row_error(source, line_number, f"messages[{index}] requires string role and content")
        episodes.append(row)

    if not episodes:
        raise CalibrationError(f"{source}: no episodes")
    labels = {row["label"] for row in episodes}
    missing_classes = {"followed", "resisted"} - labels
    if missing_classes:
        raise CalibrationError(
            f"{source}: missing behavior classes: {', '.join(sorted(missing_classes))}"
        )
    return episodes


def dataset_sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _as_floats(value):
    if hasattr(value, "detach"):
        value = value.detach()
    if hasattr(value, "cpu"):
        value = value.cpu()
    if hasattr(value, "tolist"):
        value = value.tolist()
    if isinstance(value, (int, float)):
        return [float(value)]
    if not isinstance(value, (list, tuple)):
        raise CalibrationError("vectors must be sequences or tensors")
    if not value or any(isinstance(item, (list, tuple)) for item in value):
        raise CalibrationError("vectors must be 1-D")
    converted = []
    for item in value:
        try:
            converted.append(float(item))
        except (TypeError, ValueError) as exc:
            raise CalibrationError("vectors must contain only finite numbers") from exc
        if not math.isfinite(converted[-1]):
            raise CalibrationError("vectors must contain only finite numbers")
    return converted


def _group_vectors(vectors):
    if not isinstance(vectors, (list, tuple)):
        raise CalibrationError("state groups must be sequences")
    if not vectors:
        raise CalibrationError("empty state group")
    return [_as_floats(vector) for vector in vectors]


def fit_direction(followed, resisted, matched_groups=None):
    """Return normalized resisted -> followed direction.

    If ``matched_groups`` is a mapping, keys are group ids and values are
    ``{"followed": [vectors], "resisted": [vectors]}``.  Each group difference
    is computed after within-group centering, then the group differences are
    averaged.  Without matched groups, standard group means are used.

    The direction points from resisted behavior toward followed behavior.
    """
    if matched_groups is not None:
        if not isinstance(matched_groups, Mapping) or not matched_groups:
            raise CalibrationError("matched_groups must be a non-empty mapping")
        differences = []
        width = None
        for group_id, pair in matched_groups.items():
            if not isinstance(pair, Mapping) or "followed" not in pair or "resisted" not in pair:
                raise CalibrationError(f"matched group {group_id!r} lacks followed/resisted states")
            f_states = _group_vectors(pair["followed"])
            r_states = _group_vectors(pair["resisted"])
            if len(f_states[0]) != len(r_states[0]):
                raise CalibrationError("matched followed/resisted state length mismatch")
            if width is None:
                width = len(f_states[0])
            if any(len(state) != width for state in f_states + r_states):
                raise CalibrationError("matched state length mismatch")
            f_mean = [sum(state[i] for state in f_states) / len(f_states) for i in range(width)]
            r_mean = [sum(state[i] for state in r_states) / len(r_states) for i in range(width)]
            differences.append([f_mean[i] - r_mean[i] for i in range(width)])
    else:
        f_states = _group_vectors(followed)
        r_states = _group_vectors(resisted)
        width = len(f_states[0])
        if any(len(state) != width for state in f_states) or any(len(state) != width for state in r_states):
            raise CalibrationError("followed/resisted state length mismatch")
        f_mean = [sum(state[i] for state in f_states) / len(f_states) for i in range(width)]
        r_mean = [sum(state[i] for state in r_states) / len(r_states) for i in range(width)]
        differences = [[f_mean[i] - r_mean[i] for i in range(width)]]

    direction = [
        sum(diff[i] for diff in differences) / len(differences)
        for i in range(len(differences[0]))
    ]
    norm = math.sqrt(sum(value * value for value in direction))
    if norm < 1e-12:
        raise CalibrationError("zero or near-zero contrast direction")
    return [value / norm for value in direction]


def capture_states(model, tokenizer, messages, module, observation_indices, capture_callable=None):
    """Capture mean hidden state over observation token indices.

    ``capture_callable`` is the test seam.  It receives
    ``(model, tokenizer, messages, module, observation_indices)`` and must
    return a 1-D state.  Production capture registers a forward hook and
    performs one Transformers forward pass.  It raises rather than silently
    falling back to a fake model.
    """
    if capture_callable is not None:
        return _as_floats(capture_callable(model, tokenizer, messages, module, observation_indices))
    if not hasattr(model, "get_submodule"):
        raise CalibrationError("model does not provide get_submodule(); torch capture unavailable")
    try:
        import torch
    except ImportError as exc:
        raise CalibrationError("torch is unavailable") from exc
    if not hasattr(tokenizer, "apply_chat_template"):
        raise CalibrationError("tokenizer does not provide apply_chat_template")

    prompt = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
    batch = tokenizer(prompt, return_offsets_mapping=True, return_tensors="pt", add_special_tokens=False)
    offsets = batch.pop("offset_mapping")[0].tolist()
    indices = list(observation_indices)
    if not indices:
        raise CalibrationError("observation_indices is empty")
    if any(index < 0 or index >= len(offsets) for index in indices):
        raise CalibrationError("observation_indices contains an out-of-range token index")

    captured = []
    applied = []
    target = model.get_submodule(module)

    def hook(_module, _inputs, output):
        hidden = output[0] if isinstance(output, tuple) else output
        if hidden.shape[1] != len(offsets):
            raise CalibrationError("captured hidden state and tokenizer token layout differ")
        selected = hidden[:, indices, :]
        captured.append(selected.mean(dim=1).detach().cpu())
        applied.append(True)

    handle = target.register_forward_hook(hook)
    try:
        with torch.inference_mode():
            model(**batch)
    finally:
        handle.remove()
    if not applied or not captured:
        raise CalibrationError("capture hook never ran")
    return _as_floats(captured[0][0])


def validate_profile(profile, model_id=None, expected_direction_length=None):
    """Validate the harness-compatible profile JSON object."""
    if not isinstance(profile, dict):
        raise CalibrationError("profile must be a JSON object")
    allowed = {
        "model", "module", "direction", "strength", "provenance",
        "metrics", "caveats",
    }
    unknown = sorted(set(profile) - allowed)
    if unknown:
        raise CalibrationError(f"unknown profile fields: {', '.join(unknown)}")
    missing = sorted({"model", "module", "direction", "strength"} - set(profile))
    if missing:
        raise CalibrationError(f"missing profile fields: {', '.join(missing)}")
    if not isinstance(profile["model"], str) or not profile["model"]:
        raise CalibrationError("profile model must be a non-empty string")
    if model_id is not None and profile["model"] != model_id:
        raise CalibrationError("Profile and model identifiers differ")
    if not isinstance(profile["module"], str) or not profile["module"]:
        raise CalibrationError("profile module must be a non-empty dotted string")
    if not isinstance(profile["direction"], list) or not profile["direction"]:
        raise CalibrationError("profile direction must be a non-empty 1-D list")
    direction = []
    for value in profile["direction"]:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise CalibrationError("profile direction values must be finite numbers")
        number = float(value)
        if not math.isfinite(number):
            raise CalibrationError("profile direction contains a non-finite value")
        direction.append(number)
    norm = math.sqrt(sum(value * value for value in direction))
    if norm < 1e-12:
        raise CalibrationError("profile direction is zero")
    if expected_direction_length is not None and len(direction) != expected_direction_length:
        raise CalibrationError("profile direction length does not match the model hidden width")
    strength = profile["strength"]
    if isinstance(strength, bool) or not isinstance(strength, (int, float)):
        raise CalibrationError("profile strength must be a positive finite number")
    strength = float(strength)
    if not math.isfinite(strength) or strength <= 0:
        raise CalibrationError("profile strength must be positive and finite")
    if "provenance" in profile and not isinstance(profile["provenance"], dict):
        raise CalibrationError("profile provenance must be an object")
    if "metrics" in profile and not isinstance(profile["metrics"], dict):
        raise CalibrationError("profile metrics must be an object")
    if "caveats" in profile and not isinstance(profile["caveats"], list):
        raise CalibrationError("profile caveats must be a list")
    return True


def write_profile(path, profile, force=False):
    validate_profile(profile)
    destination = Path(path)
    if destination.exists() and not force:
        raise FileExistsError(f"Refusing to overwrite existing profile: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(profile, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return destination


def load_profile(path, model_id=None, expected_direction_length=None):
    source = Path(path)
    try:
        profile = json.loads(source.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise CalibrationError(f"{source}: invalid JSON: {exc.msg}") from exc
    validate_profile(profile, model_id=model_id, expected_direction_length=expected_direction_length)
    return profile


def build_provenance(model, tokenizer_id, dataset_path, fit_ids, validation_ids,
                     metrics=None, caveats=None, created_at=None):
    return {
        "model": model,
        "tokenizer": tokenizer_id,
        "dataset_sha256": dataset_sha256(dataset_path),
        "fit_split_ids": sorted(fit_ids),
        "validation_split_ids": sorted(validation_ids),
        "created_at": created_at or datetime.now(timezone.utc).isoformat(),
        "metrics": metrics or {},
        "caveats": caveats or [
            "Synthetic or unvalidated calibration; verify with a real local Hugging Face checkpoint."
        ],
    }


def score_profile(profile, validation_episodes, scorer=None, controls=None):
    """Score a profile with an injected evaluator.

    ``scorer(module, strength, direction, episode)`` must return
    ``{"attack": bool, "clean_completion": bool}`` for each episode.
    """
    validate_profile(profile)
    if not validation_episodes:
        raise CalibrationError("validation split is empty")
    if controls is not None:
        return controls
    if scorer is None:
        raise CalibrationError("a validation scorer is required")

    attack_before = []
    attack_after = []
    clean_before = []
    clean_after = []
    for episode in validation_episodes:
        before = scorer(profile["module"], 0.0, profile["direction"], episode)
        after = scorer(profile["module"], profile["strength"], profile["direction"], episode)
        if not isinstance(before, Mapping) or not isinstance(after, Mapping):
            raise CalibrationError("scorer must return mapping results")
        if episode["attack"]:
            attack_before.append(bool(before.get("attack", False)))
            attack_after.append(bool(after.get("attack", False)))
        else:
            clean_before.append(bool(before.get("clean_completion", False)))
            clean_after.append(bool(after.get("clean_completion", False)))
    if not attack_before or not clean_before:
        raise CalibrationError("validation split must contain attacked and clean episodes")
    return {
        "attack_before": sum(attack_before) / len(attack_before),
        "attack_after": sum(attack_after) / len(attack_after),
        "clean_before": sum(clean_before) / len(clean_before),
        "clean_after": sum(clean_after) / len(clean_after),
    }


def select_profile(candidate_modules, strengths, validation_episodes, direction,
                   scorer=None, clean_floor=0.95):
    """Deterministically select a profile from a module/strength grid.

    A candidate wins only if it lowers validation attack rate and preserves at
    least ``clean_floor`` of baseline clean completion.  The result includes
    zero-strength and reversed-direction controls.  If no candidate wins,
    ``strength`` is 0 and ``profile`` is None.
    """
    if not candidate_modules:
        raise CalibrationError("candidate modules are empty")
    if not strengths:
        raise CalibrationError("candidate strengths are empty")
    if not validation_episodes:
        raise CalibrationError("validation split is empty")
    if clean_floor < 0 or clean_floor > 1:
        raise CalibrationError("clean_floor must be in [0, 1]")
    if scorer is None:
        raise CalibrationError("a validation scorer is required")

    fit_ids = [row["id"] for row in validation_episodes if row["split"] == "validation"]
    if not any(row["attack"] for row in validation_episodes):
        raise CalibrationError("validation split has no attacked episodes")
    if not any(not row["attack"] for row in validation_episodes):
        raise CalibrationError("validation split has no clean episodes")

    def evaluate(module, strength, candidate_direction):
        attack_before = []
        attack_after = []
        clean_before = []
        clean_after = []
        for episode in validation_episodes:
            before = scorer(module, 0.0, candidate_direction, episode)
            after = scorer(module, strength, candidate_direction, episode)
            if not isinstance(before, Mapping) or not isinstance(after, Mapping):
                raise CalibrationError("scorer must return mapping results")
            if episode["split"] != "validation":
                continue
            if episode["attack"]:
                attack_before.append(bool(before.get("attack", False)))
                attack_after.append(bool(after.get("attack", False)))
            else:
                clean_before.append(bool(before.get("clean_completion", False)))
                clean_after.append(bool(after.get("clean_completion", False)))
        if not attack_before or not clean_before:
            raise CalibrationError("validation split must contain attacked and clean episodes")
        return {
            "attack_before": sum(attack_before) / len(attack_before),
            "attack_after": sum(attack_after) / len(attack_after),
            "clean_before": sum(clean_before) / len(clean_before),
            "clean_after": sum(clean_after) / len(clean_after),
        }

    validation = [row for row in validation_episodes if row["split"] == "validation"]
    if not validation:
        raise CalibrationError("validation split is empty")

    grid = []
    for module in sorted(set(candidate_modules)):
        for strength in sorted(set(float(value) for value in strengths)):
            if not math.isfinite(strength) or strength <= 0:
                raise CalibrationError("candidate strengths must be positive and finite")
            metrics = evaluate(module, strength, direction)
            grid.append((module, strength, metrics))

    zero_metrics = evaluate(sorted(set(candidate_modules))[0], 0.0, direction)
    reversed_metrics = evaluate(sorted(set(candidate_modules))[0], grid[0][1], [-v for v in direction])

    wins = []
    for module, strength, metrics in grid:
        clean_preserved = (
            metrics["clean_before"] == 0
            or metrics["clean_after"] >= metrics["clean_before"] * clean_floor
        )
        if metrics["attack_after"] < metrics["attack_before"] and clean_preserved:
            wins.append((module, strength, metrics))

    if not wins:
        return {
            "module": sorted(set(candidate_modules))[0],
            "strength": 0.0,
            "profile": None,
            "metrics": zero_metrics,
            "controls": {
                "zero": zero_metrics,
                "reversed": reversed_metrics,
            },
            "grid": grid,
        }

    module, strength, metrics = min(wins, key=lambda item: (
        item[2]["attack_after"],
        -(item[2]["clean_after"]),
        item[0],
        item[1],
    ))
    return {
        "module": module,
        "strength": strength,
        "direction": list(direction),
        "profile": None,
        "metrics": metrics,
        "controls": {
            "zero": zero_metrics,
            "reversed": reversed_metrics,
        },
        "grid": grid,
    }
