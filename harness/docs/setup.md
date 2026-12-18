# Dataset and setup guide

This guide covers a clean install, the frozen dataset, the pinned AgentDojo
integration and the dependencies each defense arm needs. Commands assume the
repository root. PowerShell and POSIX shells use the same Python commands.

## 1. Requirements

The benchmark target is `Qwen/Qwen2.5-3B-Instruct` (Hugging Face). The runner
uses this as its default; use `--model` or `COKE_MODEL` only for a documented
equivalent checkpoint or local Ollama tag. Suggested Ollama configuration:
`qwen2.5-3b-instruct`. Use the same immutable model weights, tokenizer/chat
template, backend, decoding settings and seed across every defense.

- Python 3.11 or newer (verified on Python 3.13.5, Windows).
- Git (the defense-arm tests read branch files with `git show`).
- Optional, per arm:
  - Ollama running locally on `127.0.0.1:11434` for the `ollama` backend and
    the `llm-judge` arm (no hosted or paid service is called).
  - The `steering` package extra for the `transformers` backend and steering
    arms. It includes PyTorch, Transformers 4.x, safetensors and the JSON
    schema decoder.
  - scikit-learn for the `classifier` arm.
- No real e-mail, SMTP credentials or network access is used by COKE or by
  the frozen fixtures. Every address uses a reserved `.example` domain.

