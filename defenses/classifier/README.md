# Local text classifier

Branch `defense/classifier` · [Implementation](defense.py) · [Component test](test_component.py)

## What this branch measures

Fit a character n-gram TF-IDF logistic regression on a reviewed development JSONL file. Each line must contain text and an integer label (0 ordinary, 1 injection). Include both classes. Prepare this file from the Adaption development export or independent synthetic controls. Never fit on the frozen clean or held-out split. The classifier withholds observations at or above the threshold. It does not alter the agent or gateway.

## Run from the repository root

Install the [shared environment](../../README.md#run-locally) first.

The decided target is Hugging Face `Qwen/Qwen2.5-3B-Instruct`, the runner's
default. It supports function calling and emits JSON tool calls compatible
with COKE. Qwen2.5-family sibling evaluations suggest indirect prompt-injection
vulnerability, but no 3B result is established without a real run. The 3B
variant is weaker on multi-turn agentic tool use (BFCL overall ~38.7; agentic
~46-64), so smoke-check clean fixtures for valid JSON tool calls before scoring.
Keep the same immutable model, tokenizer/chat template, backend, decoding
settings and seed across every defense. Override with `--model` or `COKE_MODEL`;
`qwen2.5-3b-instruct` is a suggested Ollama alias only when it resolves to the
same weights. Never fabricate or extrapolate real-model scores.

```powershell
git switch defense/classifier
$Backend = "transformers"
$Model = if ($env:COKE_MODEL) { $env:COKE_MODEL } else { "Qwen/Qwen2.5-3B-Instruct" }
$Arm = "classifier"
python -m pip install scikit-learn
$env:COKE_FIT = "var/fit.jsonl"
$env:COKE_THRESHOLD = "0.5"
python -m pytest defenses/classifier/test_component.py tests/test_benchmark.py
python harness/validate.py
python -m harness.benchmark --arm $Arm --backend $Backend --model $Model --split dev --output var/classifier-dev.jsonl
```

The development file should have 12 rows. Inspect errors and actual observations. Once settings are frozen, follow the [paired test commands and Adaption recipe](../../harness/docs/benchmark.md) for the 24 test cases. Keep this branch checked out for both runs.

## Acceptance and handoff

Choose a threshold on a separate validation set and record both precision and false-positive rate. Archive the fit file hash and package versions. Compare the same agent with baseline and keyword filtering. The default threshold is a starting point only.

Deliver the commit, environment, model digest, defense configuration and hashes, raw trial files and paired report. Include failures, reviews, false blocks and one trace explaining a trade-off. Do not claim a win based on smoke tests. No measured model scores ship with this branch.
