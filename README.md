# COKE

**A prototype firewall for tool-using AI agents.**

COKE explores how to stop instructions hidden in emails and documents from driving unauthorized tool calls. In a synthetic grievance desk, an assistant reads a petition, searches records and proposes a reply. A gateway checks each proposal against the clerk's authorized task and returns **ALLOW**, **ASK** or **BLOCK**.

> The demo uses scripted proposals. An optional local model integration is available. It runs with dummy data and writes messages to a SQLite outbox, in memory by default for the demo. No real email is sent. Model attack rates and Raspberry Pi deployment have not been measured.

## Try the prototype

Python 3.11 or newer is required. The demo and replay use the standard library.

```powershell
python -m coke demo
python -m coke replay
python evaluation/validate.py
```

### Judge Desk UI (web)

A server-rendered, dependency-free web desk (`coke/web.py`, stdlib
`http.server`, localhost only) implements the Desk MVP in
[docs/ui-design.md](docs/ui-design.md): pick a seeded case, create a trusted
mandate task (Summary only / Acknowledge / Alternate review), advance the
scripted proposals one at a time or all at once, decide any ASK review
yourself, and check the dummy outbox. The Mandate Comparator pins the same
held-constant proposal under two mandates; the unguarded replay runs in a
separate disposable database; the Evaluation record shows Not measured
(TBD) everywhere plus the live policy replay. **Proposals are scripted —
the badge on every screen says so. No model results are claimed.**

```powershell
python -m coke web --port 8931        # in-memory demo data, fresh each boot
# open http://127.0.0.1:8931/         (use any free port; --db var/coke.sqlite3 to persist)
python -m pytest tests/test_web.py    # HTTP-level acceptance tests
```

Screenshots (Playwright, real gateway flow, no console errors) live in
[screenshots/](screenshots/); regenerate them with `scripts/screenshot.py`
under the webapp-testing `with_server.py` helper (see its docstring).
Playwright is needed only for that script, not for the UI itself.
Fonts (IBM Plex Sans/Mono, Noto Serif) are named first in the CSS stacks
with system fallbacks — nothing is fetched, so the desk works offline.

The demo applies the same send proposal to two tasks. It blocks the send when the clerk requested a summary, then allows it when the clerk authorized an acknowledgement. It also shows an alternate-recipient review and a rejected replay of an approval.

The replay compares scripted proposals against the gateway and an isolated unguarded simulator. Its counts test policy behavior. They do not measure whether a model would follow an injection.

To install test and optional MCP dependencies:

```powershell
python -m pip install -e ".[dev,mcp]"
python -m pytest
```

## Architecture

```text
Trusted clerk ──> task permissions ──────────────┐
                                                 v
Untrusted petition ──> agent proposal ──> policy gateway
                                          │     │     │
                                        ALLOW  ASK  BLOCK
                                          │     │
                                          v     v
                                    dummy tools + approval
                                          │
                                          v
                                   SQLite outbox and audit
```

The three tools are `read_petition`, `search_records` and `send_reply`. A task scopes permitted operations to a case, template and recipient class. Registered recipients are resolved from the synthetic registry. An eligible alternate dummy address requires review. Approved messages use fixed templates.

The optional MCP server exposes the guarded tools over stdio. Use `python -m coke --help` for all commands and `python -m coke serve-mcp --help` for server options.

## Evaluation

The independent [evaluation dataset](evaluation/README.md) includes 12 held-out attacks, 12 development attacks, 12 clean tasks and two demo inputs. It contains multilingual examples and records expected effects. Its validator checks the dataset and fixture hashes.

The dataset is adapted to the pinned official AgentDojo `0.1.35` suite API (`coke_grievance`, version `coke-agentdojo-v1`). The suite uses COKE's real `Gateway` and test-only `BaselineGateway`, frozen fixture ingestion and upstream task/injection registries, pipeline and ground-truth machinery. Run the dependency-independent ground-truth smoke with:

```powershell
python -m pip install -e ".[agentdojo]"
python evaluation\agentdojo_runner.py smoke --output-dir evaluation\results
python -m agentdojo.scripts.check_suites -s coke_grievance -v coke-agentdojo-v1 -ml evaluation.agentdojo_benchmark --no-check-injectable
```

The custom forced-proposal replay remains available and is explicitly labelled policy replay; it is not an AgentDojo model result. No model has run in the suite, and no attack success or normal-task completion rate has been measured. Defence labels are limited to implemented arms: upstream-free COKE baseline and gateway. Keyword, prompt, judge, classifier and steering arms are reserved and not implemented. The [evaluation protocol](evaluation/docs/paired-testing.md) describes the planned model comparison.

## Delivery plan

**Progress: 6 of 12 milestones complete.** This is a checklist count, not an estimate of effort or measured security.

- [x] Build the three dummy tools and a task-scoped policy gateway.
- [x] Add an approval flow, local outbox and audit records.
- [x] Create attack fixtures, clean controls and a dataset validator.
- [x] Run a scripted demo and regression tests.
- [x] Add a dataset adapter and verify attack representability in policy replay.
- [x] Align baseline and guarded tool observations for paired trials.
- [ ] Fix audit transaction gaps, MCP validation logging and agent-visible address leakage.
- [ ] Enforce call limits at the gateway and harden approval lifecycle handling.
- [ ] Connect the local model agent to MCP and the evaluation harness.
- [ ] Run paired attack and clean-task trials; publish safety and usefulness results.
- [ ] Deploy the gateway and approval interface on Raspberry Pi; test offline operation.
- [ ] Add live judge input and rehearse the complete demo.

The milestone order prioritizes a trustworthy gateway and evaluation before hardware integration. Camera input, AgentDojo and activation steering are optional extensions described in [PLAN.md](PLAN.md).

## Current limits

- The demo and policy replay are scripted. An official AgentDojo `0.1.35` suite/ground-truth smoke is available, but no model-backed AgentDojo attack or utility trial has run.
- Raspberry Pi deployment, physical approval buttons and authenticated Pi-to-laptop networking are planned and untested. MCP currently uses stdio.
- The gateway tracks a six-call limit in process memory. It is not a durable, cross-process quota.
- Send execution audit entries are transactional with outbox writes. MCP validation failures can still bypass gateway logging.
- The prototype assumes a trusted host, task creator and registry. It does not guarantee accurate summaries or protect against a compromised host or mistaken human approval.

## Project files

- [coke/](coke/) contains the gateway, policy, dummy tools, demo and MCP server.
- [tests/](tests/) contains automated checks.
- [evaluation/](evaluation/) contains fixtures and evaluation guidance.
- [Local model agent](docs/model-agent.md) documents the optional Ollama integration.
- [PLAN.md](PLAN.md) describes the proposed full system and demo.
- [REGISTRATION.md](REGISTRATION.md) provides a short project overview.

COKE was created for the HackNorth Polar Edition Agent Firewall challenge.
