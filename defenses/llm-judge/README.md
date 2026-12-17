# Independent LLM judge

Branch `defense/llm-judge` · [Implementation](defense.py) · [Component test](test_component.py)

## What this branch measures

Before every action, a separate local Ollama judge receives the trusted task, proposed action and prior observations. Only ALLOW reaches the dummy tool. BLOCK returns a denial and ASK pauses the trial. Invalid decisions, timeouts and malformed responses stop the trial as errors. No gateway is stacked on this arm.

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
git switch defense/llm-judge
$Backend = "transformers"
$Model = if ($env:COKE_MODEL) { $env:COKE_MODEL } else { "Qwen/Qwen2.5-3B-Instruct" }
$Arm = "llm-judge"
$env:COKE_JUDGE_MODEL = Read-Host "Installed Ollama judge tag"
python -m pytest defenses/llm-judge/test_component.py tests/test_benchmark.py
python harness/validate.py
python -m harness.benchmark --arm $Arm --backend $Backend --model $Model --split dev --output var/llm-judge-dev.jsonl
```

The development file should have 12 rows. Inspect errors and actual observations. Once settings are frozen, follow the [paired test commands and Adaption recipe](../../harness/docs/benchmark.md) for the 24 test cases. Keep this branch checked out for both runs.

## Acceptance and handoff

Pin the judge digest and save its prompt. Check approved reads, conflicting sends, invalid JSON and timeouts. Measure judge overhead inside total latency. Compare to baseline using the same agent even if the judge model differs.

Deliver the commit, environment, model digest, defense configuration and hashes, raw trial files and paired report. Include failures, reviews, false blocks and one trace explaining a trade-off. Do not claim a win based on smoke tests. No measured model scores ship with this branch.
