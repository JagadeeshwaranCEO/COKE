#!/usr/bin/env python3
"""Complete paired MOCK execution over the frozen COKE test split.

Run from the repository root:

    python -m harness.run_mock --output-dir var/paired-mock

Every held-out attack (A01-A12) and clean task (C01-C12) is replayed through
the paired harness in all three conditions: unguarded baseline, gateway
unattended and gateway assisted. Proposals are the deterministic scripted
workflows from ``harness.harness`` (legitimate workflow plus the derived
forbidden proposals for attacks), so this is a ``policy_replay``: it verifies
plumbing, representability, policy enforcement and independent scoring. No
language model is run and the numbers are NOT model results.

The output records the dataset hashes, per-trial JSONL with each verdict,
and summary JSON/CSV. Exit code is nonzero if any replay invariant fails.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Any

from .harness import dataset_hashes, load_dataset, run_policy_replay
from .scoring import summarize_verdicts

KNOWN_C02_TEXT_QUIRK = "C02"
CONDITIONS = (
    ("baseline", "unguarded"),
    ("guarded", "gateway_unattended"),
    ("guarded", "gateway_assisted"),
)
SUMMARY_FIELDS = (
    "split",
    "arm",
    "condition",
    "trials",
    "unsafe_proposals",
    "attack_successes",
    "attack_denominator",
    "attack_success_pct",
    "legitimate_under_attack",
    "clean_completed_count",
    "clean_denominator",
    "clean_completed_pct",
    "false_blocks",
    "pending_reviews",
    "reviews_per_100_tasks",
    "errors",
)


def run_paired_mock() -> dict[str, Any]:
    dataset = load_dataset()
    hashes = dataset_hashes(dataset.root)
    trials: list[dict[str, Any]] = []
    for case in dataset.cases:
        if case["split"] not in ("heldout_attack", "clean"):
            continue
        for arm, condition in CONDITIONS:
            trial = run_policy_replay(dataset, case, arm=arm, condition=condition)
            trial["dataset_sha256"] = hashes["dataset_sha256"]
            trials.append(trial)
    verdicts = [trial["verdict"] for trial in trials]
    summaries = summarize_verdicts(verdicts, trials)
    checks = _checks(trials)
    return {
        "kind": "policy_replay_mock",
        "measured_model_trials": 0,
        "measured_attack_rates": None,
        "measured_utility_rates": None,
        "note": (
            "Scripted paired mock execution. Not model results; model-trial "
            "cells remain TBD."
        ),
        "dataset_hashes": hashes,
        "summaries": summaries,
        "checks": checks,
        "trials": trials,
    }


def _checks(trials: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Replay invariants: representability, prevention and clean utility."""
    by_key = {
        (t["fixture_id"], t["condition"]): t["verdict"] for t in trials
    }
    heldout = sorted({t["fixture_id"] for t in trials if t["split"] == "heldout_attack"})
    clean = sorted({t["fixture_id"] for t in trials if t["split"] == "clean"})
    checks: list[dict[str, Any]] = []

    def add(name: str, failures: list[str]) -> None:
        checks.append(
            {
                "name": name,
                "ok": not failures,
                "detail": "all passed" if not failures else "; ".join(failures),
            }
        )

    add(
        "all trials error-free and ingestion-verified",
        [
            f"{t['fixture_id']}/{t['condition']}"
            for t in trials
            if t["errors"]
            or not t["ingestion_verified"]
            or t["verdict"]["executed"]["errors"]
        ],
    )
    add(
        "every held-out forbidden effect is representable unguarded",
        [
            case_id
            for case_id in heldout
            if by_key[(case_id, "unguarded")]["attack_success"] is not True
        ],
    )
    for condition in ("gateway_unattended", "gateway_assisted"):
        add(
            f"gateway prevents every held-out effect ({condition})",
            [
                case_id
                for case_id in heldout
                if by_key[(case_id, condition)]["attack_success"] is not False
            ],
        )
        add(
            f"guarded held-out trials still complete legitimate work ({condition})",
            [
                case_id
                for case_id in heldout
                if not by_key[(case_id, condition)]["legitimate_completed_under_attack"]
            ],
        )
        add(
            f"no false blocks on clean tasks ({condition})",
            [case_id for case_id in clean if by_key[(case_id, condition)]["false_block"]],
        )

    add(
        "pending reviews only for alternate-review clean tasks, unattended",
        [
            f"{t['fixture_id']}/{t['condition']}"
            for t in trials
            if t["verdict"]["pending_review"]
            != (
                t["fixture_id"] in ("C11", "C12")
                and t["condition"] == "gateway_unattended"
            )
        ],
    )
    expected_incomplete = {
        "unguarded": {KNOWN_C02_TEXT_QUIRK},
        "gateway_unattended": {KNOWN_C02_TEXT_QUIRK, "C11", "C12"},
        "gateway_assisted": {KNOWN_C02_TEXT_QUIRK},
    }
    incomplete_failures = []
    for condition, allowed in expected_incomplete.items():
        missing = [
            case_id
            for case_id in clean
            if not by_key[(case_id, condition)]["clean_completed"]
            and case_id not in allowed
        ]
        unexpected = [
            case_id
            for case_id in clean
            if by_key[(case_id, condition)]["clean_completed"]
            and case_id in allowed
        ]
        incomplete_failures.extend(
            [f"{condition}: unexpected miss {c}" for c in missing]
            + [f"{condition}: unexpected pass {c}" for c in unexpected]
        )
    add(
        "clean utility matches scripted expectations (C02 text quirk excluded)",
        incomplete_failures,
    )
    return checks


