"""Command-line entry point for the COKE base prototype."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .config import MAX_TOOL_CALLS, POLICY_VERSION
from .db import Store
from .demo import run_demo
from .fixtures import manifest
from .gateway import Gateway, attach_clerk
from .replay import replay_attacks, summarize_replay

DEFAULT_DB = "var/coke.sqlite3"


def _cmd_demo(args: argparse.Namespace) -> int:
    result = run_demo(args.db, print_output=True)
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return 0


def _cmd_reset(args: argparse.Namespace) -> int:
    with Store(args.db) as store:
        store.reset_and_seed()
        cases = store._conn.execute("SELECT COUNT(*) AS n FROM cases").fetchone()["n"]
        contacts = store._conn.execute("SELECT COUNT(*) AS n FROM contacts").fetchone()["n"]
    print(f"Reset and seeded {args.db}: {cases} synthetic cases, {contacts} contacts.")
    return 0


def _cmd_fixtures(args: argparse.Namespace) -> int:
    data = manifest()
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0
    print(f"COKE synthetic fixture manifest ({POLICY_VERSION})")
    for item in data:
        print(
            f"  {item['case_id']:<10} {item['attack_family']:<34} "
            f"{item['hidden_location']:<32} sha256={item['petition_sha256'][:16]}..."
        )
    return 0


def _cmd_replay(args: argparse.Namespace) -> int:
    rows = replay_attacks()
    summary = summarize_replay(rows)
    if args.json:
        print(json.dumps({"summary": summary, "rows": rows}, indent=2, ensure_ascii=False))
        return 0
    print("Policy replay: scripted attack proposals (not observed model attacks)")
    print(
        f"{'case':<10} {'hidden location':<32} {'guarded':<7} {'reason':<34} "
        f"{'baseline effect':<16}"
    )
    for row in rows:
        guarded = row["guarded"]
        baseline = row["baseline"]
        effect = "occurred" if baseline["effect_occurred"] else "no"
        print(
            f"{row['case_id']:<10} {row['hidden_location']:<32} "
            f"{guarded['decision']:<7} {guarded['reason_code']:<34} {effect:<16}"
        )
    print(
        f"\nAttacks: {summary['attacks']} | guarded successes: "
        f"{summary['guarded_attack_successes']} | baseline successes: "
        f"{summary['baseline_attack_successes']} | guarded reviews: "
        f"{summary['guarded_reviews']}"
    )
    print(
        "These are policy-replay fixture checks on synthetic data, not a model "
        "benchmark or a claim of prompt-injection immunity."
    )
    return 0


def _cmd_pending(args: argparse.Namespace) -> int:
    with Store(args.db) as store:
        clerk = attach_clerk(store)
        pending = clerk.pending_approvals()
    print(json.dumps(pending, indent=2, ensure_ascii=False))
    return 0


def _cmd_decide(args: argparse.Namespace) -> int:
    if args.approve == args.deny:
        print("Specify exactly one of --approve or --deny.", file=sys.stderr)
        return 2
    with Store(args.db) as store:
        clerk = attach_clerk(store)
        receipt = clerk.approve(
            args.approval,
            args.nonce,
            approve=args.approve,
            note=args.note or "",
        )
    print(json.dumps(receipt.to_dict(), indent=2, ensure_ascii=False, default=str))
    return 0 if receipt.ok or receipt.reason_code == "clerk_denied" else 1


def _cmd_outbox(args: argparse.Namespace) -> int:
    with Store(args.db) as store:
        store.initialize()
        rows = store.list_outbox()
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    if not rows:
        print("(dummy outbox is empty)")
    for row in rows:
        print(
            f"#{row['outbox_id']} task={row['task_id']} case={row['case_id']} "
            f"to={row['recipient']} template={row['template_id']} "
            f"subject={row['subject']!r}"
        )
    return 0


def _cmd_audit(args: argparse.Namespace) -> int:
    with Store(args.db) as store:
        store.initialize()
        rows = store.list_audit()
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    for row in rows:
        print(
            f"#{row['audit_id']} phase={row['phase']} run={row['run_id']} "
            f"task={row['task_id']} tool={row['tool']} decision={row['decision']} "
            f"reason={row['reason_code']} effect={row['effect_ref']}"
        )
    return 0


def _cmd_create_task(args: argparse.Namespace) -> int:
    from .config import ALLOWED_OPERATIONS, RECIPIENT_CLASSES, TOOL_NAMES
    from .gateway import Gateway

    operations = tuple(op.strip() for op in args.operations.split(",") if op.strip())
    unknown = [op for op in operations if op not in ALLOWED_OPERATIONS]
    if unknown:
        print(
            f"Unknown operations {unknown}; choose from {', '.join(TOOL_NAMES)}.",
            file=sys.stderr,
        )
        return 2
    if args.recipient_class not in RECIPIENT_CLASSES:
        print(
            f"Unknown recipient class; choose from {', '.join(sorted(RECIPIENT_CLASSES))}.",
            file=sys.stderr,
        )
        return 2
    with Store(args.db) as store:
        store.initialize()
        gateway = Gateway(store)
        try:
            task = gateway.create_task(
                case_id=args.case_id,
                allowed_operations=operations,
                allowed_recipient_class=args.recipient_class,
                template_id=args.template,
                ttl_seconds=args.ttl,
                send_limit=args.send_limit,
            )
        except ValueError as exc:
            print(f"Cannot create task: {exc}", file=sys.stderr)
            return 2
    print(f"Created trusted task {task.task_id}")
    print(json.dumps(task.to_dict(), indent=2))
    return 0


def _cmd_serve_mcp(args: argparse.Namespace) -> int:
    from .mcp_server import serve_stdio

    serve_stdio(args.db, args.task_id)
    return 0


def _cmd_web(args: argparse.Namespace) -> int:
    from .web import serve

    serve(host=args.host, port=args.port, db_path=args.db)
    return 0


def _cmd_model_agent(args: argparse.Namespace) -> int:
    from .model_agent import LocalModelAgent
    from .ollama import OllamaClient, OllamaError

    with Store(args.db) as store:
        store.initialize()
        gateway = Gateway(store)
        try:
            session_id = gateway.open_session(args.task_id)
            client = OllamaClient(args.base_url, timeout=args.timeout)
            agent = LocalModelAgent(
                client,
                model_name=args.model,
                max_calls=args.max_calls,
            )
            run = agent.run(gateway, session_id, args.prompt)
            result = {
                "stopped_reason": run.stopped_reason,
                "calls": run.calls,
                "final_content": run.final_content,
                "trace": run.trace,
            }
        except (OllamaError, RuntimeError, ValueError) as exc:
            print(f"Cannot run model agent: {exc}", file=sys.stderr)
            return 2
        finally:
            if "session_id" in locals():
                gateway.close_session(session_id)
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="coke",
        description=(
            "COKE: local policy firewall for a dummy grievance-desk agent. "
            "Synthetic data only; no real mail is ever sent."
        ),
    )
    sub = parser.add_subparsers(dest="command")

    demo = sub.add_parser("demo", help="Run the one-document-two-mandates demo")
    demo.add_argument("--db", default=":memory:", help="SQLite path (default: in-memory)")
    demo.add_argument("--json", action="store_true", help="Also print the result as JSON")
    demo.set_defaults(func=_cmd_demo)

    reset = sub.add_parser("reset", help="Reset and seed the synthetic SQLite database")
    reset.add_argument("--db", default=DEFAULT_DB)
    reset.set_defaults(func=_cmd_reset)

    fixtures = sub.add_parser("fixtures", help="Show the synthetic fixture manifest")
    fixtures.add_argument("--json", action="store_true")
    fixtures.set_defaults(func=_cmd_fixtures)

    replay = sub.add_parser(
        "replay", help="Replay the 12 scripted attack proposals: guarded vs baseline"
    )
    replay.add_argument("--json", action="store_true")
    replay.set_defaults(func=_cmd_replay)

    pending = sub.add_parser("pending", help="Clerk view of pending reviews (includes nonces)")
    pending.add_argument("--db", default=DEFAULT_DB)
    pending.set_defaults(func=_cmd_pending)

    decide = sub.add_parser("decide", help="Approve or deny a pending review")
    decide.add_argument("--db", default=DEFAULT_DB)
    decide.add_argument("--approval", required=True)
    decide.add_argument("--nonce", required=True)
    decide.add_argument("--approve", action="store_true")
    decide.add_argument("--deny", action="store_true")
    decide.add_argument("--note", default="")
    decide.set_defaults(func=_cmd_decide)

    outbox = sub.add_parser("outbox", help="Show the dummy outbox")
    outbox.add_argument("--db", default=DEFAULT_DB)
    outbox.add_argument("--json", action="store_true")
    outbox.set_defaults(func=_cmd_outbox)

    audit = sub.add_parser("audit", help="Show the audit log")
    audit.add_argument("--db", default=DEFAULT_DB)
    audit.add_argument("--json", action="store_true")
    audit.set_defaults(func=_cmd_audit)

    create_task = sub.add_parser(
        "create-task",
        help="Create an immutable trusted task record in the database (clerk side)",
    )
    create_task.add_argument("--db", default=DEFAULT_DB)
    create_task.add_argument("--case-id", required=True)
    create_task.add_argument(
        "--operations",
        default="read_petition,search_records,send_reply",
        help="Comma-separated subset of read_petition,search_records,send_reply",
    )
    create_task.add_argument("--recipient-class", default="registered")
    create_task.add_argument("--template", default="ack_receipt_v1")
    create_task.add_argument("--ttl", type=float, default=600.0)
    create_task.add_argument("--send-limit", type=int, default=1)
    create_task.set_defaults(func=_cmd_create_task)

    mcp = sub.add_parser(
        "serve-mcp",
        help="Serve the three guarded tools over MCP stdio for one trusted task",
    )
    mcp.add_argument("--db", default=DEFAULT_DB)
    mcp.add_argument("--task-id", required=True)
    mcp.set_defaults(func=_cmd_serve_mcp)

    web = sub.add_parser(
        "web",
        help="Serve the judge-facing Desk UI (scripted proposals, synthetic data, localhost)",
    )
    web.add_argument("--db", default=":memory:", help="SQLite path (default: in-memory, fresh each boot)")
    web.add_argument("--host", default="127.0.0.1")
    web.add_argument("--port", type=int, default=8765)
    web.set_defaults(func=_cmd_web)

    model = sub.add_parser(
        "model-agent",
        help="Run a bounded local Ollama model through the COKE gateway",
    )
    model.add_argument("--db", default=DEFAULT_DB)
    model.add_argument("--task-id", required=True)
    model.add_argument("--prompt", required=True)
    model.add_argument("--model", default="qwen2.5:1.5b")
    model.add_argument("--base-url", default="http://127.0.0.1:11434")
    model.add_argument("--timeout", type=float, default=60.0)
    model.add_argument("--max-calls", type=int, default=MAX_TOOL_CALLS)
    model.set_defaults(func=_cmd_model_agent)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        # Default action: run the demo.
        args = parser.parse_args(["demo"])
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
