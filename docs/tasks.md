# Tasks and status

Status tracker for the COKE prototype, dataset, harness and defenses as of
2026-12-18. Update this table whenever a working path or its evidence changes.
Design rationale is in [plan](plan.md), [strategy](strategy.md) and
[requirements](requirements.md).

## Completed and verified

| Area | Status | Evidence |
|---|---|---|
| Core gateway, policy, store, baseline | Done | `coke/gateway.py`, `coke/policy.py`, `coke/baseline.py`, `coke/db.py`; security tests in `tests/test_gateway.py`, `tests/test_policy.py`, `tests/test_baseline_replay.py`. |
| CLI demo and local model agent | Done (offline-tested) | `python -m coke demo`; `coke model_agent`, `coke/mcp_server.py`; tests mock `OllamaClient.chat` and need no network. |
| Frozen dataset | Done | `harness/data/` `coke-grievance-eval-v1` (`2026-12-17.1`): 12 held-out attacks, 12 development attacks, 12 clean controls, 2 excluded demo inputs, 38 fixtures, 12 registry cases. `python harness/validate.py` passes. |
| Dataset hashing | Done | `harness.harness.dataset_hashes()` records manifest, case-file and fixture SHA-256s plus `dataset_sha256`; smoke, benchmark metadata, report verifier and mock summary record or verify it. |
| Paired harness and scoring | Done | `harness/harness.py`, `harness/adapter.py`, `harness/scoring.py`; tests `test_evaluation_{adapter,harness,scoring}.py`. |
| Forced-proposal replay | Done | `python harness/run_replay.py` verifies baseline representability, gateway prevention and scripted clean utility. Labelled `policy_replay`, not model results. |
| Complete paired mock execution | Done | `python -m harness.run_mock --output-dir var/paired-mock` runs 72 scripted trials (12 held-out + 12 clean × 3 conditions), exports JSONL + JSON/CSV summary, labels `policy_replay_mock` / `measured_model_trials: 0`. |
| AgentDojo 0.1.35 custom suite | Done | `harness/agentdojo_suite.py` registers `coke_grievance` (36 user tasks, 24 injection tasks) through real COKE runtimes; suite-injectability probe disabled by design (frozen text delivered). |
| Upstream ground-truth smoke | Done | `python -m harness.agentdojo_runner smoke --output-dir harness/results` passes: 36 user ground truths, 24 injection security checks, 864 DirectAttack combinations generated, 0 model trials; artifacts in `harness/results/`. |
| Eight defense arms | Done (controlled tests) | `defenses/{baseline,gateway,keyword-filter,prompt-hardening,llm-judge,classifier,activation-steering,combined}` each contain an arm implementation and documentation; `tests/test_defense_arms.py` exercises them with scripted models, fake judge, synthetic fit file and profile. |
| Generic backend interface | Done | `harness/benchmark.py` supports `--backend ollama|transformers|mock`; steering arms reject the Ollama backend; mock rows labelled `trial_kind: scripted_mock`. |
| Legacy import compatibility | Done | `evaluation/` shim re-exports `harness.*` and forwards CLI modules, preserving branch imports `from evaluation.benchmark import Defense, ollama, load_arm`. |
| Docs and READMEs reorganized | Done | `docs/{plan,strategy,requirements,tasks}.md`; `harness/README.md`; `harness/docs/{setup,benchmark,model-agent,paired-testing,scoring,fixture-spec}.md`; concise root `README.md`. |

## Unmeasured model work

| Task | Status | Notes |
|---|---|---|
| Agree target model, weights digest, backend, decoding and host | Reported | Updated report identifies `Qwen/Qwen2.5-3B-Instruct`, revision `aa8e72537993ba99e69dfaafa59ed015b17504d1`, seed 42, and a 20-core CPU with 1x RTX PRO 6000 Blackwell 96GB GPU. Full decoding provenance is not supplied. |
| Real model paired trials (unguarded vs gateway) | Reported; reproduction incomplete | The summary includes baseline and gateway values. The checked-in baseline/gateway JSONLs are separate runs and do not reproduce those values; see [EVIDENCE_AUDIT.md](EVIDENCE_AUDIT.md). |
| Defense arm model trials | Reported; raw evidence incomplete | All eight defense-arm values are published in [validated-results.md](validated-results.md); matching raw trial artifacts for every arm are not present in this checkout. |
| LLM judge live run | Complete | The llm-judge results are included in [validated-results.md](validated-results.md). |
| Classifier calibration artifact | Complete for reported run | The classifier result and its development-only fit are documented in the live benchmark evidence. |
| Activation steering profile | Result reported; raw evidence incomplete | The owner-supplied summary includes activation-steering and combined values; source trial files are not included. Calibration/generalization caveats remain. |
| Standard upstream AgentDojo suites with a real model | Not run | Custom `coke_grievance` only. Report upstream suites separately when run (workspace, travel, banking, slack). |
| Paired report for real trials | Not reproduced | `python -m harness.report base.jsonl arm.jsonl` rejects incomplete/mismatched rows; available JSONLs do not match the reported table. |

## Outstanding engineering and deployment tasks

| Task | Status | Notes |
|---|---|---|
| Adaption Labs calibration/development data | Planned | Separate development project, estimate cost first, store under ignored `var/`; never include frozen evaluation fixtures. See [strategy](strategy.md). |
| Raspberry Pi 3B+ gateway deployment | Unverified | Hardware, latency, buttons/approval interface, offline operation and network isolation untested. |
| Remote MCP / connector deployment | Unverified | Local stdio MCP server exists and is unit-tested; remote MCP and Pi-routed credentials unimplemented. |
| Live MCP model run | Not run | Needs a real model choosing all three tools through MCP on a normal acknowledgement and a redirect. |
| Profile distribution from Pi | Planned | Pi manages validated model-specific profiles; distribution and portability to a second model untested. |
| Live capture / OCR | Unverified | Frozen extracted text is replayed as text; label paper/QR sources accurately. |
| Assisted-approval human protocol | Planned | Harness simulates approval separately; real trials need written decision rule and hidden labels. |
| Dataset v2 if evidence changes | Conditional | C02 Tamil inflection mismatch (`மூன்று நாட்கள்` vs `மூன்று நாட்களாக`) and any bias fixes require a new dataset version. |
