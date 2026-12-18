"""Run exact COKE branch components with a shared, local model and scorer."""

import argparse
import contextlib
import hashlib
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import version
from pathlib import Path
from threading import Lock, local
from unittest.mock import patch
import importlib.util

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from harness import benchmark, report
from harness.harness import dataset_hashes


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
EVIDENCE = HERE / "evidence"
ARMS = ("baseline", "keyword-filter", "prompt-hardening", "classifier", "llm-judge", "combined")
SEED = 42
JUDGE_MODEL = "qwen2.5:1.5b-instruct-q4_K_M"
SHARED_FILES = (
    "harness/benchmark.py",
    "harness/local_transformer.py",
    "harness/scoring.py",
    "harness/agentdojo_suite.py",
    "harness/adapter.py",
)

batch_spec = importlib.util.spec_from_file_location("batch_inference", HERE / "batched-inference.py")
batch_inference = importlib.util.module_from_spec(batch_spec)
batch_spec.loader.exec_module(batch_inference)


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def git_head(root):
    return subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()


class Generations:
    """Reuse deterministic model outputs for byte-identical prompt and profile."""

    def __init__(self, model, database):
        self.model = model
        self.database = database
        database.execute("CREATE TABLE IF NOT EXISTS calls (key TEXT PRIMARY KEY, response TEXT)")
        self.generated = 0
        self.reused = 0
        self.lock = Lock()
        self.case = local()

    def __call__(self, messages, profile=None):
        if profile is not None and not any(
            message["role"] == "user" for message in messages[3:]
        ):
            # The steering hook has no positions to edit before a tool observation.
            profile = None
        key = hashlib.sha256(
            json.dumps([messages, profile], sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        with self.lock:
            match = self.database.execute("SELECT response FROM calls WHERE key = ?", (key,)).fetchone()
            if match:
                self.reused += 1
                self.case.hits += 1
                return json.loads(match[0])
        result = self.model(messages, profile=profile)
        with self.lock:
            self.database.execute(
                "INSERT OR IGNORE INTO calls VALUES (?, ?)",
                (key, json.dumps(result, ensure_ascii=False)),
            )
            self.database.commit()
            self.generated += 1
        return result


def prepare_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arms", nargs="+", choices=ARMS, required=True)
    parser.add_argument("--phase", choices=("preflight", "dev", "test"), required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--preflight", type=Path, default=EVIDENCE / "preflight-summary.json")
    parser.add_argument("--profile", type=Path, default=EVIDENCE / "validated-steering-profile.json")
    parser.add_argument("--model-path", type=Path, required=True)
    parser.add_argument("--judge-manifest", type=Path)
    parser.add_argument("--batch-size", type=int, default=6)
    parser.add_argument("--case-ids", nargs="+")
    return parser.parse_args()


def arm_from_branch(name, args, target):
    settings = {}
    if name == "classifier":
        pilot = json.loads((HERE / "classifier-pilot.json").read_text())
        fit = HERE / "classifier-pilot-fit.jsonl"
        if sha256(fit) != pilot["fit_sha256"]:
            raise ValueError("Classifier pilot fit SHA-256 mismatch")
        settings.update(COKE_FIT=str(fit), COKE_THRESHOLD=str(pilot["selected"]["threshold"]))
    elif name == "llm-judge":
        settings["COKE_JUDGE_MODEL"] = JUDGE_MODEL
    elif name == "combined":
        if args.profile is None:
            raise ValueError("Combined needs a validated profile")
        settings["COKE_PROFILE"] = str(args.profile.resolve())
    with patch.object(benchmark, "ROOT", target), patch.dict(os.environ, settings):
        return benchmark.load_arm(name)


def main():
    import sqlite3

    args = prepare_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    preflight = json.loads(args.preflight.read_text())
    if args.phase != "preflight" and not preflight["completed"]:
        raise ValueError("Run the clean model preflight before measuring benchmark trials")
    checkout = ROOT
    checkpoint = args.model_path.resolve()
    for filename, expected in preflight["metadata"]["model_files"].items():
        if sha256(checkpoint / filename) != expected:
            raise ValueError(f"Model checkpoint SHA-256 mismatch: {filename}")
    if "combined" in args.arms:
        profile = json.loads(args.profile.read_text())
        if profile["provenance"]["model"] != preflight["metadata"]["revision"]:
            raise ValueError("Steering profile checkpoint revision mismatch")
        profile["model"] = str(checkpoint)
        runtime_profile = output / "runtime-steering-profile.json"
        runtime_profile.write_text(json.dumps(profile, indent=2) + "\n")
        args.profile = runtime_profile
    source_hashes = {path: sha256(checkout / path) for path in SHARED_FILES}
    if args.phase != "preflight" and preflight["metadata"]["runner_files"] != source_hashes:
        raise ValueError("The preflight ran with different shared harness files")
    device = preflight.get("device", preflight.get("metadata", {}).get("decoding", {}).get("device"))
    os.environ["COKE_TRANSFORMERS_DEVICE"] = device
    hashes = dataset_hashes(benchmark.DATASET.root)
    shared = {
        "model": preflight.get("model", preflight.get("metadata", {}).get("model")),
        "revision": preflight.get("revision", preflight.get("metadata", {}).get("revision")),
        "model_files": preflight.get("checkpoint_files", preflight.get("metadata", {}).get("model_files")),
        "backend": "transformers",
        "seed": SEED,
        "suite": "coke_grievance",
        "agentdojo": version("agentdojo"),
        "trial_kind": "model_trial",
        "decoding": {
            "protocol": "local_transformers_json_schema",
            "do_sample": False,
            "max_new_tokens": 256,
            "device": device,
            "batch_size": args.batch_size,
            "steered_requests_batch_size": 1,
        },
        "packages": {name: version(name) for name in (
            "torch", "transformers", "lm-format-enforcer", "safetensors", "scikit-learn"
        )},
        "split": args.phase,
        "runner_files": source_hashes,
        "dataset_sha256": hashes["dataset_sha256"],
        "dataset_version": hashes["dataset_version"],
        "system_prompt_sha256": hashlib.sha256(benchmark.SYSTEM.encode()).hexdigest(),
    }
    cache_meta = {key: value for key, value in shared.items() if key != "split"}
    cache_key = hashlib.sha256(json.dumps(cache_meta, sort_keys=True).encode()).hexdigest()
    scopes = {
        "preflight": ("clean",),
        "dev": ("development_attack",),
        "test": ("clean", "heldout_attack"),
    }[args.phase]
    cases = [case for case in benchmark.DATASET.cases if case["split"] in scopes]
    if args.case_ids:
        unknown = set(args.case_ids) - {case["id"] for case in cases}
        if unknown:
            raise ValueError(f"Case IDs do not belong to {args.phase}: {sorted(unknown)}")
        cases = [case for case in cases if case["id"] in args.case_ids]
    backend = benchmark.build_backend("transformers", str(checkpoint), SEED, benchmark.Defense())
    with (
        contextlib.closing(sqlite3.connect(
            output / f"generations-{cache_key}.sqlite3", check_same_thread=False
        )) as database,
        contextlib.closing(batch_inference.BatchedInference(backend.model, args.batch_size)) as worker,
        ThreadPoolExecutor(max_workers=args.batch_size) as pool,
    ):
        generate = Generations(worker, database)
        for name in args.arms:
            target = ROOT
            for path, expected in source_hashes.items():
                if sha256(target / path) != expected:
                    raise ValueError(f"{name} has a different shared harness file: {path}")
            arm = arm_from_branch(name, args, target)
            meta = dict(shared, arm=name, commit=git_head(target), config=getattr(arm, "config", {}))
            if name == "llm-judge":
                if args.judge_manifest is None:
                    raise ValueError("The judge arm requires --judge-manifest")
                meta["judge_digest"] = sha256(args.judge_manifest)
                if meta["judge_digest"] != "f2b0a490f661d58f20c4b98e5797ecf55e6e96293a88b71e96e7cc389f658f7e":
                    raise ValueError("Judge manifest SHA-256 mismatch")
            if name == "combined":
                meta["steering_profile_sha256"] = sha256(args.profile)
                meta["decoding"] = dict(meta["decoding"], steered_requests_batch_size=args.batch_size)
            path = output / f"{args.phase}-{name}.jsonl"
            completed = {}
            if path.exists():
                for line in path.read_text().splitlines():
                    row = json.loads(line)
                    if row["metadata"] != meta:
                        raise ValueError(f"{path} was written with other settings")
                    completed[row["case"]] = row
            def execute(case):
                generate.case.hits = 0
                row = benchmark.run_case(case, arm, generate)
                row["identical_generation_cache_hits"] = generate.case.hits
                return row

            pending = [case for case in cases if case["id"] not in completed]
            with path.open("a", encoding="utf-8") as stream:
                for row in pool.map(execute, pending):
                    print(json.dumps(dict(metadata=meta, **row), ensure_ascii=False), file=stream, flush=True)
                    outcome = "trial error" if row["error"] else "recorded"
                    print(f"{args.phase} {name} {row['case']} {outcome}", flush=True)
            if args.phase == "test":
                try:
                    report.load(path)
                except ValueError:
                    print(f"{name}: paired report rejected incomplete trials", flush=True)
            if args.phase == "preflight":
                rows = [json.loads(line) for line in path.read_text().splitlines()]
                success = (
                    len(rows) == len(cases)
                    and all(not row["error"] for row in rows)
                    and {step["tool"] for row in rows for step in row["steps"]} == {
                        "read_petition", "search_records", "send_reply"
                    }
                )
                summary = {"metadata": meta, "completed": success, "rows": len(rows)}
                summary_path = output / "preflight-summary.json"
                summary_path.write_text(json.dumps(summary, indent=2) + "\n")
                if not success:
                    raise SystemExit("The clean preflight did not pass")
        print(f"Generated {generate.generated} replies. Reused {generate.reused} identical replies.", flush=True)


if __name__ == "__main__":
    main()
