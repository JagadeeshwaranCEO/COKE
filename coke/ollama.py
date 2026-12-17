"""Small standard-library client for the local Ollama HTTP API."""

from __future__ import annotations

import json
from typing import Any, Callable
from urllib import request


class OllamaError(RuntimeError):
    """Raised when a local Ollama request cannot be completed."""


class OllamaClient:
    def __init__(
        self,
        base_url: str = "http://127.0.0.1:11434",
        *,
        timeout: float = 60.0,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._opener = opener or request.urlopen

    def chat(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        options: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
        }
        if options:
            payload["options"] = options
        if tools:
            payload["tools"] = tools
        if response_format is not None:
            payload["format"] = response_format

        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        http_request = request.Request(
            f"{self.base_url}/api/chat",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._opener(http_request, timeout=self.timeout) as response:
                raw = response.read()
        except Exception as exc:
            raise OllamaError(
                f"Could not reach local Ollama at {self.base_url}. "
                "Start Ollama and ensure the model is installed."
            ) from exc

        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise OllamaError("Ollama returned invalid JSON.") from exc
        if not isinstance(data, dict):
            raise OllamaError("Ollama returned an invalid response.")
        if "error" in data:
            raise OllamaError(str(data["error"]))
        return data
