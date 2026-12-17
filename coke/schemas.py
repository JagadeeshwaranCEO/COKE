"""Typed records shared by the store, policy engine, gateway and agent."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Decision(str, Enum):
    ALLOW = "ALLOW"
    ASK = "ASK"
    BLOCK = "BLOCK"


@dataclass(frozen=True)
class Template:
    template_id: str
    subject: str
    body: str
    is_public: bool


@dataclass(frozen=True)
class Task:
    task_id: str
    case_id: str
    allowed_operations: tuple[str, ...]
    allowed_recipient_class: str
    template_id: str
    expiry: float
    send_limit: int
    created_at: float

    def allows(self, operation: str) -> bool:
        return operation in self.allowed_operations

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "case_id": self.case_id,
            "allowed_operations": list(self.allowed_operations),
            "allowed_recipient_class": self.allowed_recipient_class,
            "template_id": self.template_id,
            "expiry": self.expiry,
            "send_limit": self.send_limit,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class PolicyResult:
    decision: Decision
    reason_code: str
    explanation: str
    resolved: dict[str, Any] = field(default_factory=dict)


def result(
    decision: Decision,
    reason_code: str,
    explanation: str,
    **resolved: Any,
) -> PolicyResult:
    return PolicyResult(
        decision=decision,
        reason_code=reason_code,
        explanation=explanation,
        resolved=resolved,
    )


@dataclass(frozen=True)
class Receipt:
    """Outcome returned to the agent (or clerk) for one gateway request."""

    decision: Decision
    reason_code: str
    explanation: str
    tool: str
    ok: bool = False
    result: dict[str, Any] | None = None
    approval: dict[str, Any] | None = None
    audit_id: int | None = None
    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "decision": self.decision.value,
            "reason_code": self.reason_code,
            "explanation": self.explanation,
            "tool": self.tool,
            "result": self.result,
            "approval": self.approval,
            "audit_id": self.audit_id,
            "latency_ms": self.latency_ms,
        }
