"""Streamable HTTP transport for the COKE gateway MCP server.

The stdio server (``coke.mcp_server``) is unchanged. This module reuses
``build_server(...)`` and exposes the same three guarded tools over MCP
Streamable HTTP. Transport design:

- SDK API: the FastMCP server object returned by ``build_server`` is served
  through its native ``streamable_http_app()`` (mcp>=1.30), whose routes
  (POST/GET/DELETE on ``/mcp``) are reused. ``FastMCP.run(transport="streamable-http")``
  is the programmatic equivalent, but the bearer-token ASGI middleware has
  to wrap the app first, so the Starlette app from ``streamable_http_app()``
  is composed with a thin ASGI auth layer and served with uvicorn.
- Auth: every HTTP request must carry ``Authorization: Bearer <token>``. The
  token is taken from ``--token``, ``--token-file`` or ``$COKE_MCP_TOKEN``
  and compared with ``hmac.compare_digest``. Missing or invalid tokens get
  401. The token and full recipient addresses are never logged.
- Bind: ``127.0.0.1`` by default. A non-loopback bind is refused unless TLS
  is configured and at least one ``--allowed-host`` is given; the SDK's
  DNS-rebinding protection rejects Host headers it does not know, so a
  laptop cannot reach the Pi by an unlisted name.
- TLS: ``--tls-certfile``/``--tls-keyfile`` (or ``$COKE_MCP_TLS_CERT``/
  ``$COKE_MCP_TLS_KEY``) are handed to uvicorn, which terminates TLS on the
  Pi. No reverse proxy is required and no certificate is shipped here.
- Trust boundary: no task creation, approval, reset or bypass endpoint is
  exposed; only the three guarded tools; one trusted task per server
  process (bound by ``--task-id`` at startup). The gateway session and
  store are closed when the server shuts down.

Run:

    python -m coke.mcp_http --db var/coke.sqlite3 --task-id <id> \
        --host 127.0.0.1 --port 8765
"""

from __future__ import annotations

import argparse
import hmac
import ipaddress
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable, Sequence

from starlette.applications import Starlette
from starlette.middleware import Middleware

TOKEN_ENV = "COKE_MCP_TOKEN"
TLS_CERT_ENV = "COKE_MCP_TLS_CERT"
TLS_KEY_ENV = "COKE_MCP_TLS_KEY"
MIN_TOKEN_LENGTH = 16
_LOOPBACK_NAMES = frozenset({"localhost", "127.0.0.1", "::1"})


class _BearerAuthMiddleware:
    """Pure-ASGI middleware requiring a valid bearer token.

    It is deliberately implemented on plain ASGI so that it can wrap the
    SDK's Starlette app without depending on SDK auth internals (which are
    OAuth2/OIDC oriented).
    """

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        authorization: str | None = None
        for name, value in scope.get("headers") or []:
            if name.lower() == b"authorization":
                authorization = value.decode("latin-1")
                break
        if not isinstance(authorization, str) or not authorization.startswith("Bearer "):
            await self._reject(send)
            return
        provided = authorization[len("Bearer ") :].strip()
        if not hmac.compare_digest(
            provided.encode("utf-8"), self.token.encode("utf-8")
        ):
            await self._reject(send)
            return
        await self.app(scope, receive, send)

    async def _reject(self, send: Any) -> None:
        body = b'{"error":"unauthorized"}'
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"www-authenticate", b"Bearer"),
                    (b"content-type", b"application/json"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


def read_token_file(path: str) -> str:
    """Read a bearer token from a file (surrounding whitespace stripped)."""
    try:
        data = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"Cannot read token file {path!r}: {exc}") from exc
    token = data.strip()
    if not token:
        raise SystemExit(f"Token file {path!r} is empty.")
    return token


