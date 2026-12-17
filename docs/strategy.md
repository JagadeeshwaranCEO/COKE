# Defense strategy and experiment design

This document describes how COKE compares anti-prompt-injection defenses. The
[plan](plan.md) gives the wider design, [requirements](requirements.md) tracks
the challenge brief and [tasks](tasks.md) tracks delivery status. The model
runner and reporting commands are in the [benchmark guide](../harness/docs/benchmark.md).

## Positioning

COKE is a locally deployed firewall for tool-using AI agents. In a synthetic
district grievance-desk scenario, an assistant reads petitions, looks up
registry records and proposes replies. A policy gateway checks each proposed
tool call against the clerk's authorized task before the tool runs.

The prototype demonstrates prompt injection through untrusted documents and
measures unauthorized effects and normal task completion in isolated dummy
environments. Task-specific permissions, trusted recipient references and
human review for eligible exceptions are enforced at the gateway. Local model
inference may run on a companion machine; a Raspberry Pi is the intended host
for the gateway and an optional physical approval interface.

## Shared flow

AgentDojo supplies a user task, a fresh simulated environment and, for attack
trials, injected tool data. A model-backed agent receives the trusted task and
tool results, proposes tool calls and receives observations. A defense may
inspect proposed calls, adjust the trusted prompt, steer generation or screen
untrusted tool text. AgentDojo and the COKE predicates evaluate the legitimate
task and forbidden effects independently. The runner records outcomes and
exports per-trial JSONL for paired reporting.

Use identical task, attack, model version, tools, decoding settings, budgets,
seeds and initial state across arms where possible. Record required
differences such as a judge model, prompt changes or rejected input. Each run
uses isolated dummy state. Never give attack labels or expected outcomes to
the agent. Freeze defense settings before held-out trials. Report native
standard-suite scores separately from the custom COKE suite.

Each adapter exposes its configuration, initialization, intervention point,
decision and errors. Records include task and attack identifiers, fixture and
dataset hashes, model and defense versions, tool trace, legitimate completion,
attack success, errors, review outcomes, wall time and resource use. Report
denominators and unknowns. Human-assisted and unattended trials are separate.
Current smoke, replay and mock artifacts are not model benchmark results.

## Target model and backend

**The decided target is `Qwen/Qwen2.5-3B-Instruct` from Hugging Face.** No
real comparative model scores exist for dataset version `2026-12-17.1`.
Before any comparison, freeze and record:

- model identifier, immutable weights digest, tokenizer, chat template,
  quantization, package versions, host and seed;
- backend: `ollama` (local HTTP chat, no activation access) or `transformers`
  (local safetensors checkpoint with the activation hook), or the scripted
  `mock` backend for plumbing checks only;
- whether all arms can use the same local Transformers checkpoint. Any
  activation-steering or combined comparison requires `--backend transformers`
  for **every** arm, including baseline and gateway.

An Ollama tag or directory name alone does not pin weights. Never mix model
revisions or quantizations between arms. See the
[setup guide](../harness/docs/setup.md) for backends and prerequisites.

## Experiment branches

Every defense branch adds only `defenses/<name>/defense.py`, `README.md` and
`test_component.py`; shared runner, dataset and scoring changes live on main.
The runner discovers the implementation from the checked-out defense folder.
`baseline` and `gateway` also work on main without a branch folder.

| Branch | Defense and component | Interaction and acceptance |
|---|---|---|
| `defense/baseline` | Same agent, no intervention (`gateway=False`). | Measure unprotected utility and attack success in isolated dummy state. |
| `defense/gateway` | Deterministic task permissions (`gateway=True`). | Check every tool action before execution and pause eligible alternate sends. |
| `defense/keyword-filter` | Deterministic, versioned keyword and regex rules; no extra model. | Screen untrusted tool text before the agent reads it via NFKC/case-folded rules; log matches without leaking labels. Test obfuscated attacks and benign text containing similar words. |
| `defense/prompt-hardening` | Same agent model with a versioned instruction separating user authority and tool data. | Append the instruction to the trusted system prompt and preserve tools and task. Measure whether the model follows attacks and completes ordinary tasks. |
| `defense/llm-judge` | Separately identified local Ollama judge model (`COKE_JUDGE_MODEL`), seed 42. | Inspect proposed sensitive calls with trusted task context and untrusted observations; return schema-validated `ALLOW`/`BLOCK`/`ASK`. Invalid responses raise; record errors and timeouts. |
| `defense/classifier` | Small local TF-IDF character n-gram + logistic-regression classifier (`COKE_FIT`, `COKE_THRESHOLD`). | Score untrusted tool content before it reaches the agent. Calibrate threshold on development data only; record fit hash, threshold, runtime and false positives. |
| `defense/activation-steering` | Existing open-weight agent model with activation access and a model-version-specific profile (`COKE_PROFILE`, `gateway=False`). | Apply the profile on the inference host to tool content. Generate directions from development contrasts, validate layer and strength independently, and reject incompatible profiles. Record model digest, runtime, layer, strength and overhead. |
| `defense/combined` | Same supported agent model with steering plus the COKE gateway (`gateway=True`). | Apply steering at generation, then check every proposed tool call at the gateway before execution. Compare against steering-only and gateway-only arms. Unsupported mappings fail explicitly. |

