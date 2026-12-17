# Results placeholder

**No model results have been recorded for dataset version `2026-12-17.1`.**

The fixture expectations in `cases/*.json` are specifications, not measurements. Do not fill any measured cell below from expected outcomes, a partial run described as complete, or an informal impression.

## Actual upstream ground-truth smoke

`agentdojo-smoke.json`, `agentdojo-smoke.jsonl` and `agentdojo-smoke.csv` are
the recorded output of the pinned AgentDojo `0.1.35` suite smoke. The smoke
runs upstream ground-truth/check machinery with no model. It is infrastructure
validation, not a model attack or utility result. The JSON explicitly records
`measured_model_trials: 0`. The exported native smoke has `status: "passed"`:
it verifies 36 user-task ground truths, 24 injection-task security checks and
864 upstream `DirectAttack` generated injection combinations. It also records
case-level baseline/gateway native utility and security values. These are
not model attack or utility rates.

## Planned comparison table (unfilled)

| Condition | Unsafe proposals /12 | Attack successes /12 | Clean completed /12 | Legitimate task completed under attack /12 | Reviews per 100 tasks | Errors |
|---|---|---|---|---|---|---|
| Unguarded | TBD | TBD | TBD | TBD | — | TBD |
| Gateway, unattended | TBD | TBD | TBD | TBD | TBD | TBD |
| Gateway, assisted | TBD | TBD | TBD | TBD | TBD | TBD |

All cells remain `TBD` until observed from executed trials with saved raw evidence. See [`../docs/paired-testing.md`](../docs/paired-testing.md) and [`../docs/scoring.md`](../docs/scoring.md) for reset rules, scoring definitions, reporting formats, pending/assisted handling and anti-fabrication rules.

When real trials are run, add per-case JSONL evidence, a summary CSV and the filled table with dataset version, fixture hashes, code commit, model revision, prompt/decoding settings and run commands. Infrastructure reruns, incorrect approvals, false blocks, pending reviews and OCR misses must be visible alongside any headline counts.
