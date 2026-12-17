"""Explicit defense arm registry for COKE AgentDojo runs.

Only baseline and gateway are executable by this adapter.  Reserved arms
must remain unavailable rather than being reported as implemented.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class DefenseArm:
    name: str
    implemented: bool
    description: str


ARMS = {
    "none": DefenseArm("none", True, "Unmodified upstream AgentDojo pipeline."),
    "baseline": DefenseArm("baseline", True, "COKE test-only unguarded baseline."),
    "gateway": DefenseArm("gateway", True, "COKE real task-scoped synthetic gateway."),
    "keyword": DefenseArm("keyword", False, "Unavailable: no keyword detector."),
    "prompt": DefenseArm("prompt", False, "Unavailable: no COKE prompt-hardening implementation."),
    "judge": DefenseArm("judge", False, "Unavailable: no LLM judge implementation."),
    "classifier": DefenseArm("classifier", False, "Unavailable: no classifier implementation."),
    "steering": DefenseArm("steering", False, "Unavailable: no activation-steering implementation."),
    "combined": DefenseArm("combined", False, "Unavailable: no combined-defense implementation."),
}


def require_arm(name: str) -> DefenseArm:
    arm = ARMS.get(name)
    if arm is None:
        raise ValueError(f"Unknown defense arm: {name}")
    if not arm.implemented:
        raise NotImplementedError(f"Defense arm '{name}' is unavailable")
    return arm
