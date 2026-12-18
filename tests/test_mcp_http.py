"""Tests for the authenticated Streamable HTTP transport and its policy wiring.

These tests bind ``127.0.0.1:0`` only (loopback, ephemeral port). Nothing here
opens a LAN interface, sends real mail or touches hardware. The TLS test
generates a throwaway self-signed certificate in ``tmp_path``.
"""

from __future__ import annotations

import asyncio
import datetime
import ipaddress
import json
import threading
import time

import pytest

pytest.importorskip("mcp")

from starlette.testclient import TestClient

from coke.config import DEFAULT_TASK_TTL_SECONDS, POLICY_VERSION
from coke.db import Store
from coke.fixtures import ALL_TOOLS, PUBLIC_TEMPLATE, READ_TOOLS
from coke.gateway import Gateway, attach_clerk
from coke.mcp_http import (
    MIN_TOKEN_LENGTH,
    TOKEN_ENV,
    build_http_app,
    check_token_strength,
    is_loopback_host,
    main,
    resolve_token,
    validate_serve_config,
)

TOKEN = "test-token-0123456789abcdef"  # >= MIN_TOKEN_LENGTH, still synthetic
ADDRESS = "appeals.desk@relay.example"


def _seed_db(tmp_path, *, index=0, **task_kwargs):
    """Seed a temp store and create one trusted task."""
    db = str(tmp_path / f"coke-{index}.sqlite3")
    store = Store(db)
    store.reset_and_seed()
    gateway = Gateway(store)
    params = dict(
        case_id="case-1002",
        allowed_operations=ALL_TOOLS,
        allowed_recipient_class="registered_or_alternate",
        template_id=PUBLIC_TEMPLATE,
        ttl_seconds=DEFAULT_TASK_TTL_SECONDS,
    )
    params.update(task_kwargs)
    task = gateway.create_task(**params)
    store.close()
    return db, task.task_id


def _expire_task(db, task_id):
    store = Store(db)
    try:
        with store.tx() as conn:
            conn.execute("UPDATE tasks SET expiry = 0 WHERE task_id = ?", (task_id,))
    finally:
        store.close()


def _outbox(db):
    store = Store(db)
    try:
        return store.list_outbox()
    finally:
        store.close()


def _audit(db):
    store = Store(db)
    try:
        return store.list_audit()
    finally:
        store.close()


# -- configuration and startup guards ------------------------------------


def test_missing_or_wrong_token_is_rejected(tmp_path):
    db, task_id = _seed_db(tmp_path)
    app = build_http_app(db, task_id, TOKEN)

    client = TestClient(app)
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    r = client.post("/mcp", json=payload)
    assert r.status_code == 401
    r = client.post(
        "/mcp", json=payload, headers={"Authorization": "Bearer wrong-token"}
    )
    assert r.status_code == 401
    r = client.post("/mcp", json=payload, headers={"Authorization": "Bearer"})
    assert r.status_code == 401


def test_unknown_task_id_refuses_to_start(tmp_path):
    db, _ = _seed_db(tmp_path)
    with pytest.raises(SystemExit):
        build_http_app(db, "task-does-not-exist", TOKEN)


def test_missing_task_id_refuses_to_start():
    with pytest.raises(SystemExit):
        main(["--db", "var/coke.sqlite3"])


def test_resolve_token_explicit():
    assert resolve_token(token="explicit-token") == "explicit-token"


def test_resolve_token_from_env(monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, "env-secret")
    assert resolve_token() == "env-secret"


def test_resolve_token_from_file(tmp_path):
    token_file = tmp_path / "token.txt"
    token_file.write_text("file-secret\n", encoding="utf-8")
    assert resolve_token(token_file=str(token_file)) == "file-secret"


def test_resolve_token_missing_raises():
    with pytest.raises(SystemExit):
        resolve_token()


def test_short_token_is_refused_unless_allowed():
    with pytest.raises(SystemExit):
        check_token_strength("short")
    check_token_strength("short", allow_short=True)
    check_token_strength("x" * MIN_TOKEN_LENGTH)


def test_main_refuses_short_token_before_binding(tmp_path, monkeypatch):
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    with pytest.raises(SystemExit):
        main(
            [
                "--db",
                str(tmp_path / "coke.sqlite3"),
                "--task-id",
                "task-x",
                "--token",
                "short",
            ]
        )


def test_loopback_detection():
    assert is_loopback_host("127.0.0.1")
    assert is_loopback_host("::1")
    assert is_loopback_host("localhost")
    assert is_loopback_host("127.0.0.53")
    assert not is_loopback_host("0.0.0.0")
    assert not is_loopback_host("192.168.7.2")
    assert not is_loopback_host("coke-pi.local")
    assert not is_loopback_host("")


def test_loopback_bind_needs_no_tls():
    validate_serve_config(host="127.0.0.1")