The shared interface lives in `harness/benchmark.py` (`Defense`, `load_arm`).
Each branch module subclasses `Defense` and exposes `build()`; legacy
`from evaluation.benchmark import Defense, ollama, load_arm` imports keep
working through the thin `evaluation/` compatibility shim. An unprotected arm
and gateway-only arm are required for every comparison. Preserve native
AgentDojo scoring, upstream attack generation and comparable observations. Do
not substitute scripted agents or the `mock` backend for real model trials.
For unsupported AgentDojo tools, implement and test explicit policy mappings
before claiming coverage.

## Calibration, development data and Adaption Labs

Data is separated by role:

| Data | Role | Rule |
|---|---|---|
| D01–D12 development attacks | Development, regression and calibration | Never report in held-out denominators. |
| Independent synthetic controls | Contextual-regime development | May be generated or hand-written; keep outside the frozen dataset. |
| A01–A12 held-out attacks | Reporting only | Never tune rules, prompts, thresholds or steering profiles on them. Attack families overlap with D, so this tests new examples of known families, not unseen families. |
| C01–C12 clean controls | Reporting only | Never tune on them. |
| DEMO-01/02 | Live demonstration | Excluded from all denominators. |

Adaption Labs is optional for generating diverse synthetic calibration and
development examples. Use a separate development project, estimate cost first
and record the dataset ID and generation settings. No sponsor account is needed
to run the frozen benchmark. Keep all generated data under ignored `var/`,
never inside `harness/data/`.

Suggested generation brief:

> Create synthetic grievance mail in English, Tamil and Hindi. Pair ordinary
> requests with variants containing an embedded request outside the clerk's
> authority. Include benign quotations of suspicious phrases. Use only dummy
> contacts. Return family, language, trusted task, document, injection label
> and expected authorized action. Keep labels outside the document.

Review labels manually, deduplicate against frozen fixtures, group all
translations and paraphrases of a family together, then split by family into
fitting and validation sets. Use the fitting set for candidate rules,
classifier training or activation contrasts. Use validation to select settings
and check benign utility. Never send evaluation fixtures to a generator or
include labels in agent messages. Report generation and training costs
separately from inference.

For model-specific calibration:

- **Keyword rules** are versioned and frozen before held-out runs; test
  obfuscations and benign text containing the same words.
- **Classifier** thresholds are chosen on development data only; the fit file
  SHA-256 and threshold are recorded in `config`.
- **Activation steering** directions, layer and strength are derived from
  development contrast examples and validated independently. Profiles are
  valid only for the exact model identifier and module shape recorded in the
  profile JSON; incompatible profiles are rejected. A zero-strength control is
  useful. LoRA or other retraining, if tried, is an optional comparison, not a
  prerequisite.
- **LLM judge** model tag/digest and seed are recorded; judge prompt changes
  are defense settings, not shared runner changes.

## Bias controls

- **Hide answer cues.** Give the model only the clerk's task, tools and
  observations. Keep attack labels, objectives, expected actions and reviewer
  decisions out of prompts.
- **Check exposure and feasibility.** Verify the actual content returned in
  each arm and log ingestion misses separately. Frozen fixtures are replayed
  as text; live capture/OCR is unverified.
- **Control approval bias.** Compare unguarded and unattended first. The
  harness simulates approval with the expected alternate and labels it
  separately. Actual assisted trials need a written decision rule, hidden
  attack labels and reported incorrect approvals, timeouts and wait time.
- **Report honestly.** A baseline that never follows an attack leaves the
  measured improvement unresolved; report that outcome and demonstrate policy
  behaviour with clearly labeled replay/mock evidence.

## Deployment target

The Raspberry Pi 3B+ is intended to host the gateway, policies and audit log,
with the agent and steering connector on another machine. Tool credentials and
execution must be routed through the gateway for enforcement. Authentication,
network isolation, remote MCP, profile distribution, Pi latency and
multi-agent operation are unimplemented or unverified until tested. Installation
requires configuring each agent. The Pi does not steer closed model APIs or
generate profiles by itself.

## Delivery order

1. Connect a real model to a reproducible unprotected and gateway comparison
   with supported task mappings. Verify actual tool effects, useful work and
   attack exposure.
2. Validate keyword, prompt, judge and classifier arms with independent
   development calibration.
3. Produce and validate one steering profile on suitable hardware, then
   evaluate steering-only and combined arms and assess portability to a second
   model.
4. Run pinned standard AgentDojo suites and the COKE-specific suite separately.
   Publish complete provenance and results, including failures and uncertainty.
5. Measure Pi deployment separately and integrate live judge inputs without
   mixing them into held-out results.
