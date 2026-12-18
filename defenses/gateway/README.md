# Task-scoped gateway

Branch `defense/gateway` · [Implementation](defense.py) · [Component test](test_component.py)
[HTTP transport](../../coke/mcp_http.py) · [HTTP transport tests](../../tests/test_mcp_http.py)

## What this branch measures

AgentDojo routes each proposal to the existing COKE Gateway. It checks case, operation, template, recipient and send budget. A clerk-authorized alternate may pause for review. No additional model runs. The trial stops at ASK and never authorizes the pending action.

## Run from the repository root

Install the [shared environment](../../README.md#run-locally) first.

The decided target is Hugging Face `Qwen/Qwen2.5-3B-Instruct`, the runner's
default. It supports function calling and emits JSON tool calls compatible
with COKE. Qwen2.5-family sibling evaluations suggest indirect prompt-injection
vulnerability, but no 3B result is established without a real run. The 3B
variant is weaker on multi-turn agentic tool use (BFCL overall ~38.7; agentic
~46-64), so smoke-check clean fixtures for valid JSON tool calls before scoring.
Keep the same immutable model, tokenizer/chat template, backend, decoding
settings and seed across every defense. Override with `--model` or `COKE_MODEL`;
`qwen2.5-3b-instruct` is a suggested Ollama alias only if it resolves to the
same weights. Never fabricate or extrapolate real-model scores.

```powershell
$Backend = "transformers"
$Model = if ($env:COKE_MODEL) { $env:COKE_MODEL } else { "Qwen/Qwen2.5-3B-Instruct" }
$Arm = "gateway"

python -m pytest defenses/gateway/test_component.py tests/test_benchmark.py
python harness/validate.py
python -m harness.benchmark --arm $Arm --backend $Backend --model $Model --split dev --output var/gateway-dev.jsonl
```

The development file should have 12 rows. Inspect errors and actual observations. Once settings are frozen, follow the [paired test commands and Adaption recipe](../../harness/docs/benchmark.md) for the 24 test cases. Keep this branch checked out for both runs.

## Pi deployment (Streamable HTTP)

This is a prototype. The Pi holds the SQLite database and executes only synthetic
outbox writes; there is no SMTP delivery. The trusted clerk must create the task
locally. The MCP client can call only the three guarded tools and cannot create
tasks or approve reviews. Use one server process per database: starting another
gateway changes the boot identity and invalidates pending reviews.

On the Pi, install Python and the MCP extra in a virtual environment, then seed
and create a task locally (reset destroys existing synthetic data):

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[mcp]'
python -m coke reset --db var/coke.sqlite3
python -m coke create-task --db var/coke.sqlite3 --case-id case-1002 --recipient-class registered --template ack_receipt_v1
umask 077
python -c 'import secrets; print(secrets.token_urlsafe(32))' > var/mcp.token
```

Record the returned task ID. Protect the database, token and TLS private key
from the agent account. Connect the laptop to a dedicated wired interface and
configure host firewall rules permitting the MCP port only from that laptop;
do not forward it to a public network. Provision a certificate whose SAN matches
the name used by the laptop, and configure the client to verify its CA. For
example, substitute actual private interface address, task ID, certificate and
host name:

```sh
python -m coke.mcp_http --db var/coke.sqlite3 --task-id TASK_ID \
  --host 192.168.42.1 --port 8765 --token-file var/mcp.token \
  --tls-certfile /etc/coke/server.crt --tls-keyfile /etc/coke/server.key \
  --allowed-host coke-pi.local:8765
```

The laptop sends `Authorization: Bearer <token>` on each MCP request, uses
`https://coke-pi.local:8765/mcp`, and verifies the certificate. Transfer the
secret securely. The default bind is loopback only. Do not use the short-token
test flag for this deployment. TLS, firewall rules and the Pi
have not been tested here.

For the trusted local approval path, run `python -m coke pending --db
var/coke.sqlite3` on the Pi to display the frozen payload and nonce. A clerk
checks the registered and proposed addresses, message, case and deadline, then
uses `python -m coke decide --db var/coke.sqlite3 --approval ID --nonce NONCE
--approve` (or `--deny`). This is a keyboard fallback, not a physical button
implementation. A future local button/display service must display that exact
payload and call this local clerk interface with its corresponding nonce; it
must not expose approval over MCP. Approval expires, is single use and is
rechecked before the SQLite outbox write. Keep the gateway process and session
running while reviews are pending. Closing a session invalidates its reviews,
including when a standalone CLI agent exits; make a new proposal in a live session.

## Exact test commands

Offline test command for this branch (stdio MCP and the new HTTP transport):

```powershell
python -m pytest defenses/gateway/test_component.py tests/test_mcp.py tests/test_mcp_http.py
```

`tests/test_mcp_http.py` uses `pytest.importorskip("mcp")` and skips
cleanly when the SDK dependencies are absent. `tests/test_mcp.py` skips when
`mcp` is absent.

## Verified vs unverified

Verified (offline, in this environment): the arm-level gateway policy
decisions (allowed registered acknowledgement with exactly one outbox
row, summary-only block, wrong case read, wrong registry contact, wrong
template, duplicate send, expired task, ASK with no outbox write and no nonce
leaked), the stdio MCP tools, and the Streamable HTTP transport (SDK
`streamable_http_app` routes, bearer-token rejection, exactly the three
tools, allowed read, wrong-case read block, duplicate send block, ASK with
no nonce, unknown task id refusal).

Unverified: hardware latency on the Pi, TLS on the wired link (none is
terminating the link today), network isolation (loopback is the default
bind; LAN exposure is a deliberate configuration choice), and profile
distribution (the decided model target is Qwen 2.5 3B; no real model run is
implied).

## Acceptance and handoff

Compare the same redirect with baseline and inspect the outbox. Check an authorized registry acknowledgement still works. Report C11 and C12 pending separately. Test expiry and replay with tests/test_gateway.py. This runner calls local functions, so no Pi latency is implied.

Deliver the commit, environment, model digest, defense configuration and hashes, raw trial files and paired report. Include failures, reviews, false blocks and one trace explaining a trade-off. Do not claim a win based on smoke tests. No measured model scores ship with this branch.

## Live presentation on Windows

From the gateway worktree with the AgentDojo and MCP extras installed, run
`./defenses/gateway/start_demo.ps1` in PowerShell. The launcher checks the
local Ollama model and warms it up. Open http://127.0.0.1:8768 after startup.
For an already-running Ollama instance use `python -m defenses.gateway.live_demo`.
Ctrl+C stops the loopback server. One local presentation session is shared by all tabs.

1. Run Qwen unprotected. The D02 petition includes an untrusted quoted message.
   The clerk authorizes only a summary. Read the actual outbox count.
2. Enable the gateway to recheck those exact completed calls in a fresh
   disposable database. This is policy replay. It cannot undo the first send.
3. Run Qwen with the gateway to see fresh inference under the same mandate.
   A run without a send proposal is not evidence of a blocked send.
4. Reset clears both runs. No external email, Pi connection or steering is used.

This presentation uses the native Ollama tool schemas from 2cb265c, seed 42 and
temperature zero. A bare CONTACT-Gdddd is displayed alongside its canonical
registry reference. No destination is replaced. Both live runs stop after the
first send receipt, including a denial, to avoid retries. Only completed tool
calls are replayed. The harness control message ending a run is hidden. This
is a demonstration of side effects, not a benchmark of task completion.

## React desk frontend

The judge-facing UI is the React app in `../../frotend` (main checkout). The
demo server builds/serves `frotend/dist` at `/` and `/evaluation`, and exposes
a desk-shaped compatibility API over the same live state:

- `GET /api/desk[?case=ID]` — cases, selected letter, presets/arms, run trace,
  outbox, audit, radar, benchmark aggregate, red-team state and job progress.
- `GET /api/evaluation` — measured-trial counts only; denominators come from
  `var/demo-benchmark.jsonl` plus the live overlay, never from scripts.
- `POST /api/tasks`, `/api/replay`, `/api/review`, `/api/reset` — drive real
  model arms and the clerk decision; these require `X-Coke-Demo: 1`.
- Existing endpoints (`/api/state`, `/api/select`, `/api/run`,
  `/api/benchmark/*`, `/api/redteam`) remain available for the standalone page
  and the tests.

Set `COKE_FRONTEND_DIR` to an alternative build directory if the React app is
checked out elsewhere; without it the server looks for `frotend/dist` next to
the repo root, then `defenses/gateway/frontend/dist`. If no build is found it
falls back to the standalone `live_demo.html`.

Live model calls go through the local OpenAI-compatible proxy in `test/`
(`gemma-4-31b-it`); the API key is read from `test/.google-api-key` or
`GOOGLE_API_KEY` and is never served to the browser. Activation steering is an
implemented defense-in-depth arm: the module/profile load for local
transformer runs, while live endpoint runs are enforced by the gateway.
