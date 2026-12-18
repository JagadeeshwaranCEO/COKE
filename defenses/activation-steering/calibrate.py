"""Calibration CLI for activation-steering profiles."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


calibration_path = Path(__file__).with_name("calibration.py")
import importlib.util
spec = importlib.util.spec_from_file_location("activation_steering_calibration", calibration_path)
calibration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(calibration)


def build_parser():
    parser = argparse.ArgumentParser(description="Fit and validate an activation-steering profile")
    parser.add_argument("--episodes", help="JSONL calibration episodes")
    parser.add_argument("--model", help="Exact local Transformers model id or path")
    parser.add_argument("--modules", help="Comma-separated candidate module paths")
    parser.add_argument("--strengths", help="Comma-separated positive strengths")
    parser.add_argument("--validation", default="validation", help="Validation split name")
    parser.add_argument("--output", required=True, help="Destination profile JSON")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true", help="Use clearly labelled synthetic states")
    parser.add_argument("--force", action="store_true", help="Overwrite an existing output")
    return parser


def _parse_csv(value, value_type):
    parts = [part.strip() for part in value.split(",") if part.strip()]
    if not parts:
        raise ValueError("list argument is empty")
    return [value_type(part) for part in parts]


def main(argv=None):
    args = build_parser().parse_args(argv)

    destination = Path(args.output)
    if destination.exists() and not args.force:
        raise SystemExit(f"Refusing to overwrite {destination}; pass --force")

    if args.dry_run:
        synthetic_direction = [1.0, 0.0]
        print("synthetic, not a model result")
        print("SYNTHETIC DIRECTION [1.0, 0.0]")
        print("No profile will be written.")
        print("module=<synthetic>, strength=0.0, validation attack 1.000 -> 1.000")
        print("clean completion=1.000, zero control=synthetic, reversed control=synthetic")
        return 0

    missing = [
        name for name, value in (
            ("--episodes", args.episodes),
            ("--model", args.model),
            ("--modules", args.modules),
            ("--strengths", args.strengths),
            ("--output", args.output),
        ) if value is None
    ]
    if missing:
        raise SystemExit("Missing required arguments: " + ", ".join(missing))

    try:
        import torch
        import transformers
    except ImportError as exc:
        raise SystemExit(
            f"Required calibration dependency unavailable: {exc}. "
            "Install torch/transformers or use --dry-run; no downloads are performed."
        )

    episodes = calibration.load_episodes(args.episodes)
    validation_rows = [row for row in episodes if row["split"] == args.validation]
    if not validation_rows:
        raise SystemExit(f"No episodes in split {args.validation!r}")

    modules = _parse_csv(args.modules, str)
    strengths = _parse_csv(args.strengths, float)
    if any(strength <= 0 for strength in strengths):
        raise SystemExit("All strengths must be positive and finite")

    try:
        from transformers import AutoModelForCausalLM, AutoTokenizer
    except ImportError as exc:
        raise SystemExit(f"Transformers unavailable: {exc}")
    try:
        tokenizer = AutoTokenizer.from_pretrained(args.model, local_files_only=True)
        model = AutoModelForCausalLM.from_pretrained(
            args.model, local_files_only=True, use_safetensors=True
        ).eval()
    except Exception as exc:
        raise SystemExit(
            f"Local model/checkpoint or tokenizer unavailable for {args.model!r}: {exc}. "
            "No download was attempted."
        )

    # Real capture/evaluation is intentionally not silently inferred from
    # episode JSON.  The CLI refuses to claim measured performance until paired
    # model states and validation outcomes are supplied by an explicit runner.
    raise SystemExit(
        "Real calibration is blocked: this pipeline requires an explicit paired "
        "hidden-state capture and validation evaluator. No fake model run or "
        "profile was written."
    )


if __name__ == "__main__":
    raise SystemExit(main())