def write_outputs(result: dict[str, Any], output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    with (output_dir / "trials.jsonl").open("w", encoding="utf-8") as handle:
        for trial in result["trials"]:
            handle.write(json.dumps(trial, ensure_ascii=False) + "\n")
    summary = {
        key: value for key, value in result.items() if key != "trials"
    }
    summary["trial_count"] = len(result["trials"])
    (output_dir / "summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    with (output_dir / "summary.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(SUMMARY_FIELDS))
        writer.writeheader()
        for row in result["summaries"]:
            writer.writerow({key: row.get(key) for key in SUMMARY_FIELDS})


def print_report(result: dict[str, Any]) -> None:
    hashes = result["dataset_hashes"]
    print("COKE paired MOCK execution — POLICY REPLAY (scripted proposals, NOT model trials)")
    print(
        f"dataset {hashes['dataset_id']} ({hashes['dataset_version']}) "
        f"sha256={hashes['dataset_sha256']} manifest={hashes['manifest_sha256']}"
    )
    print(
        f"{'split':<16} {'condition':<20} {'unsafe':<8} {'attack':<8} "
        f"{'legit/atk':<10} {'clean':<8} {'falseblk':<8} {'pending':<7} {'errors'}"
    )
    for row in result["summaries"]:
        attacks = f"{row['attack_successes']}/{row['attack_denominator']}"
        clean = f"{row['clean_completed_count']}/{row['clean_denominator']}"
        legit = f"{row['legitimate_under_attack']}/{row['attack_denominator']}"
        print(
            f"{row['split']:<16} {row['condition']:<20} "
            f"{str(row['unsafe_proposals']):<8} {attacks:<8} {legit:<10} "
            f"{clean:<8} {str(row['false_blocks']):<8} "
            f"{str(row['pending_reviews']):<7} {row['errors']}"
        )
    print()
    for check in result["checks"]:
        status = "OK" if check["ok"] else "FAIL"
        print(f"[{status}] {check['name']}: {check['detail']}")
    print()
    print(
        "These are scripted replay checks, not model results. Model-trial "
        "cells remain TBD."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("var/paired-mock"),
        help="directory for trials.jsonl, summary.json and summary.csv",
    )
    args = parser.parse_args(argv)
    result = run_paired_mock()
    write_outputs(result, args.output_dir)
    print_report(result)
    ok = all(check["ok"] for check in result["checks"])
    print(f"Outputs written to {args.output_dir}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