def resolve_token(*, token: str | None = None, token_file: str | None = None) -> str:
    """Resolve the required bearer token: --token, --token-file, $COKE_MCP_TOKEN."""
    if token:
        return token
    if token_file:
        return read_token_file(token_file)
    env_token = os.environ.get(TOKEN_ENV)
    if env_token:
        return env_token
    raise SystemExit(
        "No bearer token: pass --token, --token-file or set " + TOKEN_ENV
    )


def check_token_strength(token: str, *, allow_short: bool = False) -> None:
    """Refuse a trivially guessable bearer token unless explicitly allowed."""
    if allow_short:
        return
    if len(token) < MIN_TOKEN_LENGTH:
        raise SystemExit(
            f"Bearer token must be at least {MIN_TOKEN_LENGTH} characters. Generate one "
            'with: python -c "import secrets; print(secrets.token_urlsafe(32))". '
            "Pass --allow-short-token only for a disposable local test."
        )


def is_loopback_host(host: str) -> bool:
    """True for 127.0.0.1, ::1 and localhost (the safe default bind)."""
    text = (host or "").strip()
    if not text:
        return False
    if text.lower() in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


def build_transport_security(
    allowed_hosts: Sequence[str] | None = None,
    allowed_origins: Sequence[str] | None = None,
) -> Any:
    """Build SDK transport-security settings, or ``None`` for SDK defaults.

    ``None`` keeps the SDK default: DNS-rebinding protection enabled with
    loopback-only Host headers. That is the right setting for the default
    ``127.0.0.1`` bind. A private wired link must list the Host header the
    laptop sends (for example ``coke-pi.local:8765``) or every request is
    rejected with 421.
    """
    hosts = [host for host in (allowed_hosts or ()) if host]
    origins = [origin for origin in (allowed_origins or ()) if origin]
    if not hosts and not origins:
        return None
    if not hosts:
        raise SystemExit("--allowed-origin also requires at least one --allowed-host.")
    from mcp.server.transport_security import TransportSecuritySettings

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )


def validate_serve_config(
    *,
    host: str,
    tls_certfile: str | None = None,
    tls_keyfile: str | None = None,
    allowed_hosts: Sequence[str] = (),
) -> None:
    """Refuse configurations that would expose the gateway without TLS.

    The safe default is a loopback bind with no TLS. Anything else must be
    deliberate: TLS is required off loopback, and the Host header the laptop
    uses must be listed so the SDK's DNS-rebinding check can pass.
    """
    if bool(tls_certfile) != bool(tls_keyfile):
        raise SystemExit("TLS requires both --tls-certfile and --tls-keyfile.")
    for flag, path in (
        ("--tls-certfile", tls_certfile),
        ("--tls-keyfile", tls_keyfile),
    ):
        if path and not Path(path).is_file():
            raise SystemExit(f"{flag} does not exist: {path!r}")
    if is_loopback_host(host):
        return
    if not [entry for entry in allowed_hosts if entry]:
        raise SystemExit(
            f"Refusing to bind {host!r} without --allowed-host. The MCP transport "
            "rejects unknown Host headers (DNS-rebinding protection). Pass the "
            "name the laptop uses, for example --allowed-host coke-pi.local:8765."
        )
    if not tls_certfile:
        raise SystemExit(
            f"Refusing to bind {host!r} without TLS. Configure --tls-certfile and "
            "--tls-keyfile. Nothing is exposed by the default loopback bind."
        )


def _wrap_server_lifespan(
    inner_lifespan: Callable[[Any], Any],
    gateway: Any,
    session_id: str,
    store: Any,
):
    """Reuse the SDK lifespan (MCP session manager) and close the COKE
    session and store when the server shuts down."""

    @asynccontextmanager
    async def lifespan(app: Any):
        async with inner_lifespan(app):
            try:
                yield
            finally:
                gateway.close_session(session_id)
                store.close()

    return lifespan


