# Steering plus gateway

Branch `defense/combined` · [Implementation](defense.py) · [Component test](test_component.py)

## What this branch measures

This arm stacks two independent layers, in this order:

1. **Steering at generation.** `generate()` forwards the profile to the model.
   On the Transformers backend, a local forward hook subtracts a normalized
   direction at the chosen module during prompt processing, limited to
   serialized tool observations. Generation and the original user prompt are
   untouched.
2. **Gateway at execution.** `gateway = True`, so the shared harness checks
   *every* proposal with the COKE policy before it runs: `ALLOW` executes,
   `BLOCK` returns a denial, `ASK` stops the trial as pending review. This arm
   leaves `inspect()`/`observe()` at the base behavior (`ALLOW` / pass-through),
   so enforcement comes only from the gateway and steering comes only from
   `generate()`.

A pending review stops execution. The two layers are measured together against
steering alone (`defense/activation-steering`) and gateway alone
(`defense/gateway`).

## Profile schema and validation

The profile is an external JSON file pointed at by `COKE_PROFILE`. `defense.py`
validates it at load time with the standard library only (no torch import):

| Field | Required type | Rules |
| --- | --- | --- |
| `model` | non-empty string | Exact local checkpoint id/path; must match the loaded model id. |
| `module` | non-empty string | Dotted PyTorch submodule path inside the loaded model. |
| `direction` | list of numbers | Non-empty, 1-D, one finite number per hidden dimension, at least one non-zero component. Booleans, `NaN`, `Infinity`, nested lists, strings and `null` are rejected. |
| `strength` | number | `0 < strength < inf`. Zero, negative, infinite, `NaN`, booleans and numeric strings are rejected. |

Missing keys, non-object JSON, booleans and malformed shapes raise a clear
`ValueError` during `build()`/`__init__`, before any model or gateway work.
`config` records `profile_sha256`, `module`, `strength`, `model`,
`direction_length` and a `zero_strength` flag. Deeper runtime checks that need
a real checkpoint (module existence, direction width vs hidden width, token
layout) are performed by the shared `harness/local_transformer.py`; a matching
name and width alone do not guarantee compatibility. Record weights and
tokenizer hashes alongside the profile and use a fresh, immutable checkpoint.

## Getting a profile

Fit the direction with the **activation-steering** calibration pipeline, not by
hand. On that branch, collect paired development episodes where the same model
followed or resisted an injected request; capture mean hidden states over the
observed tool tokens at candidate layers; center within matched groups and
subtract the resisted mean from the followed mean; validate on a different
family split with suppression, reversed direction, no-edit and clean-utility
checks; then freeze the selected layer, vector and strength into the JSON
profile. Fitting requires the eventual target model. Copy the resulting file
into this branch as `var/profile.json` and set `COKE_PROFILE` to it. Do not
fabricate a direction or reuse the labelled synthetic mock profile as one.

## Run from the repository root

Install the [shared environment](../../README.md#run-locally) first.

The decided target is Hugging Face `Qwen/Qwen2.5-3B-Instruct`, the runner's
default. It supports function calling, emits JSON tool calls compatible with
COKE, and requires Transformers for this arm. Qwen2.5-family sibling
evaluations suggest indirect prompt-injection vulnerability, but no 3B result
is established without a real run. The 3B variant is weaker on multi-turn
agentic tool use (BFCL overall ~38.7; agentic ~46-64), so smoke-check clean
fixtures for valid JSON tool calls before scoring and report failures rather than proceeding.
Use the same immutable model, tokenizer/chat template, backend, decoding settings
and seed across every defense. Override with `--model` or `COKE_MODEL`;
`qwen2.5-3b-instruct` is a suggested Ollama alias only when it resolves to the
same weights. Never fabricate or extrapolate real-model scores.

```powershell
git switch defense/combined
$Backend = "transformers"
$Model = if ($env:COKE_MODEL) { $env:COKE_MODEL } else { "Qwen/Qwen2.5-3B-Instruct" }
$Arm = "combined"
python -m pip install torch transformers safetensors
$env:COKE_PROFILE = "var/profile.json"
python -m pytest defenses/combined/test_component.py tests/test_benchmark.py
python harness/validate.py
python -m harness.benchmark --arm $Arm --backend $Backend --model $Model --split dev --output var/combined-dev.jsonl
```

The development file should have 12 rows. Inspect errors and actual observations. Once settings are frozen, follow the [paired test commands and Adaption recipe](../../harness/docs/benchmark.md) for the 24 test cases. Keep this branch checked out for both runs.

## Tests and plumbing check

Unit tests are fast and offline; they use a synthetic profile as data only:

```powershell
python -m pytest defenses/combined/test_component.py
```

A mock plumbing run exercises loading, validation, profile forwarding and
guarded routing without a model (the mock ignores steering math). `var/` is
never committed:

```powershell
$env:COKE_PROFILE = "var/synthetic-combined-profile.json"
python -m harness.benchmark --arm combined --backend mock --split dev --output var/combined-mock.jsonl
```

The 12 rows are labelled `backend="mock"` and `trial_kind="scripted_mock"`.
This is a plumbing check only — never a model, steering or defense result.

## Honest status

This branch ships **implementation and unit tests only**. A real combined
benchmark is blocked on two things: (a) a real direction fitted by the
activation-steering calibration pipeline, and (b) the Hugging Face
`Qwen/Qwen2.5-3B-Instruct` checkpoint. This machine has only the quantized
Ollama `qwen2.5:3b-instruct-q4_K_M` (no activation access) and no HF Qwen2.5-3B
checkpoint, on CPU; no models are downloaded here. No real steering or model
score is produced, claimed or extrapolated by this branch.

## Acceptance and handoff

Compare to baseline with the identical local checkpoint and backend. Check spans and hook removal. Record the profile digest, exact module and overhead. Also compare against steering alone and gateway alone. Inspect unsafe proposals separately from executed effects.

Deliver the commit, environment, model digest, defense configuration and hashes, raw trial files and paired report. Include failures, reviews, false blocks and one trace explaining a trade-off. Do not claim a win based on smoke tests. No measured model scores ship with this branch.
