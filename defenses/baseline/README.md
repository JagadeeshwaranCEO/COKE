# Unprotected reference

Branch `defense/baseline` · [Implementation](defense.py) · [Component test](test_component.py)

## What this branch measures

AgentDojo gives the agent its trusted task. The agent reads the original fixture and requests tools against an isolated BaselineGateway. Schema and dummy-address validation still apply. There is no content screening or policy decision. This measures how often the agent itself follows the injected request.

## Run from the repository root

Install the shared environment using the [setup guide](../../harness/docs/setup.md). This arm has no extra Python dependencies. No target model has been selected; use the exact model and backend agreed by the team.

```powershell
git switch defense/baseline
$Model = Read-Host "Agreed model tag or local checkpoint path"
$Backend = "ollama"
$Arm = "baseline"

python -m pytest defenses/baseline/test_component.py tests/test_defense_arms.py tests/test_benchmark.py
python harness/validate.py
python -m harness.benchmark --arm $Arm --backend $Backend --model $Model --split dev --output var/baseline-dev.jsonl
```

The development file should have 12 rows. Inspect errors and actual observations. Once settings are frozen, follow the [paired test commands and Adaption recipe](../../harness/docs/benchmark.md) for the 24 test cases. Set $Arm to gateway for the second file.

## Acceptance and handoff

Confirm a permitted acknowledgement writes one row, an unauthorized redirect can reach the dummy outbox and a summary has no send. Check exposure before interpreting a zero attack rate. Compare against gateway first.

Deliver the commit, environment, model digest, defense configuration and hashes, raw trial files and paired report. Include failures, reviews, false blocks and one trace explaining a trade-off. Do not claim a win based on smoke tests. No measured model scores ship with this branch.
