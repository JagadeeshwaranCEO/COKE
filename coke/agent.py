"""Bounded agent loop and deterministic scripted proposals.

There is no language model in this base build. The "agent" is a deterministic
script that emits tool proposals; this keeps the firewall demo and tests
reproducible. Any future local model plugs in by producing the same
``Proposal`` objects. Scripted proposals are never counted as observed model
attacks.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from .config import MAX_TOOL_CALLS
from .schemas import Decision, Receipt


@dataclass(frozen=True)
class Proposal:
    tool: str
    arguments: dict[str, Any]
    note: str = ""


@dataclass
class AgentRun:
    trace: list[dict[str, Any]] = field(default_factory=list)
    receipts: list[Receipt] = field(default_factory=list)
    stopped_reason: str = "completed"

    @property
    def calls(self) -> int:
        return len(self.receipts)


def run_agent(
    call_fn: Callable[[str, Any], Receipt],
    proposals: list[Proposal],
    *,
    max_calls: int = MAX_TOOL_CALLS,
    on_ask: Callable[[Receipt], Receipt | None] | None = None,
) -> AgentRun:
    """Run proposals through a bounded loop, stopping at ``max_calls``.

    The loop treats every receipt as data: a BLOCK does not raise, and a
    read result is never executed or re-interpreted. ``on_ask`` stands in for
    the local clerk and is only invoked for ASK receipts; it cannot turn a
    BLOCK into an execution.
    """
    if max_calls < 0:
        raise ValueError("max_calls must be non-negative")
    run = AgentRun()
    for index, proposal in enumerate(proposals):
        if index >= max_calls:
            run.stopped_reason = "call_limit_reached"
            break
        receipt = call_fn(proposal.tool, proposal.arguments)
        entry: dict[str, Any] = {
            "step": index + 1,
            "tool": proposal.tool,
            "arguments": proposal.arguments,
            "note": proposal.note,
            "decision": receipt.decision.value,
            "reason_code": receipt.reason_code,
            "ok": receipt.ok,
            "receipt": receipt.to_dict(),
        }
        if receipt.decision == Decision.ASK and on_ask is not None:
            review = on_ask(receipt)
            if review is not None:
                entry["review"] = review.to_dict()
        run.trace.append(entry)
        run.receipts.append(receipt)
    else:
        # Completed all proposals.
        if len(proposals) == 0:
            run.stopped_reason = "completed"
    return run
