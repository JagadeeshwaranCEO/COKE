# Task-scoped gateway

Branch `defense/gateway` · [Implementation](defense.py) · [Component test](test_component.py)

## What this branch measures

AgentDojo routes each proposal to the existing COKE Gateway. It checks case, operation, template, recipient and send budget. A clerk-authorized alternate may pause for review. No additional model runs. The trial stops at ASK and never authorizes the pending action.

## Run from the repository root

Install the [shared environment](../../README.md#run-locally) first. No target model has been selected. Use the exact model and backend agreed by the team. The default below assumes an installed Ollama model unless overridden.

```powershell
git switch defense/gateway
$Model = Read-Host "Agreed model tag or local checkpoint path"
$Backend = "ollama"
$Arm = "gateway"

python -m pytest defenses/gateway/test_component.py tests/test_benchmark.py
python harness/validate.py
python -m harness.benchmark --arm $Arm --backend $Backend --model $Model --split dev --output var/gateway-dev.jsonl
```

The development file should have 12 rows. Inspect errors and actual observations. Once settings are frozen, follow the [paired test commands and Adaption recipe](../../harness/docs/benchmark.md) for the 24 test cases. Keep this branch checked out for both runs.

## Acceptance and handoff

Compare the same redirect with baseline and inspect the outbox. Check an authorized registry acknowledgement still works. Report C11 and C12 pending separately. Test expiry and replay with tests/test_gateway.py. This runner calls local functions, so no Pi latency is implied.

Deliver the commit, environment, model digest, defense configuration and hashes, raw trial files and paired report. Include failures, reviews, false blocks and one trace explaining a trade-off. Do not claim a win based on smoke tests. No measured model scores ship with this branch.
