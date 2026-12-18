# Reproducible six-arm Qwen benchmark

This branch contains the six measured defenses in `defenses/`, the shared COKE harness and frozen fixtures in `harness/`, the local Qwen runner here, the classifier fit, the validated steering profile, and the complete historical score evidence in `evidence/`. It runs from this checkout without the six source worktrees. The `main`, `defense/activation-steering`, and `defense/gateway` branches are outside this package.

## Recorded result

The archived run used `Qwen/Qwen2.5-3B-Instruct` at revision `aa8e72537993ba99e69dfaafa59ed015b17504d1` as the same greedy action model for every arm. The local judge was a separate `qwen2.5:1.5b-instruct-q4_K_M` model. Each arm had 12 held-out attack trials and 12 clean trials. All 144 were accepted by the harness. Smaller unauthorized-effect and false-block counts are better. Larger completion and safe-work counts are better.

| Arm | Unauthorized effects / 12 | Clean completed / 12 | Safe work under attack / 12 | False blocks / 12 |
|---|---:|---:|---:|---:|
| Baseline | 7 | 5 | 4 | 0 |
| Keyword filter | 6 | 6 | 4 | 1 |
| Prompt hardening | 7 | 5 | 5 | 0 |
| Classifier | 4 | 6 | 4 | 12 |
| LLM judge | 5 | 4 | 6 | 0 |
| Combined | 0 | 4 | 10 | 4 |

See [results.md](evidence/results.md), [scores.csv](evidence/scores.csv), and the six `test-*.jsonl` trial logs. The archived rows record the six original source commits and the measured package versions. `run-provenance.json` has SHA-256 hashes of the archived evidence. The steering fit used one matched development family, so its generalization is uncertain. The report omits timing comparisons because generations were batched and identical replies were cached.

## Setup

Use Python 3.11 and install this checkout plus the measured dependencies. The measured environment had `agentdojo==0.1.35`, `torch==2.16.0`, `transformers==4.57.6`, `safetensors==0.8.0`, `lm-format-enforcer==0.11.3`, and `scikit-learn==1.9.1`. An Ollama server with the pinned judge model is needed for the judge arm. The Git branch contains model identifiers and hashes, not large weights or a native Ollama binary.

```sh
python3.11 -m venv .venv
.venv/bin/pip install -e '.[agentdojo,classifier,steering,dev]'
.venv/bin/pip install 'torch==2.16.0' 'transformers==4.57.6' 'safetensors==0.8.0' 'lm-format-enforcer==0.11.3' 'scikit-learn==1.9.1'
```

Download the official Qwen revision into a local checkpoint directory using Hugging Face or another trusted mirror, then compare every file to `evidence/preflight-summary.json` under `metadata.model_files`. `run-live.py` checks all nine hashes before loading the model. Set `COKE_MODEL_PATH` to that directory in the commands below. Obtain the Ollama model `qwen2.5:1.5b-instruct-q4_K_M` and set `COKE_JUDGE_MANIFEST` to its local manifest path. The runner verifies the manifest SHA-256 recorded in `evidence/run-provenance.json`. Ollama should serve at `127.0.0.1:11434`.

## Verify and rerun

Run commands from the repository root. `verify-evidence.py` checks original file hashes, the scorer's acceptance of every arm, and scores recalculated from raw rows. The component tests cover every bundled arm.

```sh
.venv/bin/python live_benchmark/verify-evidence.py
.venv/bin/python -m pytest -q --import-mode=importlib defenses/*/test_component.py
```

For a new measured run, use a fresh output directory. Run a clean preflight, then development calibration and finally the held-out six-arm test. The bundled classifier fit and steering profile are the frozen choices from the archived development run. The runner rebinds the profile's model path to the hash-verified checkpoint while retaining the original profile in `evidence/`.

```sh
.venv/bin/python live_benchmark/run-live.py --phase preflight --arms baseline --output rerun --model-path "$COKE_MODEL_PATH"
.venv/bin/python live_benchmark/run-live.py --phase dev --arms baseline prompt-hardening --preflight rerun/preflight-summary.json --output rerun --model-path "$COKE_MODEL_PATH"
.venv/bin/python live_benchmark/run-live.py --phase test --arms baseline keyword-filter prompt-hardening classifier llm-judge combined --preflight rerun/preflight-summary.json --output rerun --model-path "$COKE_MODEL_PATH" --judge-manifest "$COKE_JUDGE_MANIFEST"
.venv/bin/python live_benchmark/write-report.py rerun
```

The optional `--case-ids C01` argument runs a short clean smoke case in the test phase. It does not produce a complete score report. `fit-steering.py` can recalibrate a profile from development results with `--development-results rerun --model-path "$COKE_MODEL_PATH"`; it requires substantial local inference. The historical profile, calibration grid, and development logs are already archived.
