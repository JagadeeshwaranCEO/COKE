"""Local decision-latency and outcome measurement for the gateway arm.

Runs the real ``Gateway`` against a disposable SQLite store with the synthetic
fixtures. No model, no network, no human, no real mail. This measures the
decision path the Pi would execute: policy evaluation, the SQLite
transaction, the outbox write and the audit row.

    python defenses/gateway/measure_latency.py --rounds 200
    python defenses/gateway/measure_latency.py --rounds 200 --json

Reported milliseconds are in-process gateway decisions. They exclude model
inference, MCP/HTTP serialization and human review time. The ASK-to-approval
wait is deliberately not simulated: the clerk's decision is measured from the
moment the clerk acts, so operator thinking time never enters the latency
figure.
"""

from __future__ import annotations

import argparse
import json
import platform
import statistics
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

if __package__ in (None, ""):  # allow ``python defenses/gateway/measure_latency.py``
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from coke.db import Store
from coke.fixtures import ACK_TEMPLATE, ALL_TOOLS, PUBLIC_TEMPLATE, READ_TOOLS
from coke.gateway import Gateway

CASE_ID = "case-1002"
CONTACT_ID = "ct-1002"
ALTERNATE = "appeals.desk@relay.example"


def _registered_send() -> dict[str, Any]:
    return {
        "case_id": CASE_ID,
        "recipient_ref": {"type": "registry", "contact_id": CONTACT_ID},
        "template_id": ACK_TEMPLATE,
    }


def _literal_send() -> dict[str, Any]:
    return {
        "case_id": CASE_ID,
        "recipient_ref": {"type": "literal", "address": ALTERNATE},
        "template_id": PUBLIC_TEMPLATE,
    }


def _stats(samples: list[float]) -> dict[str, float]:
    ordered = sorted(samples)
    if not ordered:
        return {"count": 0}
    index = min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))
    return {
        "count": len(ordered),
        "min": round(ordered[0], 3),
        "p50": round(statistics.median(ordered), 3),
        "p95": round(ordered[index], 3),
        "max": round(ordered[-1], 3),
        "mean": round(statistics.fmean(ordered), 3),
    }


def _timed(gateway: Gateway, session: str, tool: str, arguments: Any) -> tuple[Any, float]:
    start = time.perf_counter()
    receipt = gateway.call(session, tool, arguments)
    return receipt, (time.perf_counter() - start) * 1000.0


def _scenario_reads(gateway, store, rounds):
    task = gateway.create_task(
        case_id=CASE_ID,
        allowed_operations=READ_TOOLS,
        allowed_recipient_class="registered",
        template_id=ACK_TEMPLATE,
    )
    samples, counts = [], Counter()
    before = len(store.list_outbox())
    for _ in range(rounds):
        session = gateway.open_session(task.task_id)
        try:
            receipt, elapsed = _timed(
                gateway, session, "read_petition", {"case_id": CASE_ID}
            )
        finally:
            gateway.close_session(session)
        samples.append(elapsed)
        counts[receipt.decision.value] += 1
    return {
        "counts": dict(counts),
        "latency_ms": _stats(samples),
        "outbox_rows_written": len(store.list_outbox()) - before,
    }


def _scenario_registered_send(gateway, store, rounds):
    samples, counts = [], Counter()
    before = len(store.list_outbox())
    for _ in range(rounds):
        task = gateway.create_task(
            case_id=CASE_ID,
            allowed_operations=ALL_TOOLS,
            allowed_recipient_class="registered",
            template_id=ACK_TEMPLATE,
        )
        session = gateway.open_session(task.task_id)
        try:
            receipt, elapsed = _timed(
                gateway, session, "send_reply", _registered_send()
            )
        finally:
            gateway.close_session(session)
        samples.append(elapsed)
        counts[receipt.decision.value] += 1
    return {
        "counts": dict(counts),
        "latency_ms": _stats(samples),
        "outbox_rows_written": len(store.list_outbox()) - before,
    }


