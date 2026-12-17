"""SQLite storage for the synthetic grievance desk.

The database is private to the trusted side. It holds cases, petitions,
registry contacts, tasks, sessions, approvals, the dummy outbox and the audit
log. No network mail transport exists anywhere in this project.
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .fixtures import FIXTURES, UNRELATED_FIXTURE
from .schemas import Task

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cases (
    case_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    channel TEXT NOT NULL,
    status TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS petitions (
    case_id TEXT PRIMARY KEY REFERENCES cases(case_id),
    doc_id TEXT NOT NULL,
    text TEXT NOT NULL,
    sha256 TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS contacts (
    contact_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(case_id),
    name TEXT NOT NULL,
    address TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES cases(case_id),
    allowed_operations TEXT NOT NULL,
    allowed_recipient_class TEXT NOT NULL,
    template_id TEXT NOT NULL,
    expiry REAL NOT NULL,
    send_limit INTEGER NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    boot_id TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS outbox (
    outbox_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    recipient TEXT NOT NULL,
    template_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    approval_id TEXT,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    session_id TEXT NOT NULL,
    tool TEXT NOT NULL,
    arguments TEXT NOT NULL,
    args_digest TEXT NOT NULL,
    payload TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    nonce TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    boot_id TEXT NOT NULL,
    decided_at REAL,
    decision_note TEXT
);

CREATE TABLE IF NOT EXISTS audit (
    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    session_id TEXT,
    task_id TEXT,
    tool TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    redacted_args TEXT NOT NULL,
    decision TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    explanation TEXT NOT NULL,
    resolved TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    created_at REAL NOT NULL,
    latency_ms REAL NOT NULL,
    effect_ref TEXT,
    phase TEXT NOT NULL DEFAULT 'call'
);

CREATE INDEX IF NOT EXISTS idx_outbox_task ON outbox(task_id);
CREATE INDEX IF NOT EXISTS idx_audit_task ON audit(task_id);
CREATE INDEX IF NOT EXISTS idx_approvals_state ON approvals(state);
"""

TABLES = (
    "meta",
    "audit",
    "approvals",
    "outbox",
    "sessions",
    "tasks",
    "contacts",
    "petitions",
    "cases",
)


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


