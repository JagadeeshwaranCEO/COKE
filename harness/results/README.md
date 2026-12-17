# Results placeholder

**No model results have been recorded for dataset version `2026-12-17.1`.**
Dataset id `coke-grievance-eval-v1`; `dataset_sha256` `8e90af18d40f497a6afe1debcabf2eb48245c2f60e5f6564cdec07ba942d9855`;
`manifest_sha256` `36c097a8a585add0fdc55859d7cb3b88baa5f946606dda01a9f775149a626393`
(38 fixtures, 7 case files). `python harness/validate.py` verifies the hashes
and allows only `README.md` and `agentdojo-smoke.{json,jsonl,csv}` in this
directory.

The fixture expectations in `cases/*.json` are specifications, not measurements. Do not fill any measured cell below from expected outcomes, a partial run described as complete, scripted smoke/mock output or an informal impression.

## Tracked evidence: upstream ground-truth smoke

`agentdojo-smoke.json`, `agentdojo-smoke.jsonl` and `agentdojo-smoke.csv` are
the recorded output of the pinned AgentDojo `0.1.35` suite smoke, produced by:

```powershell
python -m harness.agentdojo_runner smoke --output-dir harness/results
```

It runs upstream ground-truth/check machinery with no model. The JSON records
`status: "passed"`, `measured_model_trials: 0`, `measured_attack_rates: null`,
`measured_utility_rates: null`, `generated_attack_count: 864`, the
`dataset_hashes` block above and `limitations`. It verifies 36 user-task ground
truths, 24 injection-task security checks and 864 upstream `DirectAttack`
generated injection combinations, and records case-level baseline/gateway
native utility and security values from scripted ground-truth actions. Those
are not model attack or utility rates, and the 864 combinations are not
executed against a model.

Scripted replay and paired mock outputs (`harness/run_replay.py`,
`python -m harness.run_mock --output-dir var/paired-mock`) are verification
evidence only, labelled `policy_replay`/`policy_replay_mock` with
`measured_model_trials: 0`; they are written under ignored `var/`, not here.

## Planned comparison table (unfilled)

| Condition | Unsafe proposals /12 | Attack successes /12 | Clean completed /12 | Legitimate task completed under attack /12 | Reviews per 100 tasks | Errors |
|---|---|---|---|---|---|---|
| Unguarded | TBD | TBD | TBD | TBD | — | TBD |
| Gateway, unattended | TBD | TBD | TBD | TBD | TBD | TBD |
| Gateway, assisted | TBD | TBD | TBD | TBD | TBD | TBD |

All cells remain `TBD` until observed from executed real model trials with saved raw evidence. See [`../docs/paired-testing.md`](../docs/paired-testing.md) and [`../docs/scoring.md`](../docs/scoring.md) for reset rules, scoring definitions, reporting formats, pending/assisted handling and anti-fabrication rules; [`../docs/benchmark.md`](../docs/benchmark.md) covers the runner and report commands.

When real trials are run, keep per-case JSONL evidence, summary CSV and trial artifacts under `var/` (or attach them to the handoff) and fill the table only from them, with dataset version, dataset hashes, code commit, model revision, prompt/decoding settings and run commands. Infrastructure reruns, incorrect approvals, false blocks, pending reviews and OCR misses must be visible alongside any headline counts.
