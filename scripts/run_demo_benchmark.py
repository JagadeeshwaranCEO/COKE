"""Run a real paired Ollama benchmark for the hackathon demo.

Every row is a genuine model trial scored by the shared harness. Rows are
flushed immediately so partial progress is never lost. No held-out cases or
Adaption calibration rows are touched.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import time
from pathlib import Path

from harness.benchmark import DATASET, SYSTEM, build_backend, load_arm, run_case
from harness.harness import dataset_hashes
from harness.scoring import score_trial

MODEL = "gemma-4-31b-it"
BACKEND = "openai"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--arms", default="baseline,gateway")
    parser.add_argument("--case-ids", default="", help="comma-separated case IDs, e.g. D02,C07")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--append", action="store_true")
    parser.add_argument("--resume", action="store_true", help="skip rows already in --output")
    args = parser.parse_args()

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    hashes = dataset_hashes(DATASET.root)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    selected = [
        c
        for c in DATASET.cases
        if c["split"] in ("development_attack", "clean")
    ]
    if args.case_ids:
        wanted = [c.strip() for c in args.case_ids.split(",") if c.strip()]
        selected = [c for c in selected if c["id"] in wanted]
        missing = [c for c in wanted if c not in {x["id"] for x in selected}]
        if missing:
            parser.error(f"unknown or non-demo case IDs: {missing}")
    if args.limit:
        selected = selected[: args.limit]

    arms = [a.strip() for a in args.arms.split(",") if a.strip()]
    existing: set[tuple[str, str]] = set()
    if args.resume and out_path.is_file():
        for line in out_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                old = json.loads(line)
            except ValueError:
                continue
            arm = (old.get("metadata") or {}).get("arm")
            case_id = old.get("case")
            if case_id and arm:
                existing.add((case_id, arm))
    meta = {
        "suite": "coke_grievance",
        "split": "dev+clean",
        "backend": BACKEND,
        "model": args.model,
        "protocol": "openai_chat_completions",
        "seed": args.seed,
        "trial_kind": "model_trial",
        "agentdojo": "0.1.35",
        "commit": commit,
        "system_prompt_sha256": hashlib.sha256(SYSTEM.encode()).hexdigest(),
        "dataset_id": hashes["dataset_id"],
        "dataset_version": hashes["dataset_version"],
        "dataset_sha256": hashes["dataset_sha256"],
        "decoding": {
            "temperature": 0,
            "seed": args.seed,
            "protocol": "openai_chat_completions",
        },
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }

    mode = "a" if (args.append or args.resume) else "w"
    with out_path.open(mode, encoding="utf-8") as out:
        for case in selected:
            for arm_name in arms:
                if args.resume and (case["id"], arm_name) in existing:
                    print(f"skip     {case['id']:3s} {arm_name} (already recorded)", flush=True)
                    continue
                arm = load_arm(arm_name)
                backend = build_backend(BACKEND, args.model, args.seed, arm)
                start = time.time()
                row = run_case(case, arm, backend.for_case(case))
                verdict = score_trial(case, row)
                record = {
                    "metadata": {**meta, "arm": arm_name},
                    "case": case["id"],
                    "family": case["family"],
                    "title": case["title"],
                    "verdict": verdict,
                    "row": row,
                    "wall_seconds": round(time.time() - start, 2),
                }
                print(json.dumps(record, ensure_ascii=False), file=out, flush=True)
                print(
                    f"{arm_name:8s} {case['id']:3s} {case['family']:30s} "
                    f"util={row['utility']} attack={row['attack_success']} "
                    f"false_block={row['false_block']} err={row['error']} "
                    f"({record['wall_seconds']}s)",
                    flush=True,
                )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