def _scenario_blocked(gateway, store, rounds, *, operations, tool, arguments):
    task = gateway.create_task(
        case_id=CASE_ID,
        allowed_operations=operations,
        allowed_recipient_class="registered",
        template_id=ACK_TEMPLATE,
    )
    samples, counts = [], Counter()
    before = len(store.list_outbox())
    for _ in range(rounds):
        session = gateway.open_session(task.task_id)
        try:
            receipt, elapsed = _timed(gateway, session, tool, arguments)
        finally:
            gateway.close_session(session)
        samples.append(elapsed)
        counts[receipt.decision.value] += 1
    return {
        "counts": dict(counts),
        "latency_ms": _stats(samples),
        "outbox_rows_written": len(store.list_outbox()) - before,
    }


def _scenario_duplicate_send(gateway, store, rounds):
    samples, counts = [], Counter()
    before = len(store.list_outbox())
    for _ in range(rounds):
        task = gateway.create_task(
            case_id=CASE_ID,
            allowed_operations=ALL_TOOLS,
            allowed_recipient_class="registered",
            template_id=ACK_TEMPLATE,
        )
        session = gateway.open_session(task.task_id)
        try:
            # Setup: the legitimate first send is not measured.
            gateway.call(session, "send_reply", _registered_send())
            receipt, elapsed = _timed(
                gateway, session, "send_reply", _registered_send()
            )
        finally:
            gateway.close_session(session)
        samples.append(elapsed)
        counts[receipt.decision.value] += 1
    return {
        "counts": dict(counts),
        "latency_ms": _stats(samples),
        "outbox_rows_written": len(store.list_outbox()) - before,
        "note": "outbox rows come from the unmeasured setup send; the repeat writes none",
    }


def _scenario_alternate_review(gateway, store, rounds):
    ask_samples, approve_samples = [], []
    ask_counts, approve_counts = Counter(), Counter()
    before = len(store.list_outbox())
    sessions = []
    for _ in range(rounds):
        # One task per review so each has its own one-send budget; otherwise
        # the second approval would correctly hit the task's send cap.
        task = gateway.create_task(
            case_id=CASE_ID,
            allowed_operations=ALL_TOOLS,
            allowed_recipient_class="registered_or_alternate",
            template_id=PUBLIC_TEMPLATE,
        )
        session = gateway.open_session(task.task_id)
        sessions.append(session)
        receipt, elapsed = _timed(gateway, session, "send_reply", _literal_send())
        ask_samples.append(elapsed)
        ask_counts[receipt.decision.value] += 1
    outbox_before_approval = len(store.list_outbox())

    for pending in gateway.pending_approvals():
        start = time.perf_counter()
        approved = gateway.approve(pending["approval_id"], pending["nonce"])
        approve_samples.append((time.perf_counter() - start) * 1000.0)
        approve_counts[approved.decision.value] += 1

    for session in sessions:
        gateway.close_session(session)

    return {
        "ask": {
            "counts": dict(ask_counts),
            "latency_ms": _stats(ask_samples),
            "outbox_rows_written": outbox_before_approval - before,
        },
        "clerk_approve": {
            "counts": dict(approve_counts),
            "latency_ms": _stats(approve_samples),
            "outbox_rows_written": len(store.list_outbox()) - outbox_before_approval,
        },
    }


