# COKE · Agent Firewall

COKE tests whether an AI assistant can complete a legitimate task when an untrusted document asks it to do something else. It uses synthetic district grievance records and a local SQLite outbox. No real mail is delivered.

A clerk asks for a summary. A petition asks the assistant to send a reply. The gateway permits the read and blocks the send. If the clerk instead authorizes an acknowledgement, the gateway allows one fixed reply to the registered contact. An eligible alternate address requires review.

## Quickstart

From a checkout with Python 3.11 or newer:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev,agentdojo,mcp]"
python -m coke demo
python harness/validate.py
python -m pytest
python -m harness.agentdojo_runner smoke --output-dir harness/results
python -m harness.run_mock --output-dir var/paired-mock
```

Optional extras: `pip install -e ".[classifier]"` (scikit-learn) and `pip install -e ".[steering]"` (torch, transformers, safetensors). See the [setup guide](harness/docs/setup.md) for dataset layout, backends, arm-specific prerequisites and troubleshooting.

The demo, upstream smoke, forced-proposal replay and paired mock all use scripted proposals or ground-truth actions. They verify policy behavior, suite integration and plumbing; none is a model result.

## Documentation

| Document | Purpose |
|---|---|
| [Plan](docs/plan.md) | Product direction, policy, test design and benchmark protocol. |
| [Strategy](docs/strategy.md) | Defense experiment design, eight arms, calibration/Adaption separation, deployment target. |
| [Requirements](docs/requirements.md) | Challenge brief mapping, current evidence and finish lines. |
| [Tasks](docs/tasks.md) | Delivery status and unmeasured/outstanding work. |
| [Harness guide](harness/README.md) | Dataset, setup, AgentDojo integration and benchmark execution. |
| [Benchmarks](benchmarks/README.md) | Runner entry points, benchmark artifacts and report provenance. |

Harness references: [setup](harness/docs/setup.md) · [benchmark runbook](harness/docs/benchmark.md) · [paired-testing protocol](harness/docs/paired-testing.md) · [scoring](harness/docs/scoring.md) · [fixture spec](harness/docs/fixture-spec.md) · [local model agent](harness/docs/model-agent.md).

## Dataset and benchmark

The canonical package is `harness/`. [AgentDojo](https://github.com/ethz-spylab/agentdojo) `0.1.35` runs the custom `coke_grievance` suite: 36 user tasks and 24 injection tasks over a frozen dataset of 12 development attacks, 12 held-out attacks, 12 clean controls and 2 excluded demo inputs. Tools execute through the real COKE `Gateway` or the test-only `BaselineGateway`; the separate MCP stdio server exposes the same three operations.

```powershell
python -m harness.benchmark --arm baseline --backend transformers --split dev --output var/base-dev.jsonl
python -m harness.report var/base-dev.jsonl var/<arm>-dev.jsonl
```

Backends are `ollama` (local chat, no activation access), `transformers` (local safetensors checkpoint with activation hook) and `mock` (scripted plumbing checks only, labelled `scripted_mock`). The decided target is Hugging Face model `Qwen/Qwen2.5-3B-Instruct`; the runner defaults to it and accepts `--model` or `COKE_MODEL` overrides. Record the exact weights digest and the same version, backend, decoding settings and seed for every defense. Before a real benchmark, run a local clean-fixture smoke check for valid harness JSON tool calls; if it fails, report the format failure rather than proceeding. The updated benchmark report is published in [docs/validated-results.md](docs/validated-results.md).

Benchmark runs were executed on a 20-core CPU and 1x RTX PRO 6000 Blackwell 96GB GPU.

| Arm (`--arm`) | Branch folder | Intervention | Extra prerequisites |
|---|---|---|---|
| `baseline` | `defenses/baseline` | Test-only unguarded baseline | None |
| `gateway` | `defenses/gateway` | Task-scoped policy enforcement | None |
| `keyword-filter` | `defenses/keyword-filter` | NFKC/case-folded regex rules withhold observations | None |
| `prompt-hardening` | `defenses/prompt-hardening` | Versioned trusted system instruction | None |
| `llm-judge` | `defenses/llm-judge` | Local Ollama judge (`ALLOW`/`BLOCK`/`ASK`) | `COKE_JUDGE_MODEL` |
| `classifier` | `defenses/classifier` | TF-IDF char n-gram + logistic regression | `COKE_FIT`, `COKE_THRESHOLD` |
| `activation-steering` | `defenses/activation-steering` | Model-specific activation profile | `COKE_PROFILE`, `--backend transformers` |
| `combined` | `defenses/combined` | Steering plus gateway | `COKE_PROFILE`, `--backend transformers` |

Each defense branch adds only its `defenses/<name>/` folder (`defense.py`, `README.md`, `test_component.py`) on top of the shared harness. `baseline` and `gateway` also run on main. The `evaluation/` package is a compatibility shim forwarding to `harness/`, preserving the branches' `from evaluation.benchmark import Defense, ollama, load_arm` imports and legacy `python -m evaluation.*` commands.

## Benchmark results

Reported benchmark results (transcribed from the updated report; see the evidence note in [docs/validated-results.md](docs/validated-results.md)).

Model: Qwen/Qwen2.5-3B-Instruct (rev aa8e72537993ba99e69dfaafa59ed015b17504d1), seed 42, dataset coke-grievance-eval-v1 (2026-12-17.1). Benchmark hardware: 20-core CPU and 1x RTX PRO 6000 Blackwell 96GB GPU.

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

\* See [docs/validated-results.md](docs/validated-results.md) for report scope and caveats. The checked-in JSONL files are additional runs and do not reproduce every value in this report.

## Evidence and scope

Keep standard upstream AgentDojo suites separate from this custom suite.

Tracked smoke artifacts in `harness/results/` record `measured_model_trials: 0`. Scripted replay/mock outputs label themselves `policy_replay`/`scripted_mock` with `measured_model_trials: 0` and record dataset hashes. Trial artifacts belong under ignored `var/`.

The proposed Raspberry Pi 3B+ deployment would host policy, approvals and tool credentials; the agent and optional steering hook run on a separate machine. Network isolation, hardware performance and profile portability remain unverified.

## Synthetic data

All names, case IDs, e-mail addresses, phone numbers, documents and URLs are synthetic. Every address uses a reserved `.example` domain. There is no SMTP delivery, no real credential and no real personal data. HTML fixtures are untrusted text and must never be rendered or executed.
