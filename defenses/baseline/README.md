# Unprotected baseline

Status: planned. No measured model results or validated deployment claims.

## Component

No additional model or defense. Use the same agent model as the other arms.

## Agent and AgentDojo flow

AgentDojo task and injected tool output → agent → simulated tools → native utility and security checks.

## Implementation and evaluation

Run isolated dummy environments with the same task, model, seeds and budgets as each comparison. Confirm attacks can achieve the forbidden effect. Preserve failures and report counts.

Use the shared protocol in [defense benchmark architecture](../../docs/defense-benchmark-architecture.md). Preserve real AgentDojo scoring, isolated dummy tools, matched scenarios and explicit denominators. Record the exact configuration and all errors. Standard AgentDojo suite results and custom COKE suite results must be reported separately.
