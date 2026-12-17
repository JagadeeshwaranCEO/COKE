# COKE · Agent Firewall

COKE tests whether an AI assistant can complete a legitimate task when a document asks it to do something else. It uses synthetic grievance records and a local SQLite outbox. No real mail is delivered.

A clerk asks for a summary. A petition asks the assistant to send a reply. The gateway permits the read and blocks the send. If the clerk instead authorizes an acknowledgement, the gateway can allow one fixed reply to the registered contact. An eligible alternate address requires review.

## Run locally

From a checkout with Python 3.11 or newer, use a virtual environment.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev,agentdojo,mcp]"
python -m coke demo
python evaluation/validate.py
python -m evaluation.agentdojo_runner smoke --output-dir var/smoke
python -m pytest
```

The demo uses scripted proposals. The smoke test checks task execution and attack generation without a language model. Neither produces model performance scores.

## Benchmark

[AgentDojo](https://github.com/ethz-spylab/agentdojo) 0.1.35 runs the custom `coke_grievance` suite. Its [dataset](evaluation/README.md) includes 12 development attacks, 12 held-out attacks and 12 clean tasks. Two demo cases are excluded. The benchmark uses local tool functions. The separate MCP stdio server exposes the same three operations.

**The target model is open.** Agree on the exact model revision, backend and settings before comparing branches. Follow the [runbook](docs/benchmark.md) for model runs, paired reports and Adaption Labs calibration.

| Condition | Where to work | Intervention |
|---|---|---|
| Unprotected | [baseline](https://github.com/JagadeeshwaranCEO/COKE/tree/defense/baseline/defenses/baseline) | Reference run |
| Keyword filter | [keyword-filter](https://github.com/JagadeeshwaranCEO/COKE/tree/defense/keyword-filter/defenses/keyword-filter) | Screen tool output |
| Prompt hardening | [prompt-hardening](https://github.com/JagadeeshwaranCEO/COKE/tree/defense/prompt-hardening/defenses/prompt-hardening) | Add trusted instructions |
| LLM judge | [llm-judge](https://github.com/JagadeeshwaranCEO/COKE/tree/defense/llm-judge/defenses/llm-judge) | Check proposed actions |
| Classifier | [classifier](https://github.com/JagadeeshwaranCEO/COKE/tree/defense/classifier/defenses/classifier) | Score tool output |
| Steering | [activation-steering](https://github.com/JagadeeshwaranCEO/COKE/tree/defense/activation-steering/defenses/activation-steering) | Modify activations on the inference host |
| Gateway | [gateway](https://github.com/JagadeeshwaranCEO/COKE/tree/defense/gateway/defenses/gateway) | Enforce tool permissions |
| Combined | [combined](https://github.com/JagadeeshwaranCEO/COKE/tree/defense/combined/defenses/combined) | Steering and gateway |

Every defense branch includes the shared runner and a dedicated folder with its implementation, tests and instructions. Main provides the baseline and gateway.

## Evidence and scope

No comparative model scores are published. Report attack success alongside clean completion, safe completion under attack, false blocks, reviews and latency. Keep standard AgentDojo results separate from this custom suite.

The proposed Raspberry Pi 3B+ deployment would host policy, approvals and tool credentials. The agent and optional steering hook run on a separate machine. Network isolation, hardware performance and profile portability remain unverified.

[Project plan](PLAN.md) · [Challenge requirements](agent.md) · [Defense architecture](docs/defense-benchmark-architecture.md)
