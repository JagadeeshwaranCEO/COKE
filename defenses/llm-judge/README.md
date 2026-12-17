# LLM judge

Status: planned. No measured model results or validated deployment claims.

## Component

A separate, explicitly selected and versioned judge model. The agent model remains unchanged. Judge availability and cost must be measured.

## Agent and AgentDojo flow

AgentDojo observation → agent proposes action → judge reviews trusted task, untrusted context and proposed action → allow, block or review → simulated tool.

## Implementation and evaluation

Use structured output, record model, prompt, latency, cost, failures and decision. Predefine timeout handling. Compare unattended and human-assisted results separately.

Use the shared protocol in [defense benchmark architecture](../../docs/defense-benchmark-architecture.md). Preserve real AgentDojo scoring, isolated dummy tools, matched scenarios and explicit denominators. Record the exact configuration and all errors. Standard AgentDojo suite results and custom COKE suite results must be reported separately.
