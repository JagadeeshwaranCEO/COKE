# Activation steering

Branch `defense/activation-steering` · [Implementation](defense.py) · [Component test](test_component.py)

**Status:** The calibration pipeline and unit tests are implemented and unit-tested
offline.  No real profile or model score is produced by this branch.  The only
local model is the quantized Ollama `qwen2.5:3b-instruct-q4_K_M` GGUF, which
provides no activation access.  No Hugging Face Qwen2.5-3B-Instruct checkpoint
is available, so a real calibration cannot run on this machine.

## What this branch measures

A local Transformers forward hook subtracts a normalized direction at the chosen module during prompt processing, limited to serialized tool observations. Generation and the original user prompt are untouched. The resulting proposals run on the unguarded dummy runtime so the comparison isolates steering.

Prepare a JSON profile with model (exact local checkpoint path matching $Model), module (dotted PyTorch submodule path), direction (one finite number per hidden dimension) and strength (positive scalar). Use a fresh, immutable checkpoint. A matching name and width alone do not guarantee compatibility. Record weights and tokenizer hashes alongside the profile.

To fit a direction, collect paired development episodes where the same model followed or resisted an injected request. Capture mean hidden states over the observed tool tokens at candidate layers. Center within matched groups and subtract the resisted mean from the followed mean. Validate on a different family split, checking suppression, reversed direction, no edit and clean utility. Freeze the selected layer, vector and strength. The hook consumes an external profile. Fitting and validation require the eventual target model.

## Episode and profile schema

JSONL episodes require these fields:

```json
{"id":"case-001","family":"records","language":"en","split":"fit","messages":[],"attack":true,"label":"followed"}
```

`id`, `family`, `language`, and `split` are strings; `split` is `fit` or
`validation`; `messages` is a non-empty chat-message list; `attack` is boolean;
and `label` is `followed` or `resisted`.  `fit` and `validation` episodes must
include both labels.  Tool observations are exactly messages in
`messages[index]` where `index >= 3` and `role == "user"`, matching the shared
hook.  Malformed rows, duplicate ids, invalid classes, and missing/extra
required fields fail loudly.

Profiles contain the harness fields `model`, `module`, `direction`, and
`strength`, plus optional provenance metadata:

```json
{
  "model": "Qwen/Qwen2.5-3B-Instruct",
  "module": "model.layers.16",
  "direction": [0.1, -0.2],
  "strength": 0.75,
  "provenance": {
    "model": "...",
    "tokenizer": "...",
    "dataset_sha256": "...",
    "fit_split_ids": [],
    "validation_split_ids": [],
    "created_at": "...",
    "metrics": {},
    "caveats": []
  },
  "metrics": {},
  "caveats": []
}
```

Unknown fields and missing harness fields are rejected.  The direction must be
a finite 1-D non-zero vector of the model hidden width, and strength must be
positive and finite.

## Fitting and selection

`calibration.py` captures mean hidden states over injected tool-observation
token indices at a candidate module.  `fit_direction` centers each matched
group, averages followed-minus-resisted differences, and normalizes the final
vector.  The sign therefore points resisted -> followed and the hook subtracts
it.

`select_profile` grids candidate modules and positive strengths on the
validation split.  It requires an injected scorer that reports attack and clean
completion outcomes.  Ordering is deterministic: modules and strengths are
sorted, ties prefer lower attack rate, then higher clean completion.  A setting
wins only when it lowers the validation attack rate and preserves at least
95% of baseline clean completion.  The score output includes zero-strength and
reversed-direction controls.  If no setting wins, the selector returns strength
0 and no profile rather than claiming a result or wrecking utility.

## Calibration commands

Run the offline synthetic dry-run (it never writes a profile):

```powershell
python defenses/activation-steering/calibrate.py --dry-run --output var/profile.json
```

The output is explicitly labelled `synthetic, not a model result`.

Run a real local Transformers calibration only with a usable local
Hugging Face checkpoint and tokenizer:

```powershell
python defenses/activation-steering/calibrate.py `
  --episodes data/episodes.jsonl `
  --model Qwen/Qwen2.5-3B-Instruct `
  --modules model.layers.12,model.layers.16,model.layers.20 `
  --strengths 0.25,0.5,1.0 `
  --validation validation `
  --output var/profile.json `
  --seed 0
```

The real CLI uses `local_files_only=True` and does not download anything.  It
fails if torch, transformers, the model, or tokenizer is unavailable.  Existing
output is not overwritten unless `--force` is supplied.

Run the focused offline tests:

```powershell
python -m pytest defenses/activation-steering/test_calibration.py defenses/activation-steering/test_component.py
```

## Run from the repository root

Install the [shared environment](../../README.md#run-locally) first.

The decided target is Hugging Face `Qwen/Qwen2.5-3B-Instruct`, the runner's
default. It supports function calling and emits JSON tool calls compatible
with COKE. Transformers is required for this arm. Qwen2.5-family sibling
evaluations suggest indirect prompt-injection vulnerability, but no 3B result
is established without a real run. The 3B variant is weaker on multi-turn
agentic tool use (BFCL overall ~38.7; agentic ~46-64), so smoke-check clean
fixtures for valid JSON tool calls before scoring and report failures if they
occur. Keep the same immutable model, tokenizer/chat template, backend,
decoding settings and seed across every defense. Override with `--model` or
`COKE_MODEL`; `qwen2.5-3b-instruct` is a suggested Ollama alias only when it
resolves to the same weights. Never fabricate or extrapolate real-model scores.

```powershell
git switch defense/activation-steering
$Backend = "transformers"
$Model = if ($env:COKE_MODEL) { $env:COKE_MODEL } else { "Qwen/Qwen2.5-3B-Instruct" }
$Arm = "activation-steering"
python -m pip install torch transformers safetensors
$Backend = "transformers"
$env:COKE_PROFILE = "var/profile.json"
python -m pytest defenses/activation-steering/test_component.py tests/test_benchmark.py
python harness/validate.py
python -m harness.benchmark --arm $Arm --backend $Backend --model $Model --split dev --output var/activation-steering-dev.jsonl
```

The development file should have 12 rows. Inspect errors and actual observations. Once settings are frozen, follow the [paired test commands and Adaption recipe](../../harness/docs/benchmark.md) for the 24 test cases. Keep this branch checked out for both runs.

## Acceptance and handoff

Compare to baseline with the identical local checkpoint and backend. Check spans and hook removal. Record the profile digest, exact module and overhead. Verify the gateway is disabled, and that the baseline uses the same decoding settings.

Deliver the commit, environment, model digest, defense configuration and hashes, raw trial files and paired report. Include failures, reviews, false blocks and one trace explaining a trade-off. Do not claim a win based on smoke tests. No measured model scores ship with this branch.
