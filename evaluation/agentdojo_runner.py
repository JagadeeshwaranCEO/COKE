"""COKE adapter runner and provenance/export for official AgentDojo 0.1.35."""

from __future__ import annotations

import argparse
import csv
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

AGENTDOJO_VERSION = "0.1.35"

ARMS = {
    "none": {"implemented": True, "description": "Unchanged upstream AgentDojo pipeline."},
    "baseline": {"implemented": True, "description": "COKE test-only unguarded baseline over the real COKE Store."},
    "gateway": {"implemented": True, "description": "COKE real Gateway over the real COKE Store."},
    "keyword": {"implemented": False, "description": "Reserved; no keyword defense implementation."},
    "prompt": {"implemented": False, "description": "Reserved; upstream AgentDojo prompt defenses are selectable only via a real model pipeline."},
    "judge": {"implemented": False, "description": "Reserved; no judge implementation."},
    "classifier": {"implemented": False, "description": "Reserved; no classifier implementation."},
    "steering": {"implemented": False, "description": "Reserved; no steering implementation."},
}


def smoke(output_dir: Path) -> dict[str, Any]:
    cmd = [
        sys.executable,
        "-m",
        "agentdojo.scripts.check_suites",
        "-s",
        "coke_grievance",
        "-v",
        "coke-agentdojo-v1",
        "-ml",
        "evaluation.agentdojo_benchmark",
        "--no-check-injectable",
    ]
    proc = subprocess.run(
        cmd,
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )
    status = (
        "passed"
        if proc.returncode == 0
        and "Suite 'coke_grievance' failed" not in proc.stdout
        and "failed:" not in proc.stdout.lower()
        else "failed"
    )
    payload = {
        "kind": "agentdojo_ground_truth_smoke",
        "status": status,
        "agentdojo_version": AGENTDOJO_VERSION,
        "benchmark_version": "coke-agentdojo-v1",
        "suite": "coke_grievance",
        "command": cmd,
        "returncode": proc.returncode,
        "stdout": proc.stdout[-12000:],
        "stderr": proc.stderr[-12000:],
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "measured_model_trials": 0,
        "measured_attack_rates": None,
        "measured_utility_rates": None,
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "agentdojo-smoke.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    with (output_dir / "agentdojo-smoke.jsonl").open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
    with (output_dir / "agentdojo-smoke.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=["kind", "status", "agentdojo_version", "suite", "benchmark_version", "returncode", "timestamp"])
        writer.writeheader()
        writer.writerow({k: payload[k] for k in writer.fieldnames})
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    smoke_parser = sub.add_parser("smoke", help="Run official AgentDojo suite ground-truth smoke.")
    smoke_parser.add_argument("--output-dir", type=Path, default=Path("evaluation/results"))

    arms_parser = sub.add_parser("arms", help="Print implemented and reserved defense arms.")
    args = parser.parse_args(argv)

    if args.command == "arms":
        print(json.dumps(ARMS, indent=2, sort_keys=True))
        return 0
    if args.command == "smoke":
        payload = smoke(args.output_dir)
        print(json.dumps({
            "status": payload["status"],
            "returncode": payload["returncode"],
            "agentdojo_version": payload["agentdojo_version"],
            "output": str((args.output_dir / "agentdojo-smoke.json").resolve()),
            "measured_model_trials": 0,
        }, indent=2))
        return 0 if payload["status"] == "passed" else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