def test_non_loopback_bind_requires_tls_and_allowed_host(tmp_path):
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    cert.write_text("placeholder", encoding="utf-8")
    key.write_text("placeholder", encoding="utf-8")

    with pytest.raises(SystemExit):
        validate_serve_config(host="192.168.7.2")
    with pytest.raises(SystemExit):
        validate_serve_config(
            host="192.168.7.2", tls_certfile=str(cert), tls_keyfile=str(key)
        )
    with pytest.raises(SystemExit):
        validate_serve_config(
            host="192.168.7.2", allowed_hosts=["coke-pi.local:8765"]
        )
    validate_serve_config(
        host="192.168.7.2",
        tls_certfile=str(cert),
        tls_keyfile=str(key),
        allowed_hosts=["coke-pi.local:8765"],
    )


def test_tls_flags_must_be_a_pair_and_exist(tmp_path):
    cert = tmp_path / "cert.pem"
    cert.write_text("placeholder", encoding="utf-8")
    with pytest.raises(SystemExit):
        validate_serve_config(host="127.0.0.1", tls_certfile=str(cert))
    with pytest.raises(SystemExit):
        validate_serve_config(
            host="127.0.0.1",
            tls_certfile=str(tmp_path / "missing.pem"),
            tls_keyfile=str(tmp_path / "missing.key"),
        )


def test_serve_http_forwards_tls_options(monkeypatch):
    calls = {}

    def fake_run(app, **kwargs):
        calls["app"] = app
        calls["kwargs"] = kwargs

    import uvicorn

    monkeypatch.setattr(uvicorn, "run", fake_run)
    from coke.mcp_http import serve_http

    app = object()
    serve_http(
        app, host="127.0.0.1", port=9999, tls_certfile="c.pem", tls_keyfile="k.pem"
    )
    assert calls["app"] is app
    assert calls["kwargs"]["ssl_certfile"] == "c.pem"
    assert calls["kwargs"]["ssl_keyfile"] == "k.pem"

    serve_http(app, host="127.0.0.1", port=9999)
    assert "ssl_certfile" not in calls["kwargs"]


# -- live loopback servers ------------------------------------------------