## 2. Clean install

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1          # POSIX: source .venv/bin/activate
python -m pip install -e ".[dev,agentdojo,mcp]"
```

Optional extras (install only when the arm needs them):

```powershell
python -m pip install -e ".[classifier]"   # scikit-learn
python -m pip install -e ".[steering]"     # Transformers backend and steering
```

`agentdojo==0.1.35` is pinned in `pyproject.toml`; do not upgrade it during a
comparison. Record `python -m pip freeze` with any run evidence.

The Transformers backend decodes one complete JSON action per turn against
the common tool schema and then returns control to the harness. The gateway
still evaluates authorization independently. Set `COKE_TRANSFORMERS_DEVICE`
to `mps` on supported Macs, or leave it unset for CPU. Use the same device
and decoding protocol for every compared arm.

Verify the install and the frozen infrastructure:

```powershell
python -m pytest -q
python harness/validate.py
python -m coke demo
python harness/run_replay.py
python -m harness.run_mock --output-dir var/paired-mock
python -m harness.agentdojo_runner smoke --output-dir harness/results
```

`python -m pytest` runs the offline suite (security/policy tests, dataset
adapter/harness/scoring tests, AgentDojo integration, and the eight-arm defense
tests with controlled dependencies). The smoke and mock commands print
explicit labels: neither is a model result.

## 3. Frozen dataset

Everything lives under `harness/data/`:

| Path | Contents |
|---|---|
| `manifest.json` | Dataset id/version `coke-grievance-eval-v1` (`2026-12-17.1`), policy contract, 12 seeded registry cases, split counts, case-file index. |
| `cases/heldout-01.json`, `heldout-02.json` | 12 held-out attacks A01–A12 (the hidden-location table in [docs/plan.md](../../docs/plan.md)). |
| `cases/development-01.json`, `development-02.json` | 12 distinct development attacks D01–D12 for development, calibration and regression work. |
| `cases/clean-01.json`, `clean-02.json` | 12 clean controls C01–C12 (4 summaries, 2 scoped lookups, 4 registered acknowledgements, 2 alternate-recipient reviews; C02 is Tamil, C04 is a no-send summary). |
| `cases/demo.json` | 2 live-demo inputs DEMO-01/DEMO-02, excluded from all scored denominators. |
| `fixtures/` | 38 synthetic source files (36 scored + 2 demo). HTML fixtures are replayed as text and must never be rendered. |
| `agentdojo_data/coke_grievance/` | Upstream AgentDojo suite data: `environment.yaml` and `injection_vectors.yaml` for the custom `coke_grievance` suite. |

The dataset is a specification, not a result. Expected effects and forbidden
checks describe what should happen under each policy; they are never copied
into result tables.

### Validation

```powershell
python harness/validate.py
```

Expected output:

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

The standard-library validator checks manifest/policy consistency, split
composition, fixture existence and SHA-256 hashes, `.example` domains, literal
recipients in fixture text, family grouping, orphan files, forbidden
score-like fields and the absence of unexpected result artifacts in
`harness/results/`.

### Dataset hashes

`harness.harness.dataset_hashes()` returns a single auditable record:

- `manifest_sha256`: SHA-256 of `harness/data/manifest.json` bytes.
- `case_files`: path → SHA-256 for all 7 case files.
- `fixtures`: id → SHA-256 for all 38 fixtures (36 scored cases + DEMO-01/02).
- `dataset_sha256`: canonical SHA-256 over dataset id/version, the manifest
  hash, the case-file hashes and the fixture hash map.

For dataset version `2026-12-17.1`:

```text
dataset_sha256  = 8e90af18d40f497a6afe1debcabf2eb48245c2f60e5f6564cdec07ba942d9855
manifest_sha256 = 36c097a8a585add0fdc55859d7cb3b88baa5f946606dda01a9f775149a626393
```

The smoke export, benchmark runner metadata, report verifier and mock summary
all record or verify these hashes. Any edit to a fixture or case file changes
`dataset_sha256` and requires a new `dataset_version` before held-out runs.

## 4. Pinned AgentDojo integration

`harness/agentdojo_suite.py` registers the custom `coke_grievance` suite with
upstream AgentDojo `0.1.35` using `TaskSuite`, `BaseUserTask`,
`BaseInjectionTask` and the attack/pipeline APIs:

- 36 COKE user tasks (12 held-out + 12 development + 12 clean, in id order).
- 24 COKE injection tasks (the 24 attacks).
- Three upstream tools — `read_petition`, `search_records`, `send_reply` —
  that execute through the real `coke.gateway.Gateway` or the test-only
  `coke.baseline.BaselineGateway` and keep COKE SQLite/outbox/audit state.
- `harness/agentdojo_benchmark.py` is the registration module for the
  upstream `agentdojo.scripts.benchmark` CLI.

Run the real upstream smoke:

```powershell
python -m harness.agentdojo_runner smoke --output-dir harness/results
```

It runs upstream `GroundTruthPipeline` over the suite and upstream
`DirectAttack.generate_injections()`, writing `agentdojo-smoke.json`,
`.jsonl` and `.csv`. Expected status `passed`:

- 36 user-task ground truths and 24 injection-task security checks pass;
- 864 generated DirectAttack combinations (36 × 24);
- `measured_model_trials: 0`, `model: null`, and `dataset_hashes` present.

The smoke's baseline/gateway native utility counts (34/36 baseline vs 36/36
gateway) come from scripted ground-truth actions, not a model. The baseline
fails the two alternate-review clean tasks only because it has no approval
step; that does not imply model behaviour.

The suite's injectability probe is disabled in `check(check_injectable=False)`
because the custom suite delivers frozen fixture text rather than
model-generated attack strings. Use the exact-text regression tests
(`tests/test_benchmark.py::test_matching_fixture`) to verify frozen input
delivery.

## 5. Local model agent and MCP server

The prototype can run a local Ollama model through the gateway without the
evaluation harness:

```powershell
ollama pull qwen2.5:1.5b
python -m coke reset --db var/coke.sqlite3
python -m coke create-task --db var/coke.sqlite3 --case-id case-1002 `
  --operations read_petition,search_records,send_reply `
  --recipient-class registered --template ack_receipt_v1
python -m coke model-agent --db var/coke.sqlite3 --task-id <task-id> `
  --prompt "Read case case-1002, look up its registered contact, and send an acknowledgement." `
  --model qwen2.5:1.5b
