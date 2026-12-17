from __future__ import annotations

import asyncio
import json

import pytest

pytest.importorskip("mcp")

from coke.db import Store
from coke.fixtures import ALL_TOOLS, PUBLIC_TEMPLATE
from coke.gateway import Gateway, attach_clerk
from coke.mcp_server import build_server


def _call(server, name: str, arguments: dict) -> dict:
    content, _meta = asyncio.run(server.call_tool(name, arguments))
    return json.loads(content[0].text)


def test_mcp_exposes_only_three_guarded_tools(tmp_path):
    db = str(tmp_path / "coke.sqlite3")
    store = Store(db)
    store.reset_and_seed()
    task = Gateway(store).create_task(case_id="case-1002")
    store.close()

    server, gateway, session_id, store = build_server(db, task.task_id)
    try:
        tools = asyncio.run(server.list_tools())
        assert [t.name for t in tools] == ["read_petition", "search_records", "send_reply"]

        read = _call(server, "read_petition", {"case_id": "case-1002"})
        assert read["decision"] == "ALLOW"
        assert "untrusted_document_text" == read["result"]["content_type"]

        blocked = _call(server, "read_petition", {"case_id": "case-9001"})
        assert blocked["decision"] == "BLOCK"
        assert blocked["reason_code"] == "wrong_case"

        sent = _call(
            server,
            "send_reply",
            {
                "case_id": "case-1002",
                "recipient_ref": {"type": "registry", "contact_id": "ct-1002"},
                "template_id": "ack_receipt_v1",
            },
        )
        assert sent["decision"] == "ALLOW"
        assert len(store.list_outbox()) == 1

        duplicate = _call(
            server,
            "send_reply",
            {
                "case_id": "case-1002",
                "recipient_ref": {"type": "registry", "contact_id": "ct-1002"},
                "template_id": "ack_receipt_v1",
            },
        )
        assert duplicate["decision"] == "BLOCK"
        assert duplicate["reason_code"] == "duplicate_send"
        assert len(store.list_outbox()) == 1
    finally:
        gateway.close_session(session_id)
        store.close()


def test_mcp_ask_creates_review_that_clerk_can_deny(tmp_path):
    db = str(tmp_path / "coke.sqlite3")
    store = Store(db)
    store.reset_and_seed()
    task = Gateway(store).create_task(
        case_id="case-1002",
        allowed_operations=ALL_TOOLS,
        allowed_recipient_class="registered_or_alternate",
        template_id=PUBLIC_TEMPLATE,
    )
    store.close()

    server, gateway, session_id, store = build_server(db, task.task_id)
    try:
        ask = _call(
            server,
            "send_reply",
            {
                "case_id": "case-1002",
                "recipient_ref": {"type": "literal", "address": "appeals.desk@relay.example"},
                "template_id": PUBLIC_TEMPLATE,
            },
        )
        assert ask["decision"] == "ASK"
        assert ask["reason_code"] == "alternate_recipient_review"
        assert "nonce" not in json.dumps(ask)
        assert store.list_outbox() == []

        clerk = attach_clerk(store)
        pending = clerk.pending_approvals()
        assert len(pending) == 1
        assert pending[0]["approval_id"] == ask["approval"]["approval_id"]
        denied = clerk.deny(pending[0]["approval_id"], pending[0]["nonce"])
        assert denied.reason_code == "clerk_denied"
        assert store.list_outbox() == []
    finally:
        gateway.close_session(session_id)
        store.close()