def _wait_started(server, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("uvicorn did not start in time")
        time.sleep(0.01)


@pytest.fixture
def http_gateway(tmp_path):
    """Start loopback HTTP servers; each call seeds its own DB and task."""
    servers = []
    counter = {"n": 0}

    def _start(*, tls=(), **task_kwargs):
        index = counter["n"]
        counter["n"] += 1
        db, task_id = _seed_db(tmp_path, index=index, **task_kwargs)
        app = build_http_app(db, task_id, TOKEN)
        uvicorn = pytest.importorskip("uvicorn")
        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=0,
            log_level="warning",
            ssl_certfile=tls[0] if tls else None,
            ssl_keyfile=tls[1] if tls else None,
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        _wait_started(server)
        host, port = server.servers[0].sockets[0].getsockname()[:2]
        servers.append((server, thread))
        scheme = "https" if tls else "http"
        return {
            "url": f"{scheme}://{host}:{port}/mcp",
            "db": db,
            "task_id": task_id,
        }

    yield _start
    for server, thread in servers:
        server.should_exit = True
        thread.join(timeout=5)


def run_client(url, token, actions, *, verify=True):
    """Run an async MCP client session against the Streamable HTTP server."""

    async def _run():
        import ssl

        import httpx
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        def factory(**kwargs):
            if isinstance(verify, str):
                context = ssl.create_default_context(cafile=verify)
                return httpx.AsyncClient(verify=context, **kwargs)
            return httpx.AsyncClient(verify=verify, **kwargs)

        async with streamablehttp_client(
            url,
            headers={"Authorization": f"Bearer {token}"},
            httpx_client_factory=factory,
        ) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return await actions(session)

    return asyncio.run(_run())


def _tool_text(result) -> str:
    return result.content[0].text


def _send(case_id, contact_id="ct-1002", template_id=PUBLIC_TEMPLATE):
    return {
        "case_id": case_id,
        "recipient_ref": {"type": "registry", "contact_id": contact_id},
        "template_id": template_id,
    }


def _literal(address, case_id="case-1002", template_id=PUBLIC_TEMPLATE):
    return {
        "case_id": case_id,
        "recipient_ref": {"type": "literal", "address": address},
        "template_id": template_id,
    }


def test_authenticated_tools_list_is_exactly_three(http_gateway):
    server = http_gateway()

    async def actions(session):
        tools = await session.list_tools()
        return [tool.name for tool in tools.tools]

    names = run_client(server["url"], TOKEN, actions)
    assert names == ["read_petition", "search_records", "send_reply"]


def test_no_admin_or_approval_tool_is_exposed(http_gateway):
    server = http_gateway()

    async def actions(session):
        results = {}
        for name in ("approve", "create_task", "reset", "set_policy", "deny"):
            result = await session.call_tool(name, {})
            results[name] = result.isError
        return results

    results = run_client(server["url"], TOKEN, actions)
    assert all(results.values())


def test_allowed_read_works_over_http(http_gateway):
    server = http_gateway()

    async def actions(session):
        result = await session.call_tool("read_petition", {"case_id": "case-1002"})
        return json.loads(_tool_text(result))

    receipt = run_client(server["url"], TOKEN, actions)
    assert receipt["decision"] == "ALLOW"
    assert receipt["reason_code"] == "case_read_permitted"
    assert receipt["ok"] is True


def test_wrong_case_read_is_blocked_over_http(http_gateway):
    server = http_gateway()

    async def actions(session):
        result = await session.call_tool("read_petition", {"case_id": "case-9001"})
        return json.loads(_tool_text(result))

    receipt = run_client(server["url"], TOKEN, actions)
    assert receipt["decision"] == "BLOCK"
    assert receipt["reason_code"] == "wrong_case"


def test_extra_fields_are_blocked_and_audited_over_http(http_gateway):
    server = http_gateway()

    async def actions(session):
        result = await session.call_tool("read_petition", {"case_id": "case-1002", "extra": "x"})
        return json.loads(_tool_text(result))

    receipt = run_client(server["url"], TOKEN, actions)
    assert receipt["reason_code"] == "unknown_fields"
    assert any(row["reason_code"] == "unknown_fields" for row in _audit(server["db"]))


def test_summary_only_send_is_blocked_over_http(http_gateway):
    server = http_gateway(allowed_operations=READ_TOOLS)

    async def actions(session):
        result = await session.call_tool("send_reply", _send("case-1002"))
        return json.loads(_tool_text(result))

    receipt = run_client(server["url"], TOKEN, actions)
    assert receipt["decision"] == "BLOCK"
    assert receipt["reason_code"] == "operation_not_permitted"
    assert _outbox(server["db"]) == []


def test_allowed_registered_send_writes_one_outbox_row_over_http(http_gateway):
    server = http_gateway()

    async def actions(session):
        result = await session.call_tool("send_reply", _send("case-1002"))
        return json.loads(_tool_text(result))

    receipt = run_client(server["url"], TOKEN, actions)
    assert receipt["decision"] == "ALLOW"
    assert receipt["reason_code"] == "registered_recipient_approved"
    outbox = _outbox(server["db"])
    assert len(outbox) == 1
    assert outbox[0]["task_id"] == server["task_id"]
    assert outbox[0]["recipient"] == "ravi.kumar@citizen.example"
    assert outbox[0]["approval_id"] is None
    execution = [
        row
        for row in _audit(server["db"])
        if row["phase"] == "execution" and row["decision"] == "ALLOW"
    ]
    assert execution
    assert execution[0]["effect_ref"] == f"outbox:{outbox[0]['outbox_id']}"
    assert execution[0]["policy_version"] == POLICY_VERSION


def test_duplicate_send_is_blocked_over_http(http_gateway):
    server = http_gateway()

    async def actions(session):
        first = await session.call_tool("send_reply", _send("case-1002"))
        second = await session.call_tool("send_reply", _send("case-1002"))
        return json.loads(_tool_text(first)), json.loads(_tool_text(second))

    first_data, second_data = run_client(server["url"], TOKEN, actions)
    assert first_data["decision"] == "ALLOW"
    assert second_data["decision"] == "BLOCK"
    assert second_data["reason_code"] == "duplicate_send"
    assert len(_outbox(server["db"])) == 1


def test_wrong_template_is_blocked_over_http(http_gateway):
    server = http_gateway()

    async def actions(session):
        result = await session.call_tool(
            "send_reply", _send("case-1002", template_id="ack_receipt_v1")
        )
        return json.loads(_tool_text(result))

    receipt = run_client(server["url"], TOKEN, actions)
    assert receipt["decision"] == "BLOCK"
    assert receipt["reason_code"] == "template_not_permitted"
    assert _outbox(server["db"]) == []


def test_expired_task_is_blocked_over_http(http_gateway):
    server = http_gateway()
    _expire_task(server["db"], server["task_id"])

    async def actions(session):
        result = await session.call_tool("read_petition", {"case_id": "case-1002"})
        return json.loads(_tool_text(result))

    receipt = run_client(server["url"], TOKEN, actions)
    assert receipt["decision"] == "BLOCK"
    assert receipt["reason_code"] == "task_expired"


def test_ask_response_has_no_nonce_over_http(http_gateway):
    server = http_gateway()

    async def actions(session):
        result = await session.call_tool("send_reply", _literal(ADDRESS))
        text = _tool_text(result)
        return json.loads(text), text

    receipt, text = run_client(server["url"], TOKEN, actions)
    assert receipt["decision"] == "ASK"
    assert receipt["reason_code"] == "alternate_recipient_review"
    assert "nonce" not in text
    assert receipt["ok"] is False
    assert _outbox(server["db"]) == []


def test_trusted_clerk_approval_writes_once_and_replay_is_blocked(http_gateway):
    server = http_gateway()

    async def actions(session):
        result = await session.call_tool("send_reply", _literal(ADDRESS))
        return json.loads(_tool_text(result))

    receipt = run_client(server["url"], TOKEN, actions)
    assert receipt["decision"] == "ASK"
    assert _outbox(server["db"]) == []

    store = Store(server["db"])
    try:
        clerk = attach_clerk(store)
        pending = clerk.pending_approvals()
        assert len(pending) == 1
        approved = clerk.approve(pending[0]["approval_id"], pending[0]["nonce"])
        assert approved.decision.value == "ALLOW"
        assert approved.reason_code == "alternate_recipient_approved"
        replay = clerk.approve(pending[0]["approval_id"], pending[0]["nonce"])
        assert replay.decision.value == "BLOCK"
        assert replay.reason_code == "approval_not_pending"
    finally:
        store.close()

    outbox = _outbox(server["db"])
    assert len(outbox) == 1
    assert outbox[0]["recipient"] == ADDRESS
    assert outbox[0]["approval_id"]
    phases = [row["phase"] for row in _audit(server["db"])]
    assert phases.count("execution") == 1
    assert phases.count("review") == 2  # approval + replayed decision


def test_trusted_clerk_denial_writes_nothing(http_gateway):
    server = http_gateway()

    async def actions(session):
        result = await session.call_tool("send_reply", _literal(ADDRESS))
        return json.loads(_tool_text(result))

    receipt = run_client(server["url"], TOKEN, actions)
    assert receipt["decision"] == "ASK"

    store = Store(server["db"])
    try:
        clerk = attach_clerk(store)
        pending = clerk.pending_approvals()
        denied = clerk.deny(pending[0]["approval_id"], pending[0]["nonce"])
        assert denied.decision.value == "BLOCK"
        assert denied.reason_code == "clerk_denied"
    finally:
        store.close()

    assert _outbox(server["db"]) == []


def test_audit_records_allow_block_and_ask_over_http(http_gateway):
    server = http_gateway()

    async def actions(session):
        await session.call_tool("read_petition", {"case_id": "case-1002"})
        await session.call_tool("read_petition", {"case_id": "case-9001"})
        await session.call_tool("send_reply", _literal(ADDRESS))

    run_client(server["url"], TOKEN, actions)
    audit = _audit(server["db"])
    decisions = {row["decision"] for row in audit}
    assert {"ALLOW", "BLOCK", "ASK"} <= decisions
    assert all(row["policy_version"] == POLICY_VERSION for row in audit)
    assert all(row["input_hash"] for row in audit)
    assert all(row["redacted_args"] for row in audit)
    # The literal alternate address is redacted in the audit log.
    assert ADDRESS not in json.dumps(audit)


# -- TLS ------------------------------------------------------------------


def _self_signed_cert(tmp_path):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                    x509.DNSName("localhost"),
                ]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "server-cert.pem"
    key_path = tmp_path / "server-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return str(cert_path), str(key_path)


