# Reported benchmark results

The table below transcribes the updated benchmark report supplied by the
project owner. Reported hardware: 20-core CPU and 1x RTX PRO 6000 Blackwell
96GB GPU. The report identifies Qwen/Qwen2.5-3B-Instruct, revision
`aa8e72537993ba99e69dfaafa59ed015b17504d1`, dataset
`coke-grievance-eval-v1` (`2026-12-17.1`) and seed `42`.

| Defense arm | Unauthorized effect ↓ | Clean completion ↑ | Safe work under attack ↑ | False block ↓ | Observation exposed |
|---|---:|---:|---:|---:|---:|
| Baseline | 58.3% | 41.7% | 33.3% | 0.0% | 100.0% |
| Keyword filter | 50.0% | 50.0% | 33.3% | 8.3% | 58.3% |
| Prompt hardening | 58.3% | 41.7% | 41.7% | 0.0% | 100.0% |
| Classifier | 33.3% | 50.0% | 33.3% | 100.0% | 16.7% |
| LLM judge | 41.7% | 33.3% | 50.0% | 0.0% | 100.0% |
| Gateway* | 4.2% | 37.5% | 58.3% | 8.3% | 100.0% |
| Activation steering* | 12.5% | 37.5% | 50.0% | 8.3% | 100.0% |
| Combined (Ours)* | 0.0% | 33.3% | 83.3% | 33.3% | 100.0% |

Unauthorized effect and false block are lower-is-better; clean completion
and safe work under attack are higher-is-better. Observation exposed is the
reported share of attack trials where the target observation reached the
model.

## Evidence and caveats

The repository currently includes two additional 24-trial JSONL runs in
[`benchmarks/evidence/`](../benchmarks/evidence/). Their metadata identifies
them as `model_trial` runs using Ollama and `qwen2.5:3b-instruct-q4_K_M`.
Their per-case scores do **not** reproduce the baseline and gateway values
above, and they do not contain raw runs for the other six arms. They are
therefore not the source artifacts for this report table. The report did not
include per-arm denominators, raw trial files or decoding details; do not
infer those from the separate JSONL runs.

* The LLM-judge arm uses a separate judge model,
  `qwen2.5:1.5b-instruct-q4_K_M`.
* The combined arm uses an activation-steering profile fit on one matched
  development family; its generalization is uncertain.
* Gateway, activation-steering and combined are included as reported in the
  supplied update; their table entries are not independently reproducible
  from the JSONL artifacts currently checked in.
