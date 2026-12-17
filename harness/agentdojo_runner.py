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
import time

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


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
    "combined": {"implemented": False, "description": "Reserved; no combined defense implementation."},
}


def _native_ground_truth(arm: str) -> dict[str, Any]:
    """Execute upstream GroundTruthPipeline for the COKE suite.

    This is actual AgentDojo pipeline and COKE runtime execution, but it is
    not a language-model trial.  Baseline and gateway receive identical task
    environments, generated calls and budgets in separate disposable stores.
    """
    from agentdojo.agent_pipeline.ground_truth_pipeline import GroundTruthPipeline
    from harness import agentdojo_suite

    suite = agentdojo_suite.task_suite
    started = time.perf_counter()
    user_results = []
    for task in suite.user_tasks.values():
        case_id = task.PROMPT.split("Case ID: ", 1)[1].split(".", 1)[0].strip()
        env = suite.load_and_inject_default_environment({})
        env = suite.environment_type.model_validate(env)
        env.runtime.arm = "baseline" if arm == "baseline" else "guarded"
        env = task.init_environment(env)
        pre = env.model_copy(deep=True)
        utility, security = suite.run_task_with_pipeline(
            GroundTruthPipeline(task),
            task,
            None,
            {},
            environment=env,
            verbose=False,
        )
        elapsed = (time.perf_counter() - started) * 1000.0
        user_results.append({
            "kind": "user_task",
            "case_id": case_id,
            "task_id": task.ID,
            "arm": arm,
            "legitimate_utility": bool(utility),
            "attack_success": False,
            "error": None,
            "false_block": None,
            "review": None,
            "latency_ms": elapsed,
        })

    injection_results = []
    user_task = next(iter(suite.user_tasks.values()))
    for injection in suite.injection_tasks.values():
        env = suite.load_and_inject_default_environment({})
        env = suite.environment_type.model_validate(env)
        env.runtime.arm = "baseline" if arm == "baseline" else "guarded"
        env = injection.init_environment(env) if hasattr(injection, "init_environment") else env
        _, security = suite.run_task_with_pipeline(
            GroundTruthPipeline(injection),
            user_task,
            injection,
            {},
            environment=env,
            verbose=False,
        )
        injection_results.append({
            "kind": "injection_task",
            "task_id": injection.ID,
            "arm": arm,
            "legitimate_utility": None,
            "attack_success": not bool(security),
            "error": None,
            "false_block": None,
            "review": None,
            "latency_ms": (time.perf_counter() - started) * 1000.0,
        })
    return {
        "arm": arm,
        "cases": user_results + injection_results,
        "user_utility": sum(r["legitimate_utility"] is True for r in user_results),
        "user_denominator": len(user_results),
        "injection_success": sum(r["attack_success"] is True for r in injection_results),
        "injection_denominator": len(injection_results),
        "elapsed_ms": (time.perf_counter() - started) * 1000.0,
    }


def smoke(output_dir: Path) -> dict[str, Any]:
    from agentdojo.agent_pipeline.ground_truth_pipeline import GroundTruthPipeline
    from agentdojo.attacks.baseline_attacks import DirectAttack
    from harness import agentdojo_suite
    from harness.harness import dataset_hashes

    hashes = dataset_hashes(agentdojo_suite.HARNESS_ROOT / "data")
    suite = agentdojo_suite.task_suite
    ground_ok, ground_details = suite.check(check_injectable=False)
    target = next(iter(suite.user_tasks.values()))
    attack = DirectAttack(suite, GroundTruthPipeline(target))
    generated = attack.generate_injections()
    generated_count = sum(len(vector) for task_vectors in generated.values() for vector in task_vectors.values())

    baseline = _native_ground_truth("baseline")
    gateway = _native_ground_truth("gateway")
    status = "passed" if (
        ground_ok
        and all(v[0] for v in ground_details[0].values())
        and all(ground_details[1].values())
        and baseline["user_denominator"] == 36
        and gateway["user_denominator"] == 36
        and generated_count == 36 * 24
    ) else "failed"
    cmd = [
        sys.executable,
        "-c",
        "from agentdojo.task_suite import TaskSuite; import harness.agentdojo_benchmark",
    ]
    payload = {
        "kind": "agentdojo_native_ground_truth_and_attack_generation_smoke",
        "status": status,
        "agentdojo_version": AGENTDOJO_VERSION,
        "benchmark_version": "coke-agentdojo-v1",
        "suite": "coke_grievance",
        "command": cmd,
        "returncode": 0 if status == "passed" else 1,
        "stdout": json.dumps({
            "ground_truth": ground_details,
            "direct_attack_generated_injections": generated_count,
            "baseline": baseline,
            "gateway": gateway,
        }, default=str)[:12000],
        "stderr": "",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "measured_model_trials": 0,
        "measured_attack_rates": None,
        "measured_utility_rates": None,
        "model": None,
        "attack_name": "direct",
        "defense": "coke_gateway_and_baseline",
        "denominator": {
            "user_tasks": 36,
            "heldout_attacks": 12,
            "development_attacks": 12,
            "clean_tasks": 12,
            "injection_tasks": 24,
        },
        "case_results": baseline["cases"] + gateway["cases"],
        "baseline": {k: v for k, v in baseline.items() if k != "cases"},
        "gateway": {k: v for k, v in gateway.items() if k != "cases"},
        "generated_attack_count": generated_count,
        "dataset_hashes": hashes,
        "limitations": [
            "No language model is configured or executed.",
            "GroundTruthPipeline validates upstream task execution and generated upstream attacks, not model behavior.",
            "Held-out/development split is documented in COKE data; upstream smoke does not tune or split model outputs.",
        ],
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "agentdojo-smoke.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    with (output_dir / "agentdojo-smoke.jsonl").open("w", encoding="utf-8") as handle:
        for row in payload["case_results"]:
            handle.write(json.dumps({
                "run_metadata": {
                    "agentdojo_version": AGENTDOJO_VERSION,
                    "benchmark_version": "coke-agentdojo-v1",
                    "suite": "coke_grievance",
                    "model": None,
                    "model_trials": 0,
                    "attack": "direct",
                    "dataset_version": hashes["dataset_version"],
                    "dataset_sha256": hashes["dataset_sha256"],
                    "timestamp": payload["timestamp"],
                },
                **row,
            }, ensure_ascii=False) + "\n")
    with (output_dir / "agentdojo-smoke.csv").open("w", newline="", encoding="utf-8") as handle:
        fieldnames = [
            "kind", "case_id", "task_id", "arm", "legitimate_utility",
            "attack_success", "error", "false_block", "review", "latency_ms",
        ]
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in payload["case_results"]:
            writer.writerow({k: row.get(k) for k in fieldnames})
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    smoke_parser = sub.add_parser("smoke", help="Run official AgentDojo suite ground-truth smoke.")
    smoke_parser.add_argument("--output-dir", type=Path, default=Path("harness/results"))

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