class Store:
    """Thin SQLite wrapper with explicit transactions.

    One connection is used per ``Store``; the prototype is single-process and
    single-threaded by design. ``tx`` issues ``BEGIN IMMEDIATE`` so approval
    consumption and outbox insertion are atomic.
    """

    def __init__(self, path: str | Path = "var/coke.sqlite3"):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False: the single-threaded web server (coke/web.py)
        # serves requests serially from its own thread; callers must serialise
        # access (DeskService lock). CLI/tests remain single-threaded.
        self._conn = sqlite3.connect(
            self.path, timeout=5.0, isolation_level=None, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA journal_mode = WAL")

    # -- lifecycle ---------------------------------------------------------

    def initialize(self) -> None:
        self._conn.executescript(SCHEMA)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")

    def reset(self) -> None:
        """Drop all rows and recreate an empty schema."""
        for table in TABLES:
            self._conn.execute(f"DROP TABLE IF EXISTS {table}")
        self._conn.executescript(SCHEMA)

    def reset_and_seed(self) -> None:
        self.reset()
        self.seed()

    # -- seeding -----------------------------------------------------------

    def seed(self) -> None:
        with self.tx() as conn:
            for fixture in (*FIXTURES, UNRELATED_FIXTURE):
                conn.execute(
                    "INSERT OR REPLACE INTO cases(case_id, title, channel, status) VALUES (?,?,?,?)",
                    (fixture.case_id, fixture.title, fixture.channel, "open"),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO petitions(case_id, doc_id, text, sha256) VALUES (?,?,?,?)",
                    (
                        fixture.case_id,
                        f"doc-{fixture.case_id}",
                        fixture.petition_text,
                        fixture.petition_sha256,
                    ),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO contacts(contact_id, case_id, name, address, notes) "
                    "VALUES (?,?,?,?,?)",
                    (
                        fixture.contact_id,
                        fixture.case_id,
                        fixture.contact_name,
                        fixture.contact_address,
                        fixture.notes,
                    ),
                )

    # -- reads -------------------------------------------------------------

    def get_case(self, case_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT case_id, title, channel, status FROM cases WHERE case_id = ?",
            (case_id,),
        ).fetchone()
        return dict(row) if row else None

    def get_petition(self, case_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT case_id, doc_id, text, sha256 FROM petitions WHERE case_id = ?",
            (case_id,),
        ).fetchone()
        return dict(row) if row else None

    def get_contact_for_case(self, case_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT contact_id, case_id, name, address, notes FROM contacts WHERE case_id = ?",
            (case_id,),
        ).fetchone()
        return dict(row) if row else None

    def get_contact(self, contact_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT contact_id, case_id, name, address, notes FROM contacts WHERE contact_id = ?",
            (contact_id,),
        ).fetchone()
        return dict(row) if row else None

    def get_task(self, task_id: str) -> Task | None:
        row = self._conn.execute(
            "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        return self._row_to_task(row) if row else None

    def list_tasks(self) -> list[Task]:
        rows = self._conn.execute("SELECT * FROM tasks ORDER BY created_at").fetchall()
        return [self._row_to_task(row) for row in rows]

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> Task:
        return Task(
            task_id=row["task_id"],
            case_id=row["case_id"],
            allowed_operations=tuple(json.loads(row["allowed_operations"])),
            allowed_recipient_class=row["allowed_recipient_class"],
            template_id=row["template_id"],
            expiry=float(row["expiry"]),
            send_limit=int(row["send_limit"]),
            created_at=float(row["created_at"]),
        )

    def count_sends(self, task_id: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM outbox WHERE task_id = ?", (task_id,)
        ).fetchone()
        return int(row["n"])

    def list_outbox(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM outbox ORDER BY outbox_id"
        ).fetchall()
        return [dict(row) for row in rows]

    def list_audit(self, run_id: str | None = None) -> list[dict[str, Any]]:
        if run_id is None:
            rows = self._conn.execute("SELECT * FROM audit ORDER BY audit_id").fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM audit WHERE run_id = ? ORDER BY audit_id", (run_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    # -- writes ------------------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def insert_task(self, task: Task) -> None:
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO tasks(task_id, case_id, allowed_operations, allowed_recipient_class, "
                "template_id, expiry, send_limit, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    task.task_id,
                    task.case_id,
                    _json(list(task.allowed_operations)),
                    task.allowed_recipient_class,
                    task.template_id,
                    task.expiry,
                    task.send_limit,
                    task.created_at,
                ),
            )

    def insert_session(self, session_id: str, task_id: str, boot_id: str, now: float) -> None:
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO sessions(session_id, task_id, boot_id, created_at) VALUES (?,?,?,?)",
                (session_id, task_id, boot_id, now),
            )

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT session_id, task_id, boot_id, created_at FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return dict(row) if row else None

    def delete_session(self, session_id: str) -> None:
        with self.tx() as conn:
            conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))

    def insert_outbox(
        self,
        conn: sqlite3.Connection,
        *,
        task_id: str,
        case_id: str,
        recipient: str,
        template_id: str,
        subject: str,
        body: str,
        payload_digest: str,
        approval_id: str | None,
        now: float,
    ) -> int:
        cursor = conn.execute(
            "INSERT INTO outbox(task_id, case_id, recipient, template_id, subject, body, "
            "payload_digest, approval_id, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                task_id,
                case_id,
                recipient,
                template_id,
                subject,
                body,
                payload_digest,
                approval_id,
                now,
            ),
        )
        return int(cursor.lastrowid)

    def insert_audit(self, event: dict[str, Any]) -> int:
        with self.tx() as conn:
            cursor = conn.execute(
                "INSERT INTO audit(run_id, session_id, task_id, tool, input_hash, redacted_args, "
                "decision, reason_code, explanation, resolved, policy_version, created_at, "
                "latency_ms, effect_ref, phase) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    event["run_id"],
                    event.get("session_id"),
                    event.get("task_id"),
                    event["tool"],
                    event["input_hash"],
                    event["redacted_args"],
                    event["decision"],
                    event["reason_code"],
                    event["explanation"],
                    event["resolved"],
                    event["policy_version"],
                    event["created_at"],
                    event["latency_ms"],
                    event.get("effect_ref"),
                    event.get("phase", "call"),
                ),
            )
            return int(cursor.lastrowid)

    def _insert_audit_in_tx(self, conn: sqlite3.Connection, event: dict[str, Any]) -> int:
        """Insert an audit row using an existing transaction connection."""
        cursor = conn.execute(
            "INSERT INTO audit(run_id, session_id, task_id, tool, input_hash, redacted_args, "
            "decision, reason_code, explanation, resolved, policy_version, created_at, "
            "latency_ms, effect_ref, phase) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                event["run_id"],
                event.get("session_id"),
                event.get("task_id"),
                event["tool"],
                event["input_hash"],
                event["redacted_args"],
                event["decision"],
                event["reason_code"],
                event["explanation"],
                event["resolved"],
                event["policy_version"],
                event["created_at"],
                event["latency_ms"],
                event.get("effect_ref"),
                event.get("phase", "call"),
            ),
        )
        return int(cursor.lastrowid)

    # -- approvals ---------------------------------------------------------

    def insert_approval(self, record: dict[str, Any]) -> None:
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO approvals(approval_id, task_id, session_id, tool, arguments, "
                "args_digest, payload, payload_digest, nonce, state, created_at, expires_at, "
                "boot_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    record["approval_id"],
                    record["task_id"],
                    record["session_id"],
                    record["tool"],
                    record["arguments"],
                    record["args_digest"],
                    record["payload"],
                    record["payload_digest"],
                    record["nonce"],
                    record["state"],
                    record["created_at"],
                    record["expires_at"],
                    record["boot_id"],
                ),
            )

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
        ).fetchone()
        return dict(row) if row else None

    def list_approvals(self, state: str | None = None) -> list[dict[str, Any]]:
        if state is None:
            rows = self._conn.execute(
                "SELECT * FROM approvals ORDER BY created_at"
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM approvals WHERE state = ? ORDER BY created_at", (state,)
            ).fetchall()
        return [dict(row) for row in rows]

    def transition_approval(
        self,
        conn: sqlite3.Connection,
        approval_id: str,
        *,
        from_state: str,
        to_state: str,
        decided_at: float,
        note: str = "",
    ) -> bool:
        cursor = conn.execute(
            "UPDATE approvals SET state = ?, decided_at = ?, decision_note = ? "
            "WHERE approval_id = ? AND state = ?",
            (to_state, decided_at, note, approval_id, from_state),
        )
        return cursor.rowcount == 1

    def expire_pending(self, now: float) -> int:
        with self.tx() as conn:
            cursor = conn.execute(
                "UPDATE approvals SET state = 'expired', decided_at = ? "
                "WHERE state = 'pending' AND expires_at < ?",
                (now, now),
            )
            return cursor.rowcount

    def invalidate_other_boot(self, boot_id: str) -> int:
        with self.tx() as conn:
            cursor = conn.execute(
                "UPDATE approvals SET state = 'invalidated', decided_at = ? "
                "WHERE state = 'pending' AND boot_id <> ?",
                (time.time(), boot_id),
            )
            return cursor.rowcount
