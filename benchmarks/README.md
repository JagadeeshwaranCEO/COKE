# Benchmarks

This folder collects benchmark entry-point documentation and available run artifacts for the COKE defense arms. The executable implementations remain in the `harness` Python package.

## Runners

- harness/benchmark.py — main benchmark runner (python -m harness.benchmark --arm <arm> --backend <ollama|transformers|mock> --split test --output ...)
- harness/report.py — paired report (python -m harness.report base.jsonl arm.jsonl)
- harness/run_mock.py — scripted mock/plumbing run (not model evidence)
- harness/agentdojo_runner.py — AgentDojo smoke

## Evidence

- `evidence/local-ollama-rtxpro6000/` — two 24-trial Ollama model-run JSONL files, with model, seed, dataset hashes and commit recorded in each row. These are additional runs, not the source of every value in the owner-supplied summary table; see [the report and evidence caveats](../docs/validated-results.md).

The reported hardware for the updated summary is a 20-core CPU and 1x RTX PRO 6000 Blackwell 96GB GPU. See [the benchmark run instructions](runners/README.md).
