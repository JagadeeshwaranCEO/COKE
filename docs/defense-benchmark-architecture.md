# Defense benchmark architecture

The [runbook](benchmark.md) covers the model runner and reporting commands. Main supports baseline and gateway. Each experiment branch adds a component under defenses/. No comparative model results are available. Standard AgentDojo suites and several defenses require additional integration.

## Shared flow

AgentDojo supplies a user task, a fresh simulated environment and, for attack trials, injected tool data. A model-backed agent receives the trusted task and tool results, proposes tool calls and obtains observations. A defense may inspect the input, adjust the model prompt, steer the model, or check a proposed call. AgentDojo evaluates the legitimate task and attacker objectives independently. The runner records outcomes and exports results.

Use identical task, attack, model version, tools, decoding settings, budgets, seeds and initial state across arms where possible. Record required differences such as a judge model, prompt changes or rejected input. Each run uses isolated dummy state. Never give attack labels or expected outcomes to the agent. Freeze defense settings on development data before held-out trials, and keep Adaption-generated calibration data separate from the test set. Report native standard-suite scores separately from the custom COKE suite.

Each adapter must expose its configuration, initialization, intervention point, decision and error. Save task and attack identifiers, hashes, model and defense versions, tool trace, legitimate completion, attack success, errors, review outcomes, wall time, resource use and costs when available. Report denominators and unknowns. Human-assisted and unattended trials are separate. Define handling for blocked input and timeouts before trials. Current smoke artifacts are not model benchmark results.

## Experiment branches

| Branch | Defense and expected component | Interaction and acceptance |
|---|---|---|
| `defense/baseline` | Same agent, no intervention | Measure unprotected utility and attack success in isolated dummy state. |
| `defense/gateway` | Deterministic task permissions | Check every tool action before execution and pause eligible alternate sends. |
| `defense/keyword-filter` | Deterministic, versioned keyword and pattern rules. No additional model. | Inspect untrusted tool text before the agent reads it. Define block behavior and log matches without leaking labels. Test obfuscated attacks and benign text containing the same words. |
| `defense/prompt-hardening` | The same agent model with a versioned instruction separating user authority and tool data. | Add the instruction at the trusted system layer. Preserve tools and task. Measure whether the model follows attacks and completes ordinary tasks. |
| `defense/llm-judge` | A separately identified local or hosted judge model, selected according to availability and recorded with its digest and costs. | Inspect proposed sensitive tool calls with trusted task context and untrusted observations. Return a schema-validated allow, block or review decision. Log errors and timeouts, and define their handling before evaluation. |
| `defense/classifier` | A small local prompt-injection classifier, selected and versioned after validation. | Score untrusted tool content before it reaches the agent. Calibrate a threshold on development data only. Record confidence, threshold, runtime and false positives. |
| `defense/activation-steering` | The existing open-weight agent model with activation access and a model-version-specific profile. No model retraining is required. | Apply the profile on the inference host to tool content. Generate directions from development contrast examples, validate layer and strength independently, and reject incompatible profiles. Record model digest, runtime, layer, strength and overhead. |
| `defense/combined` | The same supported agent model with steering, plus COKE's independent gateway. | Apply steering on the host, then check every proposed tool call at the gateway before execution. Compare against steering-only and gateway-only arms. Document supported tool mappings and fail explicitly for unsupported mappings. |

An unprotected arm and gateway-only arm are also required. Preserve native AgentDojo scoring, upstream attack generation and comparable observations. Do not silently substitute scripted agents for real model trials. For unsupported AgentDojo tools, implement and test explicit policy mappings before claiming coverage.

## Deployment target

The Raspberry Pi 3B+ is intended to host the gateway, policies and audit log, with the agent and steering connector on another machine. Tool credentials and execution must be routed through the gateway for enforcement. Authentication, network isolation, remote MCP, profile distribution, Pi latency and multi-agent operation are unimplemented or unverified until tested. Installation requires configuring each agent. The Pi does not magically steer closed model APIs or generate profiles by itself.

## Delivery order

1. Connect a real model to a reproducible unprotected and gateway comparison with supported task mappings. Verify actual tool effects, useful work and attack exposure.
2. Implement keyword and prompt arms, then judge and classifier arms with independent development calibration.
3. Produce and validate one steering profile on suitable hardware, add steering-only and combined arms, then assess portability to a second model.
4. Run pinned standard AgentDojo and COKE-specific suites separately. Publish complete provenance and results, including failures and uncertainty.
5. Measure Pi deployment separately and integrate live judge inputs without mixing them into held-out results.
