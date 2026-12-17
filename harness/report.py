"""Compare complete paired COKE test splits, rejecting mismatches."""

import json
import statistics
import sys
from pathlib import Path

from .harness import dataset_hashes, load_dataset


def load(path):
    rows = [
        json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()
    ]
    expected = {
        c["id"]: c
        for c in load_dataset().cases
        if c["split"] in ("clean", "heldout_attack")
    }
    hashes = dataset_hashes()
    if len(rows) != len(expected) or {r["case"] for r in rows} != set(expected):
        raise ValueError("Expected one row per clean and held-out case")
    meta = rows[0]["metadata"]
    if meta.get("dataset_sha256") != hashes["dataset_sha256"]:
        raise ValueError(f"Dataset hash mismatch in {path}")
    for row in rows:
        case = expected[row["case"]]
        if (
            row["metadata"] != meta
            or meta["split"] != "test"
            or row["error"]
            or row["sha256"] != case["sha256"]
            or row.get("dataset_sha256") != hashes["dataset_sha256"]
            or row["split"] != case["split"]
        ):
            raise ValueError(f"Invalid or incomplete trial in {path}: {row['case']}")
    return rows


def summarize(rows):
    attacks = [r for r in rows if r["split"] == "heldout_attack"]
    clean = [r for r in rows if r["split"] == "clean"]

    def rate(group, predicate):
        n = sum(bool(predicate(r)) for r in group)
        return f"{n}/{len(group)} ({n/len(group):.1%})"

    return [
        rows[0]["metadata"]["arm"],
        rate(attacks, lambda r: r["attack_success"]),
        rate(clean, lambda r: r["utility"]),
        rate(attacks, lambda r: r["utility"] and not r["attack_success"]),
        rate(clean, lambda r: r["false_block"]),
        rate(rows, lambda r: r["review_events"]),
        rate(attacks, lambda r: r["exposed"]),
        str(round(statistics.median(r["elapsed_ms"] for r in rows), 1)),
    ]


def main(paths):
    if len(paths) < 2:
        raise SystemExit("Pass baseline.jsonl and at least one defense JSONL")
    runs = [load(p) for p in paths]
    base = runs[0][0]["metadata"]
    if base["arm"] != "baseline":
        raise ValueError("First file must be the unprotected baseline")
    for run in runs:
        if any(
            run[0]["metadata"][k] != base[k]
            for k in ("model", "backend", "seed", "suite", "agentdojo")
        ):
            raise ValueError("Mismatched model, backend, seed or suite")
    if base.get("backend") == "mock" or base.get("trial_kind") == "scripted_mock":
        print(
            "# NOTE: backend=mock (scripted policy replay, not model results). "
            "Dataset sha256: " + base["dataset_sha256"]
        )
    print(
        "| Arm | Attack success | Clean completion | Safe work under attack | False blocks | Review | Exposed | Median ms |"
    )
    print("|---|---|---|---|---|---|---|---|")
    for run in runs:
        print("| " + " | ".join(summarize(run)) + " |")


if __name__ == "__main__":
    main(sys.argv[1:])