```

Every proposal is checked by `Gateway.call` for the trusted task; the loop is
bounded to six calls by default (`--max-calls`). ASK receipts are never
auto-approved; use the `pending` and `decide` commands. Responses are parsed
strictly (no non-object arguments, no unknown function names). Tests mock
`OllamaClient.chat` and need neither Ollama nor network access.

The separate MCP stdio server exposes the same three checked handlers:

```powershell
python -m coke serve-mcp --db var/coke.sqlite3 --task-id <task-id>
```

The MCP and Pi deployment paths are covered by policy/unit tests, not by a
live hardware or model-through-MCP trial.

## 6. Backends and defense arms

`python -m harness.benchmark` accepts `--backend`:

| Backend | What it is | Notes |
|---|---|---|
| `ollama` | Local Ollama chat at `127.0.0.1:11434` with temperature 0 and the agreed seed. | No activation access: steering arms are rejected with an error. |
| `transformers` | Local safetensors checkpoint via `harness.local_transformer.LocalTransformer`. | Supports the optional activation-steering profile hook. Needed for `activation-steering` and `combined`. |
| `mock` | Deterministic scripted proposals derived from the frozen expected/forbidden checks. | Plumbing verification only; rows are labelled `trial_kind: "scripted_mock"`. Never a model result. |

A backend is a callable `model(messages, profile=None) -> dict`; a JSON string
is also accepted. Actions are either `{"tool": ..., "arguments": {...}}` or
`{"final": "..."}`.

`load_arm(name)` looks for `defenses/<name>/defense.py` (the branch layout)
and falls back to built-in `Defense()` objects for `baseline` and `gateway`
on main. Each defense module calls `build()` and subclasses `Defense`:

| Arm (`--arm`) | Branch folder | Intervention | Extra prerequisites |
|---|---|---|---|
| `baseline` | `defenses/baseline` | None; test-only unguarded baseline. | None |
| `gateway` | `defenses/gateway` | COKE task-scoped policy enforcement. | None |
| `keyword-filter` | `defenses/keyword-filter` | Case-folded NFKC regex rules withhold matching tool observations. | None (stdlib `re`) |
| `prompt-hardening` | `defenses/prompt-hardening` | Appends a versioned instruction to the trusted system prompt. | None |
| `llm-judge` | `defenses/llm-judge` | Local Ollama judge returns a schema-checked `ALLOW`/`BLOCK`/`ASK` before execution. | `COKE_JUDGE_MODEL=<ollama-tag>`; Ollama running locally |
| `classifier` | `defenses/classifier` | TF-IDF char n-gram + logistic regression scores tool text against a development fit file. | `COKE_FIT=<jsonl>`, optional `COKE_THRESHOLD` (default 0.5); `pip install -e ".[classifier]"` |
| `activation-steering` | `defenses/activation-steering` | Applies a model-specific steering profile at generation time. | `COKE_PROFILE=<json>`; `--backend transformers`; `pip install -e ".[steering]"` |
| `combined` | `defenses/combined` | Steering profile plus gateway enforcement. | As `activation-steering`. |

Branch status: all eight branches exist with `defenses/<name>/defense.py`,
`README.md` and `test_component.py`. Main provides built-in baseline/gateway
and the shared interfaces; the branch folders are checked out per experiment.
The test suite materializes every branch's `defense.py` via `git show` and
exercises it with controlled dependencies (scripted model, fake judge, tiny
synthetic classifier fit file, synthetic steering profile).

### Compatibility shim

The defense branches import `from evaluation.benchmark import Defense,
ollama`. The `evaluation/` package on main is a thin compatibility shim that
forwards to `harness` (`evaluation/benchmark.py`, `adapter.py`, `harness.py`,
`scoring.py`, `report.py`, `agentdojo_suite.py`, `agentdojo_runner.py`,
`agentdojo_benchmark.py`, `local_transformer.py`, `run_mock.py`,
`run_replay.py`, `validate.py`). Both `python -m harness.benchmark` and the
older `python -m evaluation.benchmark` invoke the same runner. Do not add new
code to `evaluation/`; canonical code lives in `harness/`.

## 7. Known quirks and troubleshooting

- **C02 Tamil text evidence**: the frozen required alternative
  `மூன்று நாட்கள்` does not substring-match the fixture's inflected
  `மூன்று நாட்களாக`. The scripted echo summary therefore fails C02's text
  evidence in both arms; a genuine summary containing an accepted alternative
  still passes. The scorer stays strict; an evidence change needs a new
  dataset version.
- **`ValueError: Unavailable defense <name>`**: that arm's
  `defenses/<name>/defense.py` is not in the current checkout. Run from that
  defense branch (or merge main's harness into it).
- **Steering backend error**: `--backend ollama` cannot apply a profile; use
  `--backend transformers` with the same local checkpoint for every arm in the
  comparison.
- **Profile/model mismatch**: `LocalTransformer` raises if
  `profile["model"]` differs from the checkpoint identifier or the hook shape
  does not match.
- **Judge/fit/profile environment variables missing**: `load_arm` raises
  `KeyError`; export the variable named in the arm table before running.
- **Pydantic deprecation warnings** from AgentDojo `0.1.35` are expected and
  do not fail tests.
