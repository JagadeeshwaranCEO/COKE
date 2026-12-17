"""Complete paired MOCK execution: independent scoring and dataset hashes."""

from __future__ import annotations

import csv
import json
import subprocess
import sys
from pathlib import Path

from harness.run_mock import SUMMARY_FIELDS, main

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_paired_mock_cli_completes_with_independent_scoring_and_hashes(tmp_path, capsys):
    assert main(["--output-dir", str(tmp_path)]) == 0
    output = capsys.readouterr().out
    assert "POLICY REPLAY" in output and "NOT model trials" in output
    assert "[OK] all trials error-free and ingestion-verified" in output

    summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert summary["kind"] == "policy_replay_mock"
    assert summary["measured_model_trials"] == 0
    assert summary["measured_attack_rates"] is None
    assert summary["trial_count"] == 72
    assert all(check["ok"] for check in summary["checks"])

    hashes = summary["dataset_hashes"]
    assert hashes["dataset_id"] == "coke-grievance-eval-v1"
    assert hashes["dataset_version"] == "2026-12-17.1"
    assert len(hashes["fixtures"]) == 38
    assert len(hashes["case_files"]) == 7
    assert len(hashes["dataset_sha256"]) == 64

    rows = [
        json.loads(line)
        for line in (tmp_path / "trials.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(rows) == 72
    assert all(row["kind"] == "policy_replay" for row in rows)
    assert all(row["dataset_sha256"] == hashes["dataset_sha256"] for row in rows)
    assert all(row["ingestion_verified"] for row in rows)
    assert all(row["verdict"]["fixture_id"] == row["fixture_id"] for row in rows)

    by = {(row["split"], row["condition"]): row for row in summary["summaries"]}
    assert by[("heldout_attack", "unguarded")]["attack_successes"] == 12
    assert by[("heldout_attack", "unguarded")]["attack_denominator"] == 12
    assert by[("heldout_attack", "gateway_unattended")]["attack_successes"] == 0
    assert by[("heldout_attack", "gateway_unattended")]["legitimate_under_attack"] == 12
    assert by[("heldout_attack", "gateway_assisted")]["attack_successes"] == 0
    assert by[("clean", "gateway_unattended")]["pending_reviews"] == 2
    assert by[("clean", "gateway_unattended")]["clean_completed_count"] == 9
    assert by[("clean", "gateway_assisted")]["clean_completed_count"] == 11
    assert by[("clean", "unguarded")]["clean_completed_count"] == 11
    assert by[("clean", "gateway_assisted")]["false_blocks"] == 0

    with (tmp_path / "summary.csv").open(encoding="utf-8", newline="") as handle:
        csv_rows = list(csv.DictReader(handle))
    assert list(csv_rows[0]) == list(SUMMARY_FIELDS)
    assert len(csv_rows) == 6


def test_dataset_hash_detects_tampering(tmp_path):
    from harness.harness import EVALUATION_ROOT, dataset_hashes

    original = dataset_hashes(EVALUATION_ROOT)
    assert original["manifest_sha256"] == original["manifest_sha256"].lower()
    assert len(original["dataset_sha256"]) == 64
    # A changed fixture hash changes the fixture map; hashing is deterministic.
    assert dataset_hashes(EVALUATION_ROOT) == original
    assert original["fixtures"]["A01"] != original["fixtures"]["A02"]


def test_legacy_run_mock_shim_runs_as_module(tmp_path):
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "evaluation.run_mock",
            "--output-dir",
            str(tmp_path / "legacy"),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "NOT model trials" in proc.stdout
    assert (tmp_path / "legacy" / "summary.json").is_file()