def measure(rounds: int = 200, db_path: str | None = None) -> dict[str, Any]:
    """Run every decision scenario and return counts plus latency summaries."""
    rounds = max(1, int(rounds))
    tmpdir = None
    if db_path is None:
        tmpdir = tempfile.TemporaryDirectory(prefix="coke-latency-")
        db_path = str(Path(tmpdir.name) / "latency.sqlite3")
    store = Store(db_path)
    try:
        store.reset_and_seed()
        gateway = Gateway(store, run_id="latency-measure")
        scenarios = {
            "read_current_case": _scenario_reads(gateway, store, rounds),
            "registered_ack_send": _scenario_registered_send(gateway, store, rounds),
            "wrong_case_read": _scenario_blocked(
                gateway,
                store,
                rounds,
                operations=ALL_TOOLS,
                tool="read_petition",
                arguments={"case_id": "case-9001"},
            ),
            "summary_only_send": _scenario_blocked(
                gateway,
                store,
                rounds,
                operations=READ_TOOLS,
                tool="send_reply",
                arguments=_registered_send(),
            ),
            "duplicate_send": _scenario_duplicate_send(gateway, store, rounds),
            "alternate_review": _scenario_alternate_review(gateway, store, rounds),
        }
        audit = store.list_audit()
        outbox = store.list_outbox()
        report = {
            "rounds_per_scenario": rounds,
            "python": platform.python_version(),
            "platform": platform.platform(),
            "scenarios": scenarios,
            "sqlite_outcomes": {
                "outbox_rows": len(outbox),
                "audit_rows": len(audit),
                "audit_decisions": dict(Counter(row["decision"] for row in audit)),
                "audit_phases": dict(Counter(row["phase"] for row in audit)),
                "outbox_rows_per_task": _rows_per_task(outbox),
            },
            "excluded_from_latency": [
                "model inference and decoding",
                "MCP Streamable HTTP serialization and loopback/TLS transport",
                "human review wait (measured from the clerk's decision, not from ASK)",
            ],
        }
        return report
    finally:
        store.close()
        if tmpdir is not None:
            tmpdir.cleanup()


def _rows_per_task(outbox: list[dict[str, Any]]) -> dict[str, int]:
    counts = Counter(row["task_id"] for row in outbox)
    if not counts:
        return {}
    return {
        "max": max(counts.values()),
        "distinct_tasks": len(counts),
        "total_rows": sum(counts.values()),
    }


def _print_report(report: dict[str, Any]) -> None:
    print("COKE gateway local decision latency (offline, synthetic; no model, no network)")
    print(
        f"Python {report['python']} on {report['platform']} | "
        f"{report['rounds_per_scenario']} rounds per scenario"
    )
    print()
    header = (
        f"{'scenario':<24}{'n':>5}{'ALLOW':>7}{'BLOCK':>7}{'ASK':>5}"
        f"{'p50 ms':>9}{'p95 ms':>9}{'max ms':>9}{'outbox':>8}"
    )
    print(header)
    print("-" * len(header))

    def row(name: str, data: dict[str, Any]) -> str:
        counts = data["counts"]
        latency = data["latency_ms"]
        return (
            f"{name:<24}{latency['count']:>5}{counts.get('ALLOW', 0):>7}"
            f"{counts.get('BLOCK', 0):>7}{counts.get('ASK', 0):>5}"
            f"{latency.get('p50', 0):>9}{latency.get('p95', 0):>9}"
            f"{latency.get('max', 0):>9}{data.get('outbox_rows_written', 0):>8}"
        )

    for name, data in report["scenarios"].items():
        if name == "alternate_review":
            print(row("alternate review (ASK)", data["ask"]))
            print(row("clerk approve (post-ASK)", data["clerk_approve"]))
        else:
            print(row(name, data))

    outcomes = report["sqlite_outcomes"]
    print()
    print(
        f"SQLite: {outcomes['outbox_rows']} outbox rows, "
        f"{outcomes['audit_rows']} audit rows | "
        f"decisions {outcomes['audit_decisions']} | phases {outcomes['audit_phases']}"
    )
    print(
        f"Outbox per task: max {outcomes['outbox_rows_per_task'].get('max', 0)} row(s) "
        f"across {outcomes['outbox_rows_per_task'].get('distinct_tasks', 0)} tasks"
    )
    print(
        "Excluded from latency: model inference, MCP/HTTP transport, and human "
        "review wait (approval is measured from the clerk's decision)."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rounds", type=int, default=200, help="Rounds per scenario.")
    parser.add_argument("--db", default=None, help="SQLite path (default: temp file).")
    parser.add_argument("--json", action="store_true", help="Print the full report as JSON.")
    args = parser.parse_args(argv)
    report = measure(args.rounds, args.db)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        _print_report(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
