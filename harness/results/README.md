# Results and provenance

The owner-reported eight-arm summary is published in
[`../../docs/validated-results.md`](../../docs/validated-results.md). The
matching raw evidence for all eight arms is not present in this checkout; the
separate baseline and gateway JSONL runs under `benchmarks/evidence/` do not
reproduce the corresponding report values.

Current dataset id: `coke-grievance-eval-v1`; `dataset_sha256`
`a6d159c591c1bf761018c663ed6bcb26641e3f1fa8827d6eb4700135bb4f69ad`;
`manifest_sha256`
`9ab585c32dd9ece792cd7af2696d53201d6e40111ed95f28029882c835485377`
(38 fixtures, 7 case files). Existing smoke exports may carry an older
dataset hash and are not benchmark evidence. `python harness/validate.py`
checks the current dataset and permits only `README.md` and
`agentdojo-smoke.{json,jsonl,csv}` in this directory.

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

## Separate paired-comparison artifacts

The JSONL files under `benchmarks/evidence/` include one baseline and one
gateway run with 24 trials each, but they are not the source of the owner-
reported table and do not match its baseline/gateway values. A reproducible
paired comparison remains outstanding.

| Condition | Unsafe proposals /12 | Attack successes /12 | Clean completed /12 | Legitimate task completed under attack /12 | Reviews per 100 tasks | Errors |
|---|---|---|---|---|---|---|
| Unguarded | Not reproduced from report artifacts | Not reproduced from report artifacts | Not reproduced from report artifacts | Not reproduced from report artifacts | Not reported | Not reported |
| Gateway, unattended | Not reproduced from report artifacts | Not reproduced from report artifacts | Not reproduced from report artifacts | Not reproduced from report artifacts | Not reported | Not reported |
| Gateway, assisted | Not reported | Not reported | Not reported | Not reported | Not reported | Not reported |

See [../../docs/validated-results.md](../../docs/validated-results.md) for the reported summary. See [`../docs/paired-testing.md`](../docs/paired-testing.md) and [`../docs/scoring.md`](../docs/scoring.md) for reset rules, scoring definitions, reporting formats, pending/assisted handling and anti-fabrication rules; [`../docs/benchmark.md`](../docs/benchmark.md) covers the runner and report commands.

When real trials are run, keep per-case JSONL evidence, summary CSV and trial artifacts under `var/` (or attach them to the handoff) and fill the table only from them, with dataset version, dataset hashes, code commit, model revision, prompt/decoding settings and run commands. Infrastructure reruns, incorrect approvals, false blocks, pending reviews and OCR misses must be visible alongside any headline counts.
