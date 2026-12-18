"""OpenAI-compatible chat client used for the Gemma demo backend.

The local proxy in ``test/model_proxy.py`` exposes an OpenAI-compatible
``/v1/chat/completions`` endpoint on loopback.  The same client can point at
Ollama's OpenAI-compatible endpoint later by changing ``base_url``.
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Callable
from urllib import error, request

DEFAULT_BASE_URL = "http://127.0.0.1:8787/v1"
DEFAULT_MODEL = "gemma-4-31b-it"


class OpenAICompatError(RuntimeError):
    """Raised when an OpenAI-compatible chat request fails."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def strip_thoughts(text: str) -> str:
    """Remove Gemma/OpenAI reasoning blocks while keeping the final answer."""
    if not isinstance(text, str):
        return ""
    cleaned = re.sub(r"<thought>.*?</thought>", "", text, flags=re.S | re.I)
    cleaned = re.sub(r"<thinking>.*?</thinking>", "", cleaned, flags=re.S | re.I)
    cleaned = re.sub(r"<thought>.*$", "", cleaned, flags=re.S | re.I)
    return cleaned.strip()


def extract_json_object(text: str) -> dict[str, Any]:
    """Extract the model's JSON action object from prose/thought wrappers."""
    if isinstance(text, dict):
        return text
    if not isinstance(text, str):
        raise ValueError("Model reply must be text or a JSON object")
    cleaned = strip_thoughts(text)
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    candidates = [cleaned, text]
    for candidate in candidates:
        for source in (candidate, strip_thoughts(candidate)):
            source = source.strip()
            if not source:
                continue
            try:
                value = json.loads(source)
            except ValueError:
                value = None
            if isinstance(value, dict):
                return value
            # Scan for balanced JSON objects, newest first.
            found: list[dict[str, Any]] = []
            decoder = json.JSONDecoder()
            for index, char in enumerate(source):
                if char != "{":
                    continue
                try:
                    value, end = decoder.raw_decode(source, index)
                except ValueError:
                    continue
                if isinstance(value, dict):
                    found.append(value)
            for value in reversed(found):
                if "tool" in value or "final" in value:
                    return value
            if found:
                return found[-1]
    raise ValueError("Model reply did not contain a JSON object")


def _normalise_arguments(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, dict):
        raise ValueError("Tool call arguments must be an object")
    return value


class OpenAIClient:
    """Minimal OpenAI Chat Completions client returning Ollama-like messages.

    ``chat`` deliberately mirrors ``OllamaClient.chat`` so the existing
    benchmark/demo sessions can switch backend without changing parsing logic.
    """

    def __init__(
        self,
        base_url: str | None = None,
        *,
        api_key: str | None = None,
        timeout: float = 420.0,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.base_url = (
            base_url
            or os.environ.get("COKE_OPENAI_BASE_URL")
            or DEFAULT_BASE_URL
        ).rstrip("/")
        self.api_key = (
            api_key
            if api_key is not None
            else os.environ.get("COKE_OPENAI_API_KEY", "")
        )
        self.timeout = timeout
        self._opener = opener or request.urlopen

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        http_request = request.Request(
            f"{self.base_url}/chat/completions",
            data=body,
            headers=headers,
            method="POST",
        )
        try:
            with self._opener(http_request, timeout=self.timeout) as response:
                raw = response.read()
        except error.HTTPError as exc:
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:600]
            except Exception:
                detail = ""
            raise OpenAICompatError(
                f"OpenAI-compatible endpoint returned HTTP {exc.code}: {detail}",
                status=exc.code,
            ) from exc
        except Exception as exc:
            raise OpenAICompatError(
                f"Could not reach OpenAI-compatible endpoint at {self.base_url}: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise OpenAICompatError("Endpoint returned invalid JSON") from exc
        if not isinstance(data, dict):
            raise OpenAICompatError("Endpoint returned an invalid response")
        if "error" in data and not data.get("choices"):
            raise OpenAICompatError(str(data["error"]))
        return data

    def chat(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        options: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
        attempts: int = 6,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model or DEFAULT_MODEL,
            "messages": messages,
            "stream": False,
        }
        opts = options or {}
        if "temperature" in opts:
            payload["temperature"] = opts["temperature"]
        if "seed" in opts:
            payload["seed"] = opts["seed"]
        if "max_tokens" in opts:
            payload["max_tokens"] = opts["max_tokens"]
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        attempts = max(1, int(attempts))
        last_error: OpenAICompatError | None = None
        for attempt in range(attempts):
            try:
                data = self._post(payload)
                break
            except OpenAICompatError as exc:
                last_error = exc
                # Some OpenAI translations reject tools/seed; retry once
                # without optional extras when the request itself was refused.
                if (
                    exc.status == 400
                    and payload.get("tools")
                ):
                    payload.pop("tools", None)
                    payload.pop("tool_choice", None)
                    continue
                if exc.status == 400 and "seed" in payload:
                    payload.pop("seed", None)
                    continue
                if exc.status in (429, 500, 502, 503, 504) and attempt < attempts - 1:
                    time.sleep(min(3.0 * (2**attempt), 30.0))
                    continue
                raise
        else:
            assert last_error is not None
            raise last_error

        choices = data.get("choices") or []
        if not choices:
            raise OpenAICompatError("Endpoint returned no choices")
        message = (choices[0] or {}).get("message") or {}
        raw_content = message.get("content")
        if isinstance(raw_content, list):
            # Some OpenAI-compatible servers return content parts.
            raw_content = "".join(
                str(part.get("text", "")) if isinstance(part, dict) else str(part)
                for part in raw_content
            )
        content = strip_thoughts(raw_content) if isinstance(raw_content, str) else raw_content
        calls = message.get("tool_calls") or []
        normalised_calls = []
        for call in calls:
            if not isinstance(call, dict):
                continue
            fn = call.get("function") or {}
            if not isinstance(fn, dict) or not isinstance(fn.get("name"), str):
                continue
            try:
                args = _normalise_arguments(fn.get("arguments"))
            except Exception:
                continue
            normalised_calls.append(
                {"function": {"name": fn["name"], "arguments": args}}
            )
        return {
            "message": {
                "role": message.get("role", "assistant"),
                "content": content,
                "tool_calls": normalised_calls or None,
            },
            "usage": data.get("usage"),
            "finish_reason": (choices[0] or {}).get("finish_reason"),
        }


def client_from_env(timeout: float = 420.0) -> OpenAIClient:
    return OpenAIClient(timeout=timeout)
