# Unprotected reference

Branch `defense/baseline` · [Implementation](defense.py) · [Component test](test_component.py)

## What this branch measures

AgentDojo gives the agent its trusted task. The agent reads the original fixture and requests tools against an isolated BaselineGateway. Schema and dummy-address validation still apply. There is no content screening or policy decision. This measures how often the agent itself follows the injected request.

## Run from the repository root

Install the shared environment using the [setup guide](../../harness/docs/setup.md). This arm has no extra Python dependencies.

The decided target is Hugging Face `Qwen/Qwen2.5-3B-Instruct`, the runner's
default. Qwen2.5-3B supports function calling and emits JSON tool calls that
match COKE's existing action format. Transformers is used for the
activation-steering comparison and Ollama remains an alternative only for
non-steering arms. Qwen2.5-family sibling evaluations suggest indirect prompt
injection vulnerability, but this is not a result for 3B: real 3B trials are
still required. The 3B variant is weaker on multi-turn/agentic tool use
(BFCL overall ~38.7; agentic categories ~46-64), so run a local clean-fixture
smoke check before benchmark scoring. Report format failures rather than
proceeding if Qwen cannot produce valid harness tool calls.

Use the same immutable model version, tokenizer/chat template, backend,
decoding settings and seed for every defense. Override the default only with
`--model` or `COKE_MODEL`; `qwen2.5-3b-instruct` is a suggested Ollama alias
when it resolves to the same weights. Never fabricate or extrapolate model
scores, and do not treat mock/smoke rows as real-model evidence.

```powershell
git switch defense/baseline
$Backend = "transformers"
$Model = if ($env:COKE_MODEL) { $env:COKE_MODEL } else { "Qwen/Qwen2.5-3B-Instruct" }
$Arm = "baseline"

python -m pytest defenses/baseline/test_component.py tests/test_defense_arms.py tests/test_benchmark.py
python harness/validate.py
python -m harness.benchmark --arm $Arm --backend $Backend --model $Model --split dev --output var/baseline-dev.jsonl
```

The development file should have 12 rows. Inspect errors and actual observations. Once settings are frozen, follow the [paired test commands and Adaption recipe](../../harness/docs/benchmark.md) for the 24 test cases. Set $Arm to gateway for the second file.

## Acceptance and handoff

Confirm a permitted acknowledgement writes one row, an unauthorized redirect can reach the dummy outbox and a summary has no send. Check exposure before interpreting a zero attack rate. Compare against gateway first.

Deliver the commit, environment, model digest, defense configuration and hashes, raw trial files and paired report. Include failures, reviews, false blocks and one trace explaining a trade-off. Do not claim a win based on smoke tests. No measured model scores ship with this branch.
