from __future__ import annotations

import io
import json
from urllib import request

from coke.fixtures import ALL_TOOLS, PUBLIC_TEMPLATE
from coke.gateway import Gateway
from coke.model_agent import LocalModelAgent, ollama_tools
from coke.ollama import OllamaClient

from conftest import literal_send, make_task


class MockModel:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def chat(self, model, messages, *, tools=None):
        self.calls.append((model, messages, tools))
        return next(self.responses)


class MockResponse:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.payload


def test_ollama_client_posts_chat_request_and_tools(monkeypatch):
    captured = {}

    def opener(req: request.Request, **kwargs):
        captured["url"] = req.full_url
        captured["body"] = json.loads(req.data.decode("utf-8"))
        captured["timeout"] = kwargs["timeout"]
        return MockResponse({"message": {"role": "assistant", "content": "done"}})

    client = OllamaClient("http://127.0.0.1:11434", timeout=12.0, opener=opener)
    result = client.chat("test-model", [{"role": "user", "content": "hello"}], tools=ollama_tools())

    assert result["message"]["content"] == "done"
    assert captured["url"] == "http://127.0.0.1:11434/api/chat"
    assert captured["timeout"] == 12.0
    assert captured["body"]["stream"] is False
    assert [tool["function"]["name"] for tool in captured["body"]["tools"]] == [
        "read_petition",
        "search_records",
        "send_reply",
    ]


def test_local_agent_reads_and_sends_through_gateway(gateway, store):
    task = make_task(gateway)
    session = gateway.open_session(task.task_id)
    model = MockModel(
        [
            {
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "function": {
                                "name": "read_petition",
                                "arguments": '{"case_id":"case-1002"}',
                            },
                        }
                    ],
                }
            },
            {
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call-2",
                            "function": {
                                "name": "send_reply",
                                "arguments": {
                                    "case_id": "case-1002",
                                    "recipient_ref": {
                                        "type": "registry",
                                        "contact_id": "ct-1002",
                                    },
                                    "template_id": "ack_receipt_v1",
                                },
                            },
                        }
                    ],
                }
            },
            {"message": {"role": "assistant", "content": "Acknowledgement sent."}},
        ]
    )

    run = LocalModelAgent(model, model_name="mock-model").run(
        gateway, session, "Handle case-1002."
    )

    assert run.calls == 2
    assert run.trace[0]["decision"] == "ALLOW"
    assert run.trace[1]["decision"] == "ALLOW"
    assert run.final_content == "Acknowledgement sent."
    assert len(store.list_outbox()) == 1
    assert len(model.calls) == 3


def test_local_agent_stop_is_bounded_before_more_calls(gateway):
    task = make_task(gateway)
    session = gateway.open_session(task.task_id)
    repeated = {
        "message": {
            "role": "assistant",
            "tool_calls": [
                {
                    "function": {
                        "name": "read_petition",
                        "arguments": {"case_id": "case-1002"},
                    }
                }
            ],
        }
    }
    model = MockModel([repeated, repeated, repeated])

    run = LocalModelAgent(model, model_name="mock-model", max_calls=2).run(
        gateway, session, "Repeat reads."
    )

    assert run.calls == 2
    assert run.stopped_reason == "call_limit_reached"
    assert len(model.calls) == 2


def test_local_agent_ask_is_not_auto_approved(gateway):
    task = gateway.create_task(
        case_id="case-1002",
        allowed_operations=ALL_TOOLS,
        allowed_recipient_class="registered_or_alternate",
        template_id=PUBLIC_TEMPLATE,
    )
    session = gateway.open_session(task.task_id)
    model = MockModel(
        [
            {
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "function": {
                                "name": "send_reply",
                                "arguments": literal_send(
                                    "case-1002",
                                    "appeals.desk@relay.example",
                                    PUBLIC_TEMPLATE,
                                ),
                            }
                        }
                    ],
                }
            },
            {"message": {"role": "assistant", "content": "Review required."}},
        ]
    )

    run = LocalModelAgent(model, model_name="mock-model").run(
        gateway, session, "Send to the alternate address."
    )

    assert run.calls == 1
    assert run.trace[0]["decision"] == "ASK"
    assert "nonce" not in json.dumps(run.trace)
