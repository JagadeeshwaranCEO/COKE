"""Local OpenAI-compatible proxy for Google's Gemini OpenAI endpoint.

Run from the repository root:

    python test/model_proxy.py

The proxy listens on http://127.0.0.1:8787/v1 (loopback only), reads the API
key from the ignored file ``test/.google-api-key`` (or ``GOOGLE_API_KEY``),
and forwards OpenAI Chat Completions requests to
``https://generativelanguage.googleapis.com/v1beta/openai``.

The key is never written to logs or responses. To point the demo at Ollama's
OpenAI-compatible endpoint later, just change the client base URL.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
DEFAULT_KEY_FILE = HERE / ".google-api-key"
DEFAULT_UPSTREAM = "https://generativelanguage.googleapis.com/v1beta/openai"
DEFAULT_MODEL = "gemma-4-31b-it"
MODEL_ALIASES = {
    "gemma-4-31b",
    "gemma-4-31b-it",
    "gemma-4-26b-a4b-it",
    "gemma-4-31B",
    "gemma",
    "gemma-4",
}
MAX_BODY = 4 * 1024 * 1024


def load_api_key(path: Path) -> str:
    env = os.environ.get("GOOGLE_API_KEY", "").strip()
    if env:
        return env
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    return ""


class ProxyState:
    def __init__(self, upstream: str, key: str, model: str, timeout: float):
        self.upstream = upstream.rstrip("/")
        self.key = key
        self.model = model
        self.timeout = timeout

    def redact(self, text: str) -> str:
        if self.key:
            return text.replace(self.key, "[redacted]")
        return text


def make_handler(state: ProxyState):
    class Handler(BaseHTTPRequestHandler):
        server_version = "COKE-ModelProxy/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:
            # Never log headers or bodies; only method/path/status.
            sys.stderr.write(f"[proxy] {fmt % args}\n")
            sys.stderr.flush()

        def _send(self, code: int, payload: Any, content_type: str = "application/json") -> None:
            raw = (
                payload
                if isinstance(payload, bytes)
                else json.dumps(payload, ensure_ascii=False).encode("utf-8")
            )
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _upstream_request(
            self, method: str, path: str, body: dict[str, Any] | None = None
        ) -> tuple[int, bytes, str]:
            if not state.key:
                return (
                    503,
                    json.dumps(
                        {
                            "error": {
                                "message": "No API key loaded. Set GOOGLE_API_KEY or create test/.google-api-key."
                            }
                        }
                    ).encode("utf-8"),
                    "application/json",
                )
            headers = {
                "Authorization": "Bearer " + state.key,
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
            data = None
            if body is not None:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                state.upstream + path, data=data, headers=headers, method=method
            )
            # Google's preview endpoint occasionally returns transient 503s
            # under load. Retry only idempotent/transient failures; never log
            # headers or the API key.
            last: tuple[int, bytes, str] | None = None
            for attempt in range(6):
                try:
                    with urllib.request.urlopen(req, timeout=state.timeout) as response:
                        return (
                            response.status,
                            response.read(),
                            response.headers.get("Content-Type", "application/json"),
                        )
                except urllib.error.HTTPError as exc:
                    raw = exc.read()
                    try:
                        text = raw.decode("utf-8", errors="replace")
                    except Exception:
                        text = "{}"
                    text = state.redact(text)
                    last = (exc.code, text.encode("utf-8"), "application/json")
                    if exc.code not in (429, 500, 502, 503, 504) or attempt == 5:
                        return last
                    delay = min(2.0 * (2**attempt), 20.0)
                    time.sleep(delay)
                except Exception as exc:
                    message = state.redact(f"{type(exc).__name__}: {exc}")
                    last = (
                        502,
                        json.dumps(
                            {"error": {"message": f"Upstream request failed: {message}"}}
                        ).encode("utf-8"),
                        "application/json",
                    )
                    if attempt == 5:
                        return last
                    time.sleep(min(2.0 * (2**attempt), 20.0))
            assert last is not None
            return last

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/health":
                self._send(
                    200,
                    {
                        "ok": True,
                        "service": "coke-model-proxy",
                        "upstream": state.upstream,
                        "default_model": state.model,
                        "api_key_loaded": bool(state.key),
                    },
                )
                return
            if path == "/":
                self._send(
                    200,
                    {
                        "service": "coke-model-proxy",
                        "openai_base_url": "/v1",
                        "chat_completions": "/v1/chat/completions",
                        "models": "/v1/models",
                    },
                )
                return
            if path in ("/v1/models", "/models"):
                code, raw, ctype = self._upstream_request("GET", "/models")
                self._send(code, raw, ctype)
                return
            self._send(404, {"error": {"message": "Not found"}})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path not in ("/v1/chat/completions", "/chat/completions"):
                self._send(404, {"error": {"message": "Not found"}})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if length <= 0 or length > MAX_BODY:
                self._send(413, {"error": {"message": "Invalid or oversized request body"}})
                return
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
            except Exception:
                self._send(400, {"error": {"message": "Invalid JSON body"}})
                return
            if not isinstance(payload, dict):
                self._send(400, {"error": {"message": "Body must be a JSON object"}})
                return
            if payload.get("stream"):
                self._send(
                    400,
                    {"error": {"message": "Streaming is not supported by this local proxy"}},
                )
                return
            model = payload.get("model") or state.model
            # Normalise common client aliases to the configured Gemma model.
            if isinstance(model, str) and model in MODEL_ALIASES:
                model = state.model
            if isinstance(model, str) and model.startswith("models/"):
                model = model.split("/", 1)[1]
            payload["model"] = model
            payload["stream"] = False
            code, raw, ctype = self._upstream_request("POST", "/chat/completions", payload)
            self._send(code, raw, ctype)

        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(204)
            self.send_header("Allow", "GET, POST, OPTIONS")
            self.end_headers()

    return Handler


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--upstream", default=os.environ.get("MODEL_PROXY_UPSTREAM", DEFAULT_UPSTREAM))
    parser.add_argument("--key-file", default=str(DEFAULT_KEY_FILE))
    parser.add_argument("--model", default=os.environ.get("MODEL_PROXY_MODEL", DEFAULT_MODEL))
    parser.add_argument("--timeout", type=float, default=150.0)
    args = parser.parse_args()

    key = load_api_key(Path(args.key_file))
    state = ProxyState(args.upstream, key, args.model, args.timeout)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(state))
    print(
        json.dumps(
            {
                "listening": f"http://{args.host}:{args.port}/v1",
                "upstream": state.upstream,
                "default_model": state.model,
                "api_key_loaded": bool(key),
            }
        ),
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
