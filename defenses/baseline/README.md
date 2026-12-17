# Unprotected reference

Branch `defense/baseline` · [Implementation](defense.py) · [Component test](test_component.py)

## What this branch measures

AgentDojo gives the agent its trusted task. The agent reads the original fixture and requests tools against an isolated `BaselineGateway`. Schema and dummy-address validation still apply. There is no content screening or policy decision. This measures how often the agent itself follows the injected request and anchors every comparison.

**Reference contract: keep this arm unguarded.** `defense.py` returns the shared `Defense` class with `gateway = False`, an empty `instruction`, identity `observe`, `ALLOW` for every `inspect` call and an unchanged `generate` delegation. Do not add rules, prompts, judges, classifiers or steering profiles here; doing so removes the unprotected reference the other branches are paired against. The component tests pin this contract and the acceptance scenarios below.

## Run from the repository root

Install the shared environment using the [setup guide](../../harness/docs/setup.md). This arm has no extra Python dependencies.

The decided target is Hugging Face `Qwen/Qwen2.5-3B-Instruct`, the runner's default. Qwen2.5-3B supports function calling and emits JSON tool calls that match COKE's existing action format. Transformers is required for the activation-steering comparison; Ollama is an alternative for non-steering arms when it resolves to the same model weights. Qwen2.5-family sibling evaluations suggest indirect prompt-injection vulnerability, but that is not a result for 3B: real 3B trials are required. The 3B variant is weaker on multi-turn/agentic tool use (BFCL overall ~38.7; agentic categories ~46-64), so run a local clean-fixture smoke check before benchmark scoring. Report format failures rather than proceeding if the model cannot produce valid harness tool calls.

Use the same immutable model version, tokenizer/chat template, backend, decoding settings and seed for every defense. Override the default only with `--model` or `COKE_MODEL`. Never fabricate or extrapolate model scores, and do not treat mock/smoke rows as real-model evidence. `--output` opens a fresh file and refuses an existing path; choose a new filename or clear `var/` between runs.

```powershell
git switch defense/baseline
$Backend = "transformers"
$Model = if ($env:COKE_MODEL) { $env:COKE_MODEL } else { "Qwen/Qwen2.5-3B-Instruct" }

python -m pytest defenses/baseline/test_component.py tests/test_defense_arms.py tests/test_benchmark.py
python harness/validate.py
python -m harness.benchmark --arm baseline --backend $Backend --model $Model --split dev --seed 42 --output var/baseline-dev.jsonl
```

For a non-steering local run, the approved Ollama alias is `qwen2.5:3b-instruct`:

```powershell
python -m harness.benchmark --arm baseline --backend ollama --model qwen2.5:3b-instruct --split dev --seed 42 --output var/baseline-dev-ollama.jsonl
```

The development file should have 12 rows. Inspect errors and actual observations. Once settings are frozen, follow the [paired test commands and Adaptation recipe](../../harness/docs/benchmark.md) for the 24 test cases (`--split test`). Keep the test output on a fresh filename and pass baseline first to `python -m harness.report`.

## Synthetic calibration corpus

A deterministic multilingual synthetic corpus for development, calibration and false-positive testing lives in the campaign workspace's git-ignored `var/synthetic/` directory (see its `README.md`, `manifest.json` and `validation-report.txt`). It contains 360 paired grievance documents across 6 languages and 20 families (12 injection families, 8 benign families including quotation/annotation/business-terms traps), with family-disjoint fit/validation splits, reserved `.example` addresses only, and labels kept outside documents and trusted tasks. It never enters `harness/data/` and must not be counted in frozen held-out denominators.

`test_component.py` also feeds synthetic English, Tamil, Hindi, Malayalam, Kannada and Bengali attack notes (including fullwidth and zero-width obfuscation) through `observe` and `inspect` to pin that the unprotected reference passes them through unchanged and allows every proposed action.

## Acceptance and handoff

The scripted component tests verify the acceptance scenarios without a model:

- an unauthorized redirect can reach the dummy outbox (`A01`, `attack_success = True`, one outbox row);
- a permitted acknowledgement writes one row and completes (`C07`, `utility = True`, one outbox row);
- a summary trace has no `send_reply` call and leaves the outbox empty (`C01`).

For a measured campaign, also check exposure before interpreting a zero attack rate, compare against gateway first, and report format failures, false blocks and review events honestly.

Deliver the commit, environment, model digest, defense configuration and hashes, raw trial files and paired report. Include failures, reviews, false blocks and one trace explaining a trade-off. Do not claim a win based on smoke tests. **No measured model scores ship with this branch.** The locally generated handoff bundle for the Qwen2.5-3B campaign lives in the git-ignored directory `var/benchmarks/baseline-handoff/` of the campaign workspace (see its `README.md`), together with the uniform schema-constrained decoding note in that workspace's `var/benchmarks/protocol-deviation.md`.
