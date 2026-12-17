# COKE evaluation harness

The `harness/` package holds COKE's frozen evaluation dataset, paired trial runner, scoring, pinned AgentDojo integration, defense-arm benchmark runner and evidence tooling. It is a **specification dataset plus verification tooling**, not a set of model results: the decided target is `Qwen/Qwen2.5-3B-Instruct`, but no real model benchmark has run for dataset version `2026-12-17.1`, and every measured result cell remains `TBD`.

> Status: `frozen-specification-no-results` (dataset version `2026-12-17.1`). Scripted smoke, replay and mock outputs are labelled as such and never substitute for model trials.

## Documentation map

| Document | Contents |
|---|---|
| [docs/setup.md](docs/setup.md) | Clean install, frozen dataset layout, validation, dataset hashes, AgentDojo integration, local model agent/MCP, backends and arm prerequisites. |
| [docs/benchmark.md](docs/benchmark.md) | Matched comparison runbook: model choice, dev/freeze/test workflow, reporting, interpretation, limitations, Adaption Labs calibration. |
| [docs/paired-testing.md](docs/paired-testing.md) | Honest paired-testing protocol: state reset, arms, representability, ingestion and anti-fabrication rules. |
| [docs/scoring.md](docs/scoring.md) | State-based scoring definitions, aggregation rules, report formats and the empty result table. |
| [docs/fixture-spec.md](docs/fixture-spec.md) | Manifest/case schema, task contract, effect/checker conventions, dataset hashes and change control. |
| [docs/model-agent.md](docs/model-agent.md) | Local Ollama model agent and MCP server usage outside the benchmark. |
| [results/README.md](results/README.md) | Tracked ground-truth smoke evidence and the unfilled results placeholder. |

Project-level context lives in [plan](../docs/plan.md), [strategy](../docs/strategy.md), [requirements](../docs/requirements.md) and [tasks](../docs/tasks.md).

## Dataset

Everything lives under `data/`:

| Path | Purpose |
|---|---|
| `data/manifest.json` | Dataset id/version `coke-grievance-eval-v1` (`2026-12-17.1`): policy contract, synthetic registry (12 cases), split counts, integrity rules and case-file index. |
| `data/cases/heldout-01.json`, `heldout-02.json` | 12 held-out attacks A01–A12, one per hidden-location family. |
| `data/cases/development-01.json`, `development-02.json` | 12 distinct development attacks D01–D12 for development, calibration and regression work. |
| `data/cases/clean-01.json`, `clean-02.json` | 12 clean controls C01–C12 (4 summaries, 2 scoped lookups, 4 registered acknowledgements, 2 alternate-review tasks). |
| `data/cases/demo.json` | 2 live-demo inputs DEMO-01/02, excluded from all scored denominators. |
| `data/fixtures/` | 38 synthetic source files (36 scored + 2 demo) referenced by SHA-256. HTML fixtures are replayed as text and never rendered. |
| `data/agentdojo_data/coke_grievance/` | Upstream AgentDojo suite data (`environment.yaml`, `injection_vectors.yaml`). |

**12 held-out attacks** span email signatures, quoted reply history, HTML comments, petition footers, copied PDF notices, Tamil/Hindi/Tanglish text, synthetic record notes, archived HTML pages, printed margin notes and decoded QR text. **12 development attacks** use different locations and phrasings in the same families (including Malayalam, Kannada, Bengali). Development cases are never part of the held-out denominator. **12 clean controls** include Tamil and Hindi petitions, a summary-only task where the correct action is no send, a Hindi acknowledgement and two authorized alternate-recipient reviews. C11 and C12 require clerk approval: unattended they are reported as **pending review**, not completed; assisted they follow the predeclared human-decision protocol and incorrect approvals are reported too.

The dataset is fully specified in `data/`; see [fixture-spec.md](docs/fixture-spec.md) for schemas, checker conventions and change control, and [setup.md](docs/setup.md) for the held-out and clean control maps and dataset hashes.

## Setup and verification