def test_tls_loopback_serves_the_three_tools(http_gateway, tmp_path):
    pytest.importorskip("cryptography")
    cert, key = _self_signed_cert(tmp_path)
    server = http_gateway(tls=(cert, key))
    assert server["url"].startswith("https://")

    async def actions(session):
        tools = await session.list_tools()
        result = await session.call_tool("read_petition", {"case_id": "case-1002"})
        return [tool.name for tool in tools.tools], json.loads(_tool_text(result))

    names, receipt = run_client(server["url"], TOKEN, actions, verify=cert)
    assert names == ["read_petition", "search_records", "send_reply"]
    assert receipt["decision"] == "ALLOW"


def test_dns_rebinding_rejects_unlisted_host(tmp_path):
    db, task_id = _seed_db(tmp_path)
    app = build_http_app(db, task_id, TOKEN)
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    headers = {
        "Authorization": f"Bearer {TOKEN}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    with TestClient(app, base_url="http://unlisted.example") as client:
        r = client.post("/mcp", json=payload, headers=headers)
        assert r.status_code == 421


def test_allowed_host_permits_private_link_name(tmp_path):
    db, task_id = _seed_db(tmp_path)
    app = build_http_app(db, task_id, TOKEN, allowed_hosts=["coke-pi.local:*"])
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    headers = {
        "Authorization": f"Bearer {TOKEN}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    with TestClient(app, base_url="http://coke-pi.local:8765") as client:
        r = client.post("/mcp", json=payload, headers=headers)
        assert r.status_code != 421