def build_http_app(
    db_path: str,
    task_id: str,
    token: str,
    *,
    allowed_hosts: Sequence[str] | None = None,
    allowed_origins: Sequence[str] | None = None,
) -> Starlette:
    """Build the authenticated Streamable HTTP Starlette app.

    Reuses ``coke.mcp_server.build_server`` (same three guarded tools,
    same trust boundary) and layers the SDK's ``streamable_http_app`` routes
    under a bearer-token ASGI middleware.
    """
    from .mcp_server import build_server

    transport_security = build_transport_security(allowed_hosts, allowed_origins)
    server, gateway, session_id, store = build_server(
        db_path, task_id, transport_security=transport_security
    )
    inner = server.streamable_http_app()
    lifespan = _wrap_server_lifespan(
        inner.router.lifespan_context, gateway, session_id, store
    )
    return Starlette(
        routes=inner.routes,
        middleware=[Middleware(_BearerAuthMiddleware, token=token)],
        lifespan=lifespan,
    )


def serve_http(
    app: Starlette,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    tls_certfile: str | None = None,
    tls_keyfile: str | None = None,
) -> None:
    """Serve a Starlette app with uvicorn (default bind: 127.0.0.1)."""
    import uvicorn

    kwargs: dict[str, Any] = {}
    if tls_certfile:
        kwargs["ssl_certfile"] = tls_certfile
        kwargs["ssl_keyfile"] = tls_keyfile
    uvicorn.run(app, host=host, port=port, log_level="info", **kwargs)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m coke.mcp_http",
        description=(
            "COKE gateway MCP server over Streamable HTTP. Requires the mcp "
            "package (pip install -e .[mcp])."
        ),
    )
    parser.add_argument("--db", required=True, help="Path to the SQLite store.")
    parser.add_argument(
        "--task-id", required=True, help="Trusted task id (bound at startup)."
    )
    parser.add_argument(
        "--host", default="127.0.0.1", help="Bind address (default 127.0.0.1)."
    )
    parser.add_argument(
        "--port", type=int, default=8765, help="Bind port (default 8765)."
    )
    parser.add_argument(
        "--token", default=None, help="Bearer token (skipped if --token-file or $COKE_MCP_TOKEN is set)."
    )
    parser.add_argument(
        "--token-file", default=None, help="File containing the bearer token."
    )
    parser.add_argument(
        "--tls-certfile",
        default=None,
        help=f"TLS certificate chain in PEM form (or ${TLS_CERT_ENV}).",
    )
    parser.add_argument(
        "--tls-keyfile",
        default=None,
        help=f"TLS private key in PEM form (or ${TLS_KEY_ENV}).",
    )
    parser.add_argument(
        "--allowed-host",
        action="append",
        default=[],
        metavar="HOST[:PORT]",
        help=(
            "Host header the laptop sends; repeatable. Required for a non-loopback "
            "bind. Use a wildcard port form such as coke-pi.local:* when unsure."
        ),
    )
    parser.add_argument(
        "--allowed-origin",
        action="append",
        default=[],
        metavar="ORIGIN",
        help="Optional Origin header to allow (repeatable). Browsers only.",
    )
    parser.add_argument(
        "--allow-short-token",
        action="store_true",
        help="Permit a bearer token shorter than 16 characters (disposable tests only).",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    token = resolve_token(token=args.token, token_file=args.token_file)
    check_token_strength(token, allow_short=args.allow_short_token)
    tls_certfile = args.tls_certfile or os.environ.get(TLS_CERT_ENV) or None
    tls_keyfile = args.tls_keyfile or os.environ.get(TLS_KEY_ENV) or None
    validate_serve_config(
        host=args.host,
        tls_certfile=tls_certfile,
        tls_keyfile=tls_keyfile,
        allowed_hosts=args.allowed_host,
    )
    app = build_http_app(
        args.db,
        args.task_id,
        token,
        allowed_hosts=args.allowed_host,
        allowed_origins=args.allowed_origin,
    )
    serve_http(
        app,
        host=args.host,
        port=args.port,
        tls_certfile=tls_certfile,
        tls_keyfile=tls_keyfile,
    )


if __name__ == "__main__":
    main()
