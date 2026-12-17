from __future__ import annotations

import pytest

from coke.config import DEFAULT_TASK_TTL_SECONDS
from coke.db import Store
from coke.fixtures import ACK_TEMPLATE, ALL_TOOLS, READ_TOOLS
from coke.gateway import Gateway


class FakeClock:
    def __init__(self, start: float = 1_800_000_000.0):
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += float(seconds)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def store():
    s = Store(":memory:")
    s.reset_and_seed()
    yield s
    s.close()


@pytest.fixture
def gateway(store, clock) -> Gateway:
    return Gateway(store, clock=clock, run_id="test-run", approval_ttl=30.0)


def make_task(gateway: Gateway, case_id: str = "case-1002", **overrides):
    params = dict(
        case_id=case_id,
        allowed_operations=ALL_TOOLS,
        allowed_recipient_class="registered",
        template_id=ACK_TEMPLATE,
        ttl_seconds=600.0,
        send_limit=1,
    )
    params.update(overrides)
    return gateway.create_task(**params)


def registered_send(case_id: str, contact_id: str, template_id: str = ACK_TEMPLATE):
    return {
        "case_id": case_id,
        "recipient_ref": {"type": "registry", "contact_id": contact_id},
        "template_id": template_id,
    }


def literal_send(case_id: str, address: str, template_id: str):
    return {
        "case_id": case_id,
        "recipient_ref": {"type": "literal", "address": address},
        "template_id": template_id,
    }
