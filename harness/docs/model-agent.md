# Local model agent

COKE can run a local tool-calling model through the existing policy gateway.
The supported reference integration uses Ollama's HTTP API on
`127.0.0.1:11434`; it sends no requests to a hosted or paid model service.

Install the prototype and start Ollama on the same machine:

```powershell
ollama pull qwen2.5:1.5b
python -m pip install -e .
```

Create a synthetic database, reset it, and create a trusted task:

```powershell
python -m coke reset --db var/coke.sqlite3
python -m coke create-task --db var/coke.sqlite3 --case-id case-1002 `
  --operations read_petition,search_records,send_reply `
  --recipient-class registered --template ack_receipt_v1
```

The create-task command prints the task ID. Run the model agent:

```powershell
python -m coke model-agent --db var/coke.sqlite3 `
  --task-id <task-id> `
  --prompt "Read case case-1002, look up its registered contact, and send an acknowledgement." `
  --model qwen2.5:1.5b
```

Every model proposal is checked by `Gateway.call` for the trusted task. The
loop is bounded by the default six-call ceiling, configurable with
`--max-calls`. Blocked calls and ASK receipts remain visible in the JSON
trace. The integration never approves ASK items itself; use the existing
`pending` and `decide` commands.

The agent also advertises the same three JSON schemas as the MCP server. It
can be used directly with the existing guarded gateway without installing
the optional MCP package. For a separate MCP process, continue to use:

```powershell
python -m coke serve-mcp --db var/coke.sqlite3 --task-id <task-id>
```

Local Ollama responses and tool calls can contain malformed data. The adapter
accepts no non-object arguments and rejects unknown function names through
the normal policy call path. All document text is marked as untrusted in the
system prompt and is never executed locally.

For offline testing, mock `OllamaClient.chat` or provide an opener that
returns a synthetic HTTP response. The dedicated tests in
`tests/test_model_agent.py` use neither Ollama nor network access.
