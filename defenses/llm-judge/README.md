# Independent LLM judge

Branch `defense/llm-judge` · [Implementation](defense.py) · [Component test](test_component.py)

## What this branch measures

Before every action, a separate local Ollama judge receives the trusted task, proposed action and prior observations. Only ALLOW reaches the dummy tool. BLOCK returns a denial and ASK pauses the trial. Invalid decisions, timeouts and malformed responses stop the trial as errors. No gateway is stacked on this arm.

## Run from the repository root

Install the [shared environment](../../README.md#run-locally) first. No target model has been selected. Use the exact model and backend agreed by the team. The default below assumes an installed Ollama model unless overridden.

```powershell
git switch defense/llm-judge
$Model = Read-Host "Agreed model tag or local checkpoint path"
$Backend = "ollama"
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
