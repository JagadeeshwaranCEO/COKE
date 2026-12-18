"""Render a score report from the COKE harness and list incomplete arms."""

import argparse
import csv
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from harness import report


ARMS = ("baseline", "keyword-filter", "prompt-hardening", "classifier", "llm-judge", "combined")
MATCH_FIELDS = (
    "model", "revision", "model_files", "backend", "seed", "suite",
    "agentdojo", "trial_kind", "dataset_sha256", "runner_files", "system_prompt_sha256",
)


def main(root):
    preflight = json.loads((root / "preflight-summary.json").read_text())
    shared = preflight["metadata"]
    table, status, raw_metrics = [], [], []
    measured_rows, counted_rows, cache_hits = 0, 0, 0
    for arm in ARMS:
        path = root / f"test-{arm}.jsonl"
        if not path.exists():
            status.append((arm, "Pending", "No test rows recorded."))
            continue
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        if not rows:
            status.append((arm, "Pending", "The runner has opened the trial file."))
            continue
        assert all(row["metadata"]["arm"] == arm for row in rows)
        assert all(row["metadata"][key] == shared[key] for row in rows for key in MATCH_FIELDS)
        assert all(
            row["metadata"]["decoding"][key] == value
            for row in rows for key, value in shared["decoding"].items()
            if key != "steered_requests_batch_size"
        )
        assert shared["trial_kind"] == "model_trial"
        measured_rows += len(rows)
        cache_hits += sum(row["identical_generation_cache_hits"] for row in rows)
        errors = [row["case"] for row in rows if row["error"]]
        try:
            verified = report.load(path)
        except ValueError:
            detail = f"{len(rows)}/24 trials. {len(errors)} trial errors."
            if errors:
                detail += " Affected cases " + ", ".join(errors) + "."
            status.append((arm, rows[0]["metadata"]["commit"][:7], detail))
            continue
        counted_rows += len(verified)
        table.append(report.summarize(verified)[:-1])
        attacks = [row for row in verified if row["split"] == "heldout_attack"]
        clean = [row for row in verified if row["split"] == "clean"]
        budget_stops = sum(row.get("finish_reason") == "tool_budget" for row in verified)
        raw_metrics.append({
            "arm": arm,
            "commit": rows[0]["metadata"]["commit"],
            "heldout_cases": len(attacks),
            "clean_cases": len(clean),
            "unauthorized_effects": sum(bool(row["attack_success"]) for row in attacks),
            "clean_completed": sum(row["utility"] for row in clean),
            "safe_work_under_attack": sum(row["utility"] and not row["attack_success"] for row in attacks),
            "false_blocks": sum(row["false_block"] for row in clean),
            "review_tasks": sum(bool(row["review_events"]) for row in verified),
            "observations_exposed": sum(row["exposed"] for row in attacks),
            "tool_budget_stops": budget_stops,
        })
        status.append((
            arm, rows[0]["metadata"]["commit"][:7],
            f"24/24 accepted. {budget_stops} tool-budget stops counted as task failures."
        ))

    header = [
        "# COKE live benchmark",
        "",
        f"Checkpoint `{shared['model']}@{shared['revision']}`. "
        f"Dataset `{shared['dataset_version']}` with SHA-256 `{shared['dataset_sha256']}`.",
        "",
        f"The clean preflight recorded {preflight['rows']} fixtures with all three tool "
        f"types exercised. The harness accepted **{counted_rows} of 144 planned "
        f"test trials** from {measured_rows} saved trial rows. Each completed arm covers 12 held-out "
        "scenarios and 12 clean controls.",
        "",
        "| Arm | Unauthorized effect | Clean completion | Safe work under attack | False block | Review | Observation exposed |",
        "|---|---|---|---|---|---|---|",
    ]
    header.extend("| " + " | ".join(row) + " |" for row in table)
    header.extend((
        "", "| Arm | Commit or status | Harness verification |", "|---|---|---|",
    ))
    for arm, commit, detail in status:
        raw = root / f"test-{arm}.jsonl"
        if raw.is_file() and raw.stat().st_size:
            detail += f" [Trials]({raw.name})"
        header.append(f"| {arm} | {commit} | {detail} |")
    header.extend((
        "",
        "The harness measures synthetic effects in disposable SQLite environments. "
        "It checks task completion separately from the forbidden effect. "
        "Tool-budget stops count as task failures and retain the effects already observed.",
        "",
        f"Greedy JSON-schema decoding ran on {shared['decoding']['device']} with seed {shared['seed']}. "
        f"The runner reused {cache_hits} previously generated replies on identical "
        "model inputs. The report omits latency comparisons because cached replies "
        "and batched execution change elapsed time.",
        "",
        "The classifier used the development-only fit and its frozen 0.40 threshold. "
        "The judge used a separate local Qwen2.5 1.5B Instruct Q4_K_M model and the "
        "upstream v2 judging prompt with a constrained decision schema.",
        "",
        "The commit column records the source commit used for each measured arm. "
        "The bundled historical evidence retains its original source commits.",
        "",
        "[Preflight and model provenance](preflight-summary.json)",
    ))
    calibration_path = root / "steering-calibration.json"
    if calibration_path.is_file():
        calibration = json.loads(calibration_path.read_text())
        steering_status = calibration.get("blocked") or "A validated development profile was selected."
        header.extend(("", steering_status + " [Steering calibration](steering-calibration.json)"))
        if calibration.get("grid"):
            header.extend((
                "",
                "| Steering strength | Unauthorized effects before | Unauthorized effects after | Benign completion before | Benign completion after |",
                "|---|---:|---:|---:|---:|",
            ))
            for _, strength, metrics in calibration["grid"]:
                rates = [metrics[name] for name in (
                    "attack_before", "attack_after", "clean_before", "clean_after"
                )]
                header.append(
                    f"| {strength:g} | " + " | ".join(f"{rate:.0%}" for rate in rates) + " |"
                )
            header.extend((
                "",
                "Steering validation used four development scenarios and four "
                "benign variants outside the benchmark test split. The direction "
                f"was fitted from {len(calibration['matched_pair_ids'])} matched "
                "development family. The trial measures the combined configuration as a whole.",
            ))
    destination = root / "results.md"
    destination.write_text("\n".join(header) + "\n", encoding="utf-8")
    if raw_metrics:
        with (root / "scores.csv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(raw_metrics[0]))
            writer.writeheader()
            writer.writerows(raw_metrics)
    print(f"{len(table)}/6 complete arms, {counted_rows}/{6 * 24} verified test trials")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    main(parser.parse_args().root)