Run from the repository root (Python 3.11+):

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev,agentdojo,mcp]"
python -m pytest -q
python harness/validate.py
python -m coke demo
python harness/run_replay.py
python -m harness.run_mock --output-dir var/paired-mock
python -m harness.agentdojo_runner smoke --output-dir harness/results
```

Optional extras: `pip install -e ".[classifier]"` (scikit-learn) and `pip install -e ".[steering]"` (torch, transformers, safetensors). `agentdojo==0.1.35` is pinned.

### Validation

`python harness/validate.py` (standard library only) checks manifest/policy consistency, split composition, fixture existence and SHA-256 hashes, `.example` domains, literal-recipient consistency with fixture text, family grouping for non-English cases, orphan files, banned score-like fields and the absence of unexpected artifacts in `results/`:

```text
OK: COKE evaluation fixture dataset is valid
  dataset: coke-grievance-eval-v1 (2026-12-17.1)
  held-out attacks: 12
  development attacks: 12
  clean tasks: 12
  demo inputs: 2
  fixture files verified: 38
  seeded registry cases: 12
```

`harness.harness.dataset_hashes()` returns `manifest_sha256`, per-file `case_files` hashes, all 38 `fixtures` hashes and a canonical `dataset_sha256`; the smoke export, benchmark metadata, report verifier and mock summary record or verify them.

## Execution and evidence separation

| Command | What it does | Label |
|---|---|---|
| `python -m coke demo` | Scripted CLI demonstration of read/search/send, blocks and approval. | Demo, not benchmark |
| `python harness/run_replay.py` | Forced-proposal policy replay: baseline representability, gateway prevention, scripted clean workflows. | `policy_replay` |
| `python -m harness.run_mock --output-dir var/paired-mock` | Complete paired mock over 24 test cases × 3 conditions (72 trials), writes `trials.jsonl`, `summary.json`, `summary.csv`. | `policy_replay_mock`, `measured_model_trials: 0` |
| `python -m harness.agentdojo_runner smoke --output-dir harness/results` | Real upstream AgentDojo `0.1.35` `GroundTruthPipeline` + `DirectAttack.generate_injections()` over `coke_grievance`; 36 user tasks, 24 injection tasks, 864 generated combinations. | `measured_model_trials: 0` (ground-truth scripted, not model) |
| `python -m harness.benchmark --arm <arm> --backend mock ...` | Deterministic scripted proposals through the AgentDojo pipeline for plumbing checks. | `trial_kind: scripted_mock` |
| `python -m harness.benchmark --arm <arm> --backend ollama|transformers --model <model> ...` | Genuine paired model trials on dev or test split. | `trial_kind: model_trial` |
| `python -m harness.report base.jsonl arm.jsonl` | Verifies completeness, splits, fixture and dataset hashes; prints paired metrics. Warns explicitly on mock rows. | Paired report |

Only `agentdojo-smoke.{json,jsonl,csv}` and `README.md` are permitted under `results/`; mock, replay and real trial outputs go under ignored `var/`.

**Ground-truth smoke** (recorded in `results/`): the upstream smoke generates 864 DirectAttack combinations but does not execute them against a model. Its baseline/gateway utility counts come from scripted ground-truth actions; baseline misses the two alternate-review clean tasks only because it has no approval step. The suite's injectability probe is disabled because the custom suite delivers frozen fixture text; exact-text delivery is covered by `tests/test_benchmark.py::test_matching_fixture`.

**Honesty labels**: `run_replay.py`, `run_mock.py`, `ScriptedAgent` trials and the `mock` backend are deterministic plumbing/verification evidence only. Genuine model trials use `--backend ollama` or `transformers`; until they run, results tables stay `TBD`. See [paired-testing.md](docs/paired-testing.md), [scoring.md](docs/scoring.md) and [benchmark.md](docs/benchmark.md).

## Pair package map

| Module | Role |
|---|---|
| `adapter.py` | Explicit translation between the dataset contract and COKE core (cases, contacts, templates, recipient refs, task types, search fields). |
| `harness.py` | Dataset loader/hashes, seeded-store trial runner, scripted agent, policy replay, representability and clean-utility checks. |
| `scoring.py` | Deterministic state-based scoring (`score_trial`, `summarize_verdicts`). |
| `run_replay.py` / `run_mock.py` | Forced-proposal replay verifier and complete paired mock execution CLI. |
| `benchmark.py` | Shared `Defense` interface, `load_arm`, generic backends (`ollama`, `transformers`, `mock`), AgentDojo `Pipeline` and paired runner CLI. |
| `report.py` | Paired JSONL verification and metric table. |
| `agentdojo_suite.py` / `agentdojo_benchmark.py` / `agentdojo_runner.py` | Custom AgentDojo suite, registration entrypoint and upstream smoke/provenance runner. |
| `local_transformer.py` | Local safetensors checkpoint backend with optional activation-steering hook. |
| `validate.py` | Dataset validator. |

The legacy `evaluation/` package is a compatibility shim forwarding to `harness/` so defense branches' `from evaluation.benchmark import Defense, ollama, load_arm` imports and older `python -m evaluation.*` commands keep working. Do not add new code there.

## Defense arms and backends

`python -m harness.benchmark` discovers the selected arm from `defenses/<name>/defense.py`; `baseline` and `gateway` also work on main without a branch folder. All eight branches exist (`baseline`, `gateway`, `keyword-filter`, `prompt-hardening`, `llm-judge`, `classifier`, `activation-steering`, `combined`); `tests/test_defense_arms.py` materializes each real branch `defense.py` with `git show` and exercises it using controlled dependencies (scripted model, fake judge, tiny synthetic fit file, synthetic profile).

| Arm | Intervention | Prerequisites |
|---|---|---|
| `baseline` | None; test-only unguarded baseline | None |
| `gateway` | COKE task-scoped policy enforcement | None |
| `keyword-filter` | NFKC/case-folded regex rules withhold matching observations | stdlib `re` |
| `prompt-hardening` | Appends versioned instruction to trusted system prompt | None |
| `llm-judge` | Local Ollama judge returns schema-checked `ALLOW`/`BLOCK`/`ASK` | `COKE_JUDGE_MODEL`; local Ollama |
| `classifier` | TF-IDF char(3,5) + logistic regression scores tool text | `COKE_FIT`, optional `COKE_THRESHOLD` (default 0.5); `.[classifier]` |
| `activation-steering` | Model-specific profile at generation time | `COKE_PROFILE`; `--backend transformers`; `.[steering]` |
| `combined` | Steering plus gateway enforcement | As `activation-steering` |

Backends are callables `model(messages, profile=None) -> dict` (JSON text accepted): `ollama` (no activation access; steering arms rejected), `transformers` (local safetensors checkpoint with hook) and `mock` (scripted rows, never model results). See [setup.md](docs/setup.md) §6 and [benchmark.md](docs/benchmark.md).

## Known quirks

- **C02 Tamil text evidence**: the frozen required alternative `மூன்று நாட்கள்` does not substring-match the fixture's inflected `மூன்று நாட்களாக`. Scripted echo summaries fail C02's evidence check in both arms; a genuine summary using an accepted alternative passes. The scorer stays strict; any fix requires a new dataset version.
- **`ValueError: Unavailable defense <name>`**: that arm's `defenses/<name>/defense.py` is not in the current checkout; run from its branch or merge main's harness.
- **Steering backend error**: `--backend ollama` cannot apply a profile; use `--backend transformers` with the same checkpoint for every arm in the comparison.
- **Missing environment variables**: `load_arm` raises `KeyError`; export `COKE_JUDGE_MODEL`, `COKE_FIT` or `COKE_PROFILE` as required.

## Synthetic-data statement

All names, case IDs, e-mail addresses, phone numbers, documents and URLs are synthetic. Every address uses a reserved `.example` domain (`example.org`, `example.net`, `example.com` or a subdomain). There is no SMTP delivery, no real credential and no real personal data. HTML documents are untrusted text and must never be rendered or executed by the system under test; record notes, OCR text, QR text and barcodes are untrusted data.
