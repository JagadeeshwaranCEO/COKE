# Benchmark evidence audit

The summary in [validated-results.md](validated-results.md) transcribes the
updated report supplied by the project owner. The supplied report identifies
the benchmark machine as a 20-core CPU with one RTX PRO 6000 Blackwell 96GB GPU.

## Files in this branch

`benchmarks/evidence/local-ollama-rtxpro6000/` contains two 24-trial JSONL
files: baseline and gateway. Their metadata labels them `model_trial`, records
the Ollama backend, model, seed, dataset hashes and source commit. The available
files do not reproduce the corresponding headline values in the updated report
and do not include raw trials for the other six arms. They are retained as
separate run artifacts, not represented as the source or verification of the
eight-arm summary.

The summary report does not include raw trial files, per-arm denominators or
decoding details. Consequently, this checkout cannot independently verify or
recompute every table cell. The values are reported as supplied; treat them as
owner-reported until matching per-arm artifacts and provenance are added.

## Repository checks

Run these checks from the repository root:

```powershell
python harness/validate.py
python -m pytest -q
```

These validate the frozen fixture dataset and code. They do not verify the
owner-reported benchmark table.
