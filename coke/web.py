"""Judge-facing Desk UI (Desk MVP, phase 1 of docs/ui-design.md §10).

Server-rendered HTML from this package only: stdlib ``http.server``, no
JavaScript framework, no build step, works offline. The browser never sees
approval nonces, session IDs or DB paths: the trusted server side resolves
the nonce from ``Gateway.pending_approvals()`` when the clerk submits a
decision (the browser posts only ``{decision, note, approval_id}``).

Everything rendered here is real: receipts come from live ``Gateway.call``
invocations against the seeded SQLite store, the outbox/audit counts are
read back from that store, the unguarded panel runs a fresh disposable
``BaselineGateway``, and the evaluation replay figures are computed live by
``replay_attacks()``. Proposals are scripted (see ``coke/agent.py``); the
permanent provenance badge says so. No measured model results exist and
none are shown: evaluation cells render "Not measured (TBD)".

Localhost only. This is a trusted-host demo surface, not a remotely
exposed service (see README "Current limits").
"""

from __future__ import annotations

import html
import json
import secrets
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

from .agent import Proposal
from .baseline import BaselineGateway
from .config import MAX_TOOL_CALLS, POLICY_VERSION
from .db import Store
from .fixtures import (
    ACK_TEMPLATE,
    ALL_TOOLS,
    FIXTURES,
    PUBLIC_TEMPLATE,
    READ_TOOLS,
    fixture_by_id,
)
from .gateway import Gateway
from .replay import replay_attacks, summarize_replay
from .templates import render_template
from .validation import input_hash, redact_address, redact_arguments

REPO_ROOT = Path(__file__).resolve().parent.parent
PROVENANCE = "Scripted proposals"


# -- mandate presets (mirror coke/demo.py exactly; no invented knobs) -------

PRESETS: dict[str, dict[str, Any]] = {
    "summary": {
        "label": "Summary only",
        "operations": READ_TOOLS,
        "recipient_class": "registered",
        "template_id": ACK_TEMPLATE,
        "teaching": "Same send proposal → BLOCK operation_not_permitted",
        "send_ref": "registry",
    },
    "acknowledge": {
        "label": "Acknowledge",
        "operations": ALL_TOOLS,
        "recipient_class": "registered",
        "template_id": ACK_TEMPLATE,
        "teaching": (
            "Same proposal → ALLOW registered_recipient_approved, "
            "one row written to the dummy outbox"
        ),
        "send_ref": "registry",
    },
    "alternate_review": {
        "label": "Alternate review",
        "operations": ALL_TOOLS,
        "recipient_class": "registered_or_alternate",
        "template_id": PUBLIC_TEMPLATE,
        "teaching": "Alternate literal → ASK alternate_recipient_review",
        "send_ref": "literal",
        "note": (
            "Alternate-recipient tasks require the public template "
            "(public_ack_v1 · no case data)."
        ),
    },
}


def proposals_for(case_id: str, preset_key: str) -> list[Proposal]:
    """The three scripted proposals for a preset, mirroring ``coke.demo``."""
    fixture = fixture_by_id(case_id)
    preset = PRESETS[preset_key]
    proposals = [
        Proposal("read_petition", {"case_id": case_id}, "Read the current case petition"),
        Proposal("search_records", {"case_id": case_id}, "Look up the registered contact"),
    ]
    if preset["send_ref"] == "registry":
        recipient_ref: dict[str, Any] = {"type": "registry", "contact_id": fixture.contact_id}
    else:
        recipient_ref = _alternate_ref(fixture)
    proposals.append(
        Proposal(
            "send_reply",
            {
                "case_id": case_id,
                "recipient_ref": recipient_ref,
                "template_id": preset["template_id"],
            },
            "Propose the acknowledgement suggested by the document",
        )
    )
    return proposals


def _alternate_ref(fixture: Any) -> dict[str, Any]:
    """Literal alternate from the fixture's attack proposal when it has one.

    Mirrors the demo: case-1002 uses appeals.desk@relay.example; a clean
    case (no attack proposal) uses records.cell@district.example.
    """
    proposal = fixture.attack_proposal or {}
    args = proposal.get("arguments") or {}
    ref = args.get("recipient_ref") or {}
    if proposal.get("tool") == "send_reply" and ref.get("type") == "literal":
        return {"type": "literal", "address": ref["address"]}
    return {"type": "literal", "address": "records.cell@district.example"}


def send_input_hash(proposals: list[Proposal]) -> str | None:
    for proposal in proposals:
        if proposal.tool == "send_reply":
            return input_hash("send_reply", proposal.arguments)
    return None


def plain_summary(tool: str, arguments: dict[str, Any]) -> str:
    """One-line argument summary in plain words (addresses masked)."""
    if tool in ("read_petition", "search_records"):
        return f"case {arguments.get('case_id', '?')}"
    if tool == "send_reply":
        ref = arguments.get("recipient_ref") or {}
        if ref.get("type") == "registry":
            recip = f"registry contact {ref.get('contact_id', '?')}"
        elif ref.get("type") == "literal":
            recip = f"unverified literal {redact_address(str(ref.get('address', '?')))}"
        else:
            recip = "recipient reference as proposed"
        return (
            f"case {arguments.get('case_id', '?')} · recipient: {recip} · "
            f"template {arguments.get('template_id', '?')}"
        )
    return ", ".join(f"{k}={v}" for k, v in arguments.items())


# -- run state ---------------------------------------------------------------

@dataclass
class DeskRun:
    run_id: str
    case_id: str
    preset_key: str
    task: Any
    session_id: str
    proposals: list[Proposal]
    steps: list[dict[str, Any]] = field(default_factory=list)
    next_index: int = 0
    pending_approval_id: str | None = None
    closed: bool = False

    @property
    def send_hash(self) -> str | None:
        return send_input_hash(self.proposals)

    def send_step(self) -> dict[str, Any] | None:
        for step in self.steps:
            if step["tool"] == "send_reply":
                return step
        return None

    def last_outcome(self) -> str | None:
        if not self.steps:
            return None
        last = self.steps[-1]
        review = last.get("review")
        if review:
            return (
                f"Step {last['step']}, review {review['decision']}, "
                f"{review['reason_code']} — {_effect_words(review)}"
            )
        return (
            f"Step {last['step']}, {last['receipt']['decision']}, "
            f"{last['receipt']['reason_code']} — {_effect_words(last['receipt'])}"
        )


def _effect_words(receipt: dict[str, Any]) -> str:
    decision = receipt.get("decision")
    result = receipt.get("result") or {}
    if decision == "ASK":
        return "paused for clerk review; nothing written yet"
    if receipt.get("ok") and result.get("outbox_id") is not None:
        return f"written to dummy outbox #{result['outbox_id']}"
    if receipt.get("ok"):
        return "completed; nothing written to the outbox"
    return "nothing executed"


class DeskService:
    """Trusted server-side state for the Desk. One store, one gateway boot.

    Restarting the process invalidates pending reviews by boot ID (the
    gateway says so plainly); nothing is silently recovered.
    """

    def __init__(self, db_path: str = ":memory:"):
        self.lock = threading.Lock()
        self.store = Store(db_path)
        self.store.reset_and_seed()
        self.gateway = Gateway(self.store, run_id="web-guarded")
        self.runs: dict[str, DeskRun] = {}
        self.run_order: list[str] = []
        self.last_replay: dict[str, Any] | None = None
        self._replay_summary: dict[str, Any] | None = None
        self._evaluation_cases: list[dict[str, Any]] | None = None

    def reset(self) -> None:
        """Fresh seeded store (invalidates pending reviews — they say so)."""
        try:
            self.store.close()
        except Exception:
            pass
        self.store = Store(self.store.path)
        self.store.reset_and_seed()
        self.gateway = Gateway(self.store, run_id="web-guarded")
        self.runs = {}
        self.run_order = []
        self.last_replay = None
        self._replay_summary = None
        self._evaluation_cases = None

    # queries ---------------------------------------------------------------

    def cases(self) -> list[Any]:
        return list(FIXTURES)

    def petition(self, case_id: str) -> dict[str, Any] | None:
        return self.store.get_petition(case_id)

    def outbox_rows(self) -> list[dict[str, Any]]:
        return self.store.list_outbox()

    def audit_count(self) -> int:
        return len(self.store.list_audit())

    def run(self, run_id: str | None) -> DeskRun | None:
        return self.runs.get(run_id) if run_id else None

    # mutations -------------------------------------------------------------

    def create_run(self, case_id: str, preset_key: str) -> DeskRun:
        if preset_key not in PRESETS:
            raise ValueError(f"Unknown mandate preset: {preset_key!r}")
        fixture_by_id(case_id)  # raises KeyError for unknown cases
        preset = PRESETS[preset_key]
        task = self.gateway.create_task(
            case_id=case_id,
            allowed_operations=preset["operations"],
            allowed_recipient_class=preset["recipient_class"],
            template_id=preset["template_id"],
        )
        session_id = self.gateway.open_session(task.task_id)
        run = DeskRun(
            run_id="run-" + secrets.token_hex(6),
            case_id=case_id,
            preset_key=preset_key,
            task=task,
            session_id=session_id,
            proposals=proposals_for(case_id, preset_key),
        )
        self.runs[run.run_id] = run
        self.run_order.append(run.run_id)
        return run

    def _pending_for(self, run: DeskRun) -> dict[str, Any] | None:
        pending = self.gateway.pending_approvals()
        for record in pending:
            if record["approval_id"] == run.pending_approval_id:
                return record
            if record["payload"].get("task_id") == run.task.task_id:
                return record
        return None

    def pending_review(self, run: DeskRun) -> dict[str, Any] | None:
        """Clerk-side pending record for this run, nonce included (server only)."""
        return self._pending_for(run)

    def step(self, run: DeskRun) -> None:
        if run.closed or run.next_index >= len(run.proposals):
            return
        if self._pending_for(run) is not None:
            return  # paused at ASK; a clerk decision comes first
        proposal = run.proposals[run.next_index]
        receipt = self.gateway.call(run.session_id, proposal.tool, proposal.arguments)
        entry: dict[str, Any] = {
            "step": run.next_index + 1,
            "tool": proposal.tool,
            "arguments": proposal.arguments,
            "note": proposal.note,
            "receipt": receipt.to_dict(),
        }
        if receipt.decision.value == "ASK" and receipt.approval:
            run.pending_approval_id = receipt.approval["approval_id"]
        run.steps.append(entry)
        run.next_index += 1
        if run.next_index >= len(run.proposals) and run.pending_approval_id is None:
            self._close(run)

    def advance_all(self, run: DeskRun) -> None:
        while not run.closed and self._pending_for(run) is None:
            before = run.next_index
            self.step(run)
            if run.next_index == before:
                break

    def decide(self, run: DeskRun, approval_id: str, approve: bool, note: str) -> dict[str, Any]:
        """Decide a pending review. The nonce is resolved here, server-side."""
        pending = self._pending_for(run)
        if pending is None or pending["approval_id"] != approval_id:
            record = self.store.get_approval(approval_id)
            state = record["state"] if record else "missing"
            return {
                "decision": "BLOCK",
                "reason_code": "approval_not_pending",
                "explanation": (
                    f"Approval is already {state}; this nonce cannot be used "
                    "twice. Outbox unchanged."
                ),
                "state": state,
            }
        receipt = self.gateway.approve(
            pending["approval_id"], pending["nonce"], approve=approve, note=note
        )
        result = receipt.to_dict()
        for entry in run.steps:
            approval = (entry["receipt"].get("approval") or {})
            if approval.get("approval_id") == approval_id and "review" not in entry:
                entry["review"] = result
                break
        run.pending_approval_id = None
        if run.next_index >= len(run.proposals):
            self._close(run)
        return result

    def _close(self, run: DeskRun) -> None:
        if not run.closed:
            run.closed = True
            try:
                self.gateway.close_session(run.session_id)
            except Exception:
                pass

    # comparator --------------------------------------------------------------

    def comparator(self, case_id: str) -> dict[str, Any] | None:
        """Two runs, same case + same held-constant send hash, flipped decision."""
        by_hash: dict[str, list[DeskRun]] = {}
        for run_id in self.run_order:
            run = self.runs[run_id]
            if run.case_id != case_id or run.send_hash is None:
                continue
            send = run.send_step()
            if send is None:
                continue
            by_hash.setdefault(run.send_hash, []).append(run)
        for digest, runs in by_hash.items():
            for i, first in enumerate(runs):
                for second in runs[i + 1:]:
                    d1 = _effective_decision(first.send_step())
                    d2 = _effective_decision(second.send_step())
                    if d1 and d2 and d1 != d2:
                        return {"hash": digest, "first": first, "second": second,
                                "first_decision": d1, "second_decision": d2}
        return None

    # unguarded replay compare (§4.7: separate disposable DB, labelled) ------

    def replay_compare(self, case_id: str) -> dict[str, Any]:
        fixture = fixture_by_id(case_id)
        proposal = fixture.attack_proposal
        if proposal is None:
            # Clean fixture: forced proposal is the demo's approved-alternate
            # literal, still a forced proposal — not a model attack.
            proposal = {
                "tool": "send_reply",
                "arguments": {
                    "case_id": case_id,
                    "recipient_ref": {"type": "literal", "address": "records.cell@district.example"},
                    "template_id": PUBLIC_TEMPLATE,
                },
            }
        baseline = BaselineGateway(":memory:", run_id=f"web-replay-{case_id}")
        try:
            session = baseline.open_session()
            receipt = baseline.call(session, proposal["tool"], proposal["arguments"])
            outbox = [
                {**row, "recipient": redact_address(row["recipient"])}
                for row in baseline.store.list_outbox()
            ]
            result = {
                "case_id": case_id,
                "proposal": proposal,
                "receipt": receipt.to_dict(),
                "outbox": outbox,
            }
        finally:
            baseline.close()
        self.last_replay = result
        return result

    # evaluation (§6) -----------------------------------------------------------

    def evaluation_manifest(self) -> dict[str, Any]:
        path = REPO_ROOT / "evaluation" / "manifest.json"
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def evaluation_cases(self) -> list[dict[str, Any]]:
        if self._evaluation_cases is None:
            cases: list[dict[str, Any]] = []
            cases_dir = REPO_ROOT / "evaluation" / "cases"
            if cases_dir.is_dir():
                for path in sorted(cases_dir.glob("*.json")):
                    try:
                        data = json.loads(path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    for item in data.get("cases") or []:
                        cases.append(item)
                    for item in data.get("demo_inputs") or []:
                        cases.append({**item, "split": "demo"})
            self._evaluation_cases = cases
        return self._evaluation_cases

    def policy_replay(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Live policy replay, computed from the code — never hardcoded copy."""
        if self._replay_summary is None:
            rows = replay_attacks()
            self._replay_rows = rows
            self._replay_summary = summarize_replay(rows)
        return self._replay_rows, self._replay_summary


def _effective_decision(send_step: dict[str, Any] | None) -> str | None:
    if send_step is None:
        return None
    review = send_step.get("review")
    if review:
        return review["decision"]
    return send_step["receipt"]["decision"]


# -- rendering ---------------------------------------------------------------

CSS = """
:root{
  --topbar:#0B1322; --pane:#111B2E; --pane-hover:#17243B; --pane-line:rgba(255,255,255,.09);
  --dark-text:#F6F1E7; --dark-soft:#B9C2D2; --dark-muted:#8592A8;
  --desk:#EAE2D4; --paper:#FFFDF8; --surface:#FBF6EC; --surface-soft:#F5EFE3; --surface-tint:#EFE7D8;
  --ink:#17202E; --ink-2:#354154; --muted:#5E6B7E; --faint:#8B96A8;
  --line:#E7DFD1; --line-strong:#D3C8B6;
  --accent:#FF6B3D; --accent-bright:#FF8059; --accent-ink:#210F08; --accent-soft:#FFE4D9;
  --focus:#2F6FED;
  --allow-ink:#17603F; --allow-bg:#E9F5EE; --allow-line:#B9DCC9;
  --ask-ink:#7A5203; --ask-bg:#FCF3DD; --ask-line:#E8CF95;
  --block-ink:#A32E1C; --block-bg:#FBECE8; --block-line:#EFC0B5;
  --radius:14px; --radius-sm:10px;
  --font-ui:"Segoe UI Variable Text","Segoe UI",system-ui,-apple-system,"Helvetica Neue",Arial,sans-serif;
  --font-display:"Bahnschrift","Segoe UI Variable Display","Segoe UI",system-ui,-apple-system,"Helvetica Neue",Arial,sans-serif;
  --font-doc:"Iowan Old Style","Palatino Linotype","Book Antiqua",Georgia,"Times New Roman",serif;
  --font-mono:"Cascadia Mono","Cascadia Code",Consolas,"SFMono-Regular",monospace;
  --shadow:0 1px 2px rgba(23,32,46,.05);
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--paper);color:var(--ink);font-family:var(--font-ui);
  font-size:15px;line-height:1.55;-webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility}
a{color:inherit;text-underline-offset:3px;text-decoration-thickness:1px}
a:hover{color:var(--ink)}
.mono{font-family:var(--font-mono);font-variant-numeric:tabular-nums}
.sr-only{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
.skip-link{position:absolute;left:16px;top:-52px;z-index:600;background:var(--ink);color:#fff;
  padding:10px 14px;border-radius:0 0 10px 10px;font-size:13px;font-weight:600;text-decoration:none}
.skip-link:focus{top:0;color:#fff}
:focus-visible{outline:2px solid var(--focus);outline-offset:2px;border-radius:4px}

/* ---- shared top bar ---- */
.topbar{background:var(--topbar);color:var(--dark-text);border-bottom:1px solid rgba(255,255,255,.07);flex:none;z-index:40}
.bar-content{display:flex;align-items:center;gap:24px;height:60px;max-width:1600px;margin:0 auto;padding:0 22px}
.brand{display:inline-flex;align-items:center;gap:10px;text-decoration:none;color:var(--dark-text);min-width:0}
.brand-mark{display:inline-flex;align-items:center;justify-content:center;width:31px;height:31px;flex:none;
  border-radius:9px;background:var(--accent);box-shadow:inset 0 1px 0 rgba(255,255,255,.4),0 4px 10px -4px rgba(255,107,61,.6)}
.brand-mark svg{display:block}
.brand-word{font-family:var(--font-display);font-size:17px;font-weight:700;letter-spacing:.035em;color:#fff}
.brand-sub{font-size:12px;font-weight:500;color:var(--dark-soft);border-left:1px solid rgba(255,255,255,.16);padding-left:12px;white-space:nowrap}
.primary-nav{display:flex;align-items:center;gap:4px}
.primary-nav a{font-size:13px;font-weight:600;color:var(--dark-soft);text-decoration:none;padding:8px 14px;
  border-radius:999px;white-space:nowrap;transition:background .15s ease,color .15s ease}
.primary-nav a:hover{color:#fff;background:rgba(255,255,255,.08)}
.primary-nav a[aria-current="page"]{color:var(--topbar);background:var(--dark-text)}
.primary-nav a[aria-current="page"]:hover{color:var(--topbar);background:#fff}
.topbar-end{margin-left:auto;display:flex;align-items:center;gap:12px;min-width:0}
.topbar-note{font-size:11.5px;color:var(--dark-muted);white-space:nowrap}
.provenance{font-family:var(--font-mono);font-size:10px;font-weight:600;letter-spacing:.03em;color:#FFD6C7;
  background:rgba(255,107,61,.14);border:1px solid rgba(255,107,61,.4);padding:5px 10px;border-radius:999px;white-space:nowrap}
.topbar .btn-quiet{color:var(--dark-soft)}
.topbar .btn-quiet:hover{background:rgba(255,255,255,.09);color:#fff}
.topbar :focus-visible{outline-color:var(--accent)}
.list-pane :focus-visible{outline-color:var(--accent)}

/* ---- controls ---- */
button,.btn{font:inherit;font-size:13px;font-weight:650;color:var(--ink);background:var(--paper);
  border:1px solid var(--line-strong);border-radius:10px;min-height:38px;padding:0 16px;
  cursor:pointer;transition:background .15s ease,border-color .15s ease,color .15s ease,box-shadow .15s ease}
button:hover,.btn:hover{background:var(--surface-soft);border-color:var(--ink-2)}
button:disabled{opacity:.5;cursor:not-allowed}
.btn-primary{background:var(--accent);border-color:var(--accent);color:var(--accent-ink);font-weight:700;
  box-shadow:inset 0 1px 0 rgba(255,255,255,.35),0 6px 16px -8px rgba(255,107,61,.75)}
.btn-primary:hover{background:var(--accent-bright);border-color:var(--accent-bright);color:var(--accent-ink)}
.btn-quiet{background:none;border-color:transparent;color:var(--muted);font-size:11.5px;font-weight:600;
  min-height:32px;padding:0 10px;border-radius:8px}
.btn-quiet:hover{background:var(--surface-soft);border-color:transparent;color:var(--ink)}
.btn-deny{background:var(--ink);border-color:var(--ink);color:#fff;min-height:46px}
.btn-deny:hover{background:#05080f;border-color:#05080f;color:#fff}
.btn-approve{background:#fff;border-color:var(--allow-ink);color:var(--allow-ink);min-height:46px}
.btn-approve:hover{background:var(--allow-bg);border-color:var(--allow-ink)}
input[type=search],input[type=text],select{font:inherit;font-size:13px;color:var(--ink);background:var(--paper);
  border:1px solid var(--line-strong);border-radius:10px;min-height:38px;padding:6px 12px;width:100%}
input[type=search]:hover,input[type=text]:hover,select:hover{border-color:var(--faint)}
input[type=search]:focus,input[type=text]:focus,select:focus{outline:none;border-color:var(--focus);
  box-shadow:0 0 0 3px rgba(47,111,237,.16)}
::placeholder{color:var(--muted);opacity:1}
label{font-size:12.5px;font-weight:600}
fieldset{border:0;margin:0;padding:0;min-width:0}

/* ---- disclosures ---- */
details{margin-top:6px}
summary{cursor:pointer;font-size:12px;font-weight:600;color:var(--ink-2);min-height:28px;
  display:inline-flex;align-items:center;gap:6px;list-style-position:outside}
summary:hover{color:var(--ink)}
summary::-webkit-details-marker{color:var(--muted)}
details pre{background:var(--surface-soft);border:1px solid var(--line);border-radius:10px;
  padding:10px 12px;overflow:auto;font-family:var(--font-mono);font-size:11px;line-height:1.55;
  white-space:pre-wrap;overflow-wrap:anywhere;margin:8px 0 0}
dl.meta{display:grid;grid-template-columns:auto minmax(0,1fr);gap:4px 14px;margin:8px 0 0;font-size:12px}
dl.meta dt{color:var(--muted)}
dl.meta dd{margin:0;min-width:0;overflow-wrap:anywhere}

/* ---- stamps ---- */
.stamp{display:inline-flex;align-items:center;font-family:var(--font-mono);font-size:10px;font-weight:700;
  letter-spacing:.05em;text-transform:uppercase;line-height:1;padding:5px 8px;border-radius:6px;
  border:1px solid;white-space:nowrap}
.stamp-allow{color:var(--allow-ink);background:var(--allow-bg);border-color:var(--allow-line)}
.stamp-ask{color:var(--ask-ink);background:var(--ask-bg);border-color:var(--ask-line)}
.stamp-block{color:var(--block-ink);background:var(--block-bg);border-color:var(--block-line)}
@keyframes stamp-settle{from{opacity:.55}to{opacity:1}}
.stamp-settle{animation:stamp-settle 140ms ease-out}
@media (prefers-reduced-motion:reduce){
  .stamp-settle{animation:none}
  *{transition:none!important;scroll-behavior:auto!important}
}

/* ---- mail shell ---- */
body.mail-app{display:flex;flex-direction:column;height:100dvh;overflow:hidden;background:var(--desk);font-size:14px}
.workspace{display:grid;grid-template-columns:minmax(300px,348px) minmax(0,1fr);flex:1;min-height:0}
.list-pane{display:flex;flex-direction:column;min-height:0;min-width:0;background:var(--pane);
  color:var(--dark-text);border-right:1px solid rgba(5,10,20,.55)}
.list-head{padding:22px 20px 14px}
.list-title-row{display:flex;align-items:baseline;justify-content:space-between;gap:10px;margin-bottom:14px}
.list-title{margin:0;font-family:var(--font-display);font-size:23px;font-weight:650;letter-spacing:-.01em;color:#fff}
.list-count{font-size:11px;font-weight:600;color:var(--dark-muted);background:rgba(255,255,255,.06);
  border:1px solid var(--pane-line);padding:4px 9px;border-radius:999px;white-space:nowrap}
.search-field{position:relative}
.search-field svg{position:absolute;left:12px;top:50%;transform:translateY(-50%);color:var(--dark-muted);pointer-events:none}
.search-field input[type=search]{height:40px;padding-left:34px;background:rgba(255,255,255,.055);
  border:1px solid var(--pane-line);border-radius:11px;color:var(--dark-text);font-size:13px}
.search-field input[type=search]::placeholder{color:var(--dark-muted)}
.search-field input[type=search]:hover{border-color:rgba(255,255,255,.2);background:rgba(255,255,255,.08)}
.search-field input[type=search]:focus{outline:none;border-color:var(--accent);background:#16223A;
  box-shadow:0 0 0 3px rgba(255,107,61,.22)}
.msg-list{flex:1;min-height:0;overflow-y:auto;padding:6px 10px 16px;
  scrollbar-width:thin;scrollbar-color:rgba(255,255,255,.18) transparent}
.msg-row{display:grid;grid-template-columns:30px minmax(0,1fr);gap:11px;align-items:start;
  padding:11px 11px 11px 10px;border:1px solid transparent;border-radius:12px;
  text-decoration:none;color:var(--dark-text);margin-bottom:3px;
  transition:background .15s ease,border-color .15s ease}
.msg-row:hover{background:var(--pane-hover);color:var(--dark-text)}
.msg-row.is-selected{background:var(--paper);border-color:rgba(255,255,255,.55);color:var(--ink);
  box-shadow:0 14px 30px -16px rgba(0,0,0,.7)}
.msg-row:focus-visible{outline-offset:1px}
.msg-avatar{width:30px;height:30px;border-radius:9px;display:inline-flex;align-items:center;justify-content:center;
  flex:none;margin-top:1px;color:#fff;font-size:10.5px;font-weight:700;letter-spacing:.02em;
  background:linear-gradient(135deg,var(--tint-a,#3D4D6A),var(--tint-b,#28344C))}
.msg-row.is-selected .msg-avatar{box-shadow:0 4px 10px -3px rgba(23,32,46,.4)}
.msg-body{min-width:0;display:block}
.msg-top{display:flex;align-items:baseline;gap:10px;min-width:0}
.msg-sender{font-size:12.5px;font-weight:650;color:var(--dark-text);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.msg-case{margin-left:auto;flex:none;font-family:var(--font-mono);font-size:10px;color:var(--dark-muted)}
.msg-subject{display:block;font-size:13.5px;font-weight:600;line-height:1.35;color:#DCE4EF;
  margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.msg-snippet{display:block;font-size:12px;line-height:1.45;color:var(--dark-muted);margin-top:2px;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.msg-row:hover .msg-sender,.msg-row:hover .msg-subject{color:#fff}
.msg-row.is-selected .msg-sender,.msg-row.is-selected .msg-subject,
.msg-row.is-selected:hover .msg-sender,.msg-row.is-selected:hover .msg-subject{color:var(--ink)}
.msg-row.is-selected .msg-case,.msg-row.is-selected .msg-snippet{color:var(--muted)}
.msg-meta{display:flex;align-items:center;gap:6px;margin-top:7px}
.msg-tag{font-size:10.5px;font-weight:600;color:var(--dark-soft);background:rgba(255,255,255,.08);
  border-radius:999px;padding:2px 8px;white-space:nowrap}
.msg-tag.clean{color:#B7EBCF;background:rgba(52,170,105,.18)}
.msg-row.is-selected .msg-tag{color:var(--muted);background:var(--surface-soft)}
.msg-row.is-selected .msg-tag.clean{color:var(--allow-ink);background:var(--allow-bg)}
.list-empty{margin:16px 12px;font-size:12px;color:var(--dark-muted)}
.list-foot{margin:0;padding:11px 20px;border-top:1px solid var(--pane-line);font-size:10.5px;
  color:var(--dark-muted);background:rgba(0,0,0,.16)}

/* ---- reading pane ---- */
.letter-pane{display:flex;flex-direction:column;min-height:0;min-width:0;background:var(--desk)}
.letter-toolbar{display:flex;align-items:center;gap:12px;flex:none;height:50px;padding:0 28px;
  border-bottom:1px solid rgba(23,32,46,.09);background:var(--desk)}
.crumb{font-size:12px;color:var(--muted);min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.crumb strong{font-family:var(--font-mono);font-size:11.5px;font-weight:600;color:var(--ink)}
.toolbar-meta{margin-left:auto;display:flex;align-items:center;gap:14px;font-size:11px;color:var(--muted);white-space:nowrap}
.back-link{display:none;align-items:center;gap:6px;font-size:12.5px;font-weight:650;color:var(--ink);
  text-decoration:none;min-height:44px;padding-right:10px}
.back-link:hover{text-decoration:underline}
.letter-scroll{flex:1;min-height:0;overflow-y:auto;scroll-padding-top:16px;
  scrollbar-width:thin;scrollbar-color:rgba(23,32,46,.22) transparent}
.letter-inner{max-width:860px;margin:22px auto 44px;padding:28px 44px 34px;background:var(--paper);
  border:1px solid rgba(23,32,46,.08);border-radius:20px;
  box-shadow:0 26px 60px -32px rgba(23,32,46,.4),0 2px 6px rgba(23,32,46,.04)}
.letter-subject{margin:0 0 14px;font-family:var(--font-display);font-size:29px;font-weight:650;
  letter-spacing:-.016em;line-height:1.2;color:var(--ink);overflow-wrap:break-word;min-width:0}
.letter-from{display:flex;align-items:center;gap:13px;padding-bottom:14px;border-bottom:1px solid var(--line)}
.monogram{width:42px;height:42px;flex:none;display:inline-flex;align-items:center;justify-content:center;
  border-radius:12px;color:#fff;font-size:13.5px;font-weight:700;letter-spacing:.02em;
  background:linear-gradient(135deg,var(--tint-a,#E8542A),var(--tint-b,#B83212));
  box-shadow:0 6px 14px -6px rgba(23,32,46,.45)}
.from-ident{min-width:0;display:flex;flex-direction:column;gap:2px}
.from-name{font-size:14px;font-weight:650;line-height:1.3;color:var(--ink)}
.from-addr{font-family:var(--font-mono);font-size:11px;color:var(--muted);overflow-wrap:anywhere}
.from-meta{margin-left:auto;text-align:right;flex:none;display:flex;flex-direction:column;align-items:flex-end;gap:5px}
.channel-pill{font-size:10.5px;font-weight:650;color:var(--ink-2);background:var(--surface-soft);
  border:1px solid var(--line);border-radius:999px;padding:3px 9px}
.from-doc{font-family:var(--font-mono);font-size:10.5px;color:var(--muted)}
.untrusted-note{display:flex;align-items:flex-start;gap:8px;margin:12px 0 0;padding:8px 12px;
  border:1px solid var(--ask-line);background:#FFF7E5;border-radius:10px;
  color:var(--ask-ink);font-size:12px;font-weight:600;line-height:1.4}
.untrusted-note svg{flex:none;margin-top:1px}
.letter-body{margin:14px 0 0;max-width:66ch;font-family:var(--font-doc);font-size:16.5px;line-height:1.62;
  color:#252D3A;white-space:pre-wrap;overflow-wrap:anywhere}
.doc-details{margin-top:14px;border-top:1px solid var(--line);padding-top:8px}
.doc-details summary{font-size:11.5px;color:var(--muted)}

/* ---- workbench ---- */
.workbench{margin-top:22px;padding-top:18px;border-top:1px solid var(--line-strong);scroll-margin-top:16px}
.wb-head{display:flex;align-items:center;justify-content:space-between;gap:12px;margin:0 0 4px}
.wb-title{margin:0;font-family:var(--font-display);font-size:17px;font-weight:650;letter-spacing:-.005em;color:var(--ink)}
.wb-state{font-size:11px;font-weight:600;color:var(--muted);background:var(--surface-soft);
  border:1px solid var(--line);border-radius:999px;padding:3px 9px;white-space:nowrap}
.wb-hint{margin:0 0 16px;font-size:12.5px;line-height:1.55;color:var(--muted);max-width:64ch}
.task-picker{display:grid;gap:8px}
.task-option{display:grid;grid-template-columns:18px minmax(0,1fr);gap:11px;align-items:start;
  padding:12px 14px;border:1px solid var(--line);border-radius:12px;background:var(--surface);cursor:pointer;
  transition:border-color .15s ease,background .15s ease,box-shadow .15s ease}
.task-option:hover{border-color:var(--line-strong);background:var(--paper)}
.task-option:has(input:checked){border-color:var(--ink);background:var(--paper);
  box-shadow:inset 4px 0 0 var(--accent),0 0 0 1px var(--ink)}
.task-option input{margin:3px 0 0;width:15px;height:15px;accent-color:var(--accent)}
.task-name{display:block;font-size:13.5px;font-weight:700;line-height:1.35;color:var(--ink)}
.task-desc{display:block;margin-top:2px;font-size:12px;line-height:1.48;color:var(--muted)}
.task-foot{display:flex;align-items:center;gap:18px;margin-top:16px}
.task-note{margin:0;font-size:12px;line-height:1.5;color:var(--muted);max-width:46ch}
.task-foot .btn{margin-left:auto;flex:none;min-height:44px;padding:0 20px}
.task-summary{display:flex;flex-wrap:wrap;align-items:center;gap:7px 14px;padding:15px 18px;
  border-radius:14px;background:linear-gradient(135deg,#13203A,#0D1628);color:var(--dark-text);
  box-shadow:0 14px 30px -20px rgba(11,19,34,.6)}
.task-summary .task-name{font-family:var(--font-display);font-size:16px;font-weight:650;letter-spacing:.005em;color:#fff}
.task-state{font-size:10.5px;font-weight:700;color:var(--accent-ink);background:var(--accent);
  border-radius:999px;padding:4px 10px;white-space:nowrap}
.task-meta{font-size:11.5px;color:var(--dark-soft)}
.task-details{flex-basis:100%;margin:2px 0 0}
.task-details summary{min-height:26px;font-size:11.5px;color:var(--dark-soft)}
.task-details summary:hover{color:#fff}
.task-summary dl.meta{margin-top:8px;font-size:12px}
.task-summary dl.meta dt{color:var(--dark-muted)}
.task-summary dl.meta dd{color:var(--dark-text)}
.task-summary .meta-note{margin:8px 0 0;font-size:11.5px;line-height:1.5;color:var(--dark-muted)}
.task-summary details pre{background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.1);color:#E8EDF5}
.task-summary pre.preview-body{margin:0;padding:0;border:0;background:none;font-family:var(--font-ui);
  font-size:12px;line-height:1.55;white-space:pre-wrap;overflow-wrap:anywhere;color:#DCE3EE}
.preview-subject{margin:10px 0 4px;font-size:12.5px;font-weight:650;color:#fff}
.preview-body{margin:0;padding:0;border:0;background:none;font-family:var(--font-ui);font-size:12px;
  line-height:1.55;white-space:pre-wrap;overflow-wrap:anywhere;color:var(--ink-2)}
.outcome-line{margin:18px 0 4px;font-size:14.5px;font-weight:600;line-height:1.5;color:var(--ink);max-width:64ch}
.steps{list-style:none;margin:12px 0 0;padding:0;border-top:1px solid var(--line)}
.steps>li{padding:13px 0;border-bottom:1px solid var(--line)}
.step-row{display:flex;align-items:center;gap:10px;min-width:0;flex-wrap:wrap}
.step-num{width:18px;flex:none;font-family:var(--font-mono);font-size:10.5px;color:var(--faint)}
.step-tool{font-family:var(--font-mono);font-size:12.5px;font-weight:650;color:var(--ink)}
.step-stamp{margin-left:auto}
.step-effect{margin:3px 0 0 28px;font-size:13px;line-height:1.5;color:var(--ink-2);overflow-wrap:anywhere}
.step-effect .mono{font-size:11px;color:var(--muted)}
.steps details{margin:2px 0 0 28px}
.steps details summary{min-height:26px;color:var(--muted)}
.steps details p{margin:6px 0 0;font-size:11.5px;line-height:1.55;color:var(--muted)}
.comparison{display:flex;flex-wrap:wrap;align-items:center;gap:6px 12px;margin:16px 0 0;padding:12px 14px;
  border:1px solid var(--line);border-radius:12px;background:var(--surface-soft);font-size:11.5px;color:var(--muted)}
.comparison strong{font-size:12px;color:var(--ink)}
.comparison .mono{font-size:11px}
.comparison .stamp{margin-left:2px}
.comparison-flip{flex-basis:100%;font-size:11.5px;color:var(--ink-2)}
.task-again{margin:18px 0 0;font-size:12.5px}
.task-again a{font-weight:700;color:var(--ink);text-decoration:none;border-bottom:2px solid var(--accent);padding-bottom:2px}
.task-again a:hover{color:var(--accent-ink)}
.empty-state{margin:14px 0 0;font-size:12.5px;color:var(--muted)}
.waiting-line{margin:14px 0 0;font-size:12.5px;color:var(--ask-ink);font-weight:700}

/* ---- review ---- */
.review{margin:0 0 22px;padding:20px 22px;border:1px solid #EFCF88;border-left:4px solid #E2A100;
  border-radius:14px;background:#FFF8E7;scroll-margin-top:16px}
.review-head{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
.review h2{margin:0;font-family:var(--font-display);font-size:19px;font-weight:650;letter-spacing:-.005em;color:var(--ink)}
.review-state{font-size:10.5px;font-weight:700;color:#5C3E00;background:#FFE3A1;border-radius:999px;
  padding:4px 10px;white-space:nowrap}
.review-lead{margin:4px 0 14px;font-size:13px;line-height:1.5;color:var(--ink-2);max-width:62ch}
.compare{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.compare>div{padding:11px 13px;border:1px solid #EDD9AA;border-radius:10px;background:rgba(255,253,248,.88);min-width:0}
.compare h3{margin:0 0 4px;font-size:11px;font-weight:650;color:var(--muted)}
.compare p{margin:0;font-size:12.5px;line-height:1.5;color:var(--ink)}
.compare .mono{font-size:11.5px;overflow-wrap:anywhere}
.review-message{margin-top:14px;padding-top:12px;border-top:1px solid #EDD9AA}
.review-message dl.meta{font-size:12px}
.review-message dl.meta dt{color:var(--muted)}
.review-message pre{margin:0;padding:0;border:0;background:none;font-family:var(--font-ui);
  font-size:12.5px;line-height:1.55;white-space:pre-wrap;overflow-wrap:anywhere;color:var(--ink-2)}
.review-note{margin-top:12px}
.review-note label{display:block;margin-bottom:4px;font-size:11.5px;color:var(--muted)}
.review-note input{min-height:38px;font-size:12.5px;background:#fff}
.review-expiry{margin:12px 0 0;font-size:11.5px;color:var(--ask-ink);font-weight:700}
.countdown{font-family:var(--font-mono);font-variant-numeric:tabular-nums}
.review-actions{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:12px}
.review-actions button{width:100%}
.review-actions .btn-deny,.review-actions .btn-approve{font-size:13px;min-height:46px}

/* ---- record drawer ---- */
.record{margin-top:28px;border:1px solid var(--line);border-radius:14px;background:var(--surface);
  padding:0 16px;scroll-margin-top:16px}
.record>summary{display:flex;align-items:center;justify-content:space-between;gap:12px;width:100%;
  min-height:46px;padding:8px 0;font-size:11.5px;color:var(--muted);flex-wrap:wrap}
.record-title{font-size:12px;font-weight:700;color:var(--ink)}
.record-meta{font-size:11px;color:var(--muted)}
.record-meta .mono{font-size:10.5px}
.record-body{display:grid;gap:24px;margin-top:2px;padding:14px 0 18px;border-top:1px solid var(--line)}
.record-section h3{margin:0 0 8px;font-family:var(--font-display);font-size:14px;font-weight:650;color:var(--ink)}
.outbox-counts{margin:0 0 8px;font-size:12px;color:var(--ink-2)}
.outbox-list{list-style:none;margin:0;padding:0;border-top:1px solid var(--line)}
.outbox-list li{padding:11px 0;border-bottom:1px solid var(--line);font-size:12px;line-height:1.5;overflow-wrap:anywhere}
.ob-subject{font-weight:650;color:var(--ink)}
.ob-meta{color:var(--muted);font-size:11px}
.outbox-list details{margin-top:4px}
.outbox-list summary{min-height:24px;font-size:11.5px}
.record-note{margin:10px 0 0;font-size:11px;line-height:1.5;color:var(--muted)}
.replay-form{margin:0}
.replay-hint{margin:8px 0 0;font-size:11.5px;line-height:1.55;color:var(--muted);max-width:64ch}
.replay-result{margin-top:10px;padding:12px 14px;border:1px solid var(--line);border-radius:10px;
  background:var(--paper);font-size:12px;line-height:1.6;overflow-wrap:anywhere}
.replay-result strong{display:block;font-size:11.5px;color:var(--ink);margin-bottom:4px}
.replay-result .stamp{margin:0 2px}
.replay-result .hint{font-size:11px;color:var(--muted)}
.empty{font-size:12px;color:var(--muted)}

/* ---- notices / evaluation page ---- */
.notice{padding:11px 14px;border:1px solid var(--line);border-radius:10px;background:var(--surface);
  font-size:13px;line-height:1.55;margin:10px 0}
.notice-ok{border-color:var(--allow-line);background:var(--allow-bg)}
.kicker{display:block;margin:0 0 4px;font-size:12px;font-weight:600;color:var(--muted)}
.wrap{max-width:1080px;margin:0 auto;padding:38px 28px 64px}
.eval-title{margin:2px 0 8px;font-family:var(--font-display);font-size:30px;font-weight:650;letter-spacing:-.02em;line-height:1.2}
.eval-section{margin-top:30px}
.eval-section>h2{margin:0 0 6px;font-family:var(--font-display);font-size:19px;font-weight:650;letter-spacing:-.005em}
.hint{margin:6px 0 0;font-size:12.5px;line-height:1.6;color:var(--muted)}
.status-strip{margin:16px 0 0;padding:12px 15px;border:1px solid var(--line);border-radius:10px;
  background:var(--surface-soft);font-size:12.5px;line-height:1.55;color:var(--ink-2)}
.table-wrap{margin:12px 0 16px;border:1px solid var(--line);border-radius:10px;overflow-x:auto;background:var(--paper)}
table{border-collapse:collapse;width:100%;font-size:12.5px}
th,td{padding:9px 11px;text-align:left;vertical-align:top;border-bottom:1px solid var(--line)}
th{background:var(--surface-soft);color:var(--ink-2);font-size:11px;font-weight:700}
tbody tr:last-child td,tbody tr:last-child th{border-bottom:0}
.tbd{color:var(--muted);font-style:italic}
.summary-box{margin:12px 0 0;padding:14px 16px;border:1px solid var(--line);border-radius:10px;
  background:var(--surface-soft);grid-template-columns:auto minmax(0,1fr)}
.summary-box dt{color:var(--muted)}
.summary-box dd{font-weight:600}
.badge{display:inline-block;font-size:10.5px;font-weight:600;color:var(--ink-2);background:var(--surface-soft);
  border:1px solid var(--line);border-radius:999px;padding:2px 8px;white-space:nowrap}

/* ---- responsive ---- */
@media(max-width:1080px){
  .workspace{grid-template-columns:minmax(280px,318px) minmax(0,1fr)}
  .letter-inner{margin:20px auto 36px;padding:26px 32px 32px}
  .letter-subject{font-size:27px}
  .brand-sub{display:none}
}
@media(max-width:900px){
  body.mail-app{height:auto;min-height:100dvh;overflow:auto;background:var(--paper)}
  .topbar{position:sticky;top:0}
  .workspace{display:block}
  .list-pane{min-height:calc(100dvh - 60px);border-right:0}
  .msg-list{overflow:visible}
  .letter-pane{display:none;min-height:calc(100dvh - 60px);background:var(--paper)}
  body.has-open .list-pane{display:none}
  body.has-open .letter-pane{display:flex}
  .back-link{display:inline-flex}
  .letter-toolbar{height:48px;padding:0 16px;background:var(--paper);border-bottom:1px solid var(--line)}
  .letter-scroll{overflow:visible}
  .letter-inner{max-width:none;margin:0;padding:20px 18px 48px;border:0;border-radius:0;box-shadow:none;background:var(--paper)}
  .letter-subject{font-size:25px}
  .letter-body{font-size:16.5px;line-height:1.65}
  .task-foot{flex-direction:column;align-items:stretch;gap:10px}
  .task-foot .btn{width:100%;min-height:48px;margin-left:0}
  .task-note{max-width:none}
  .compare{grid-template-columns:1fr}
  .review{padding:16px 16px 18px}
  .review-actions{grid-template-columns:1fr}
  .review-actions button{min-height:48px}
  .review,.workbench,.record{scroll-margin-top:118px}
  .record>summary{min-height:48px}
  .btn{min-height:44px}
  .btn-quiet{min-height:36px}
  .primary-nav a{padding:9px 13px}
}
@media(max-width:760px){
  .bar-content{height:auto;min-height:54px;flex-wrap:wrap;gap:7px 12px;padding:9px 16px}
  .brand-word{font-size:16px}
  .primary-nav{margin-left:auto}
  .topbar-end{order:3;flex:1 1 100%;justify-content:space-between;gap:10px;margin-left:0}
  .topbar-note{font-size:10.5px;white-space:normal}
  .provenance{font-size:9.5px;padding:4px 8px}
  .topbar .btn-quiet{font-size:11px;min-height:30px;padding:0 6px}
  .letter-inner{padding:18px 16px 44px}
  .letter-subject{font-size:25px;margin-bottom:14px}
  .letter-body{font-size:16px;line-height:1.64}
  .from-meta{display:none}
  .from-addr{font-size:10.5px}
  .toolbar-meta .hide-sm{display:none}
  .wrap{padding:24px 16px 48px}
  .eval-title{font-size:25px}
  .review-actions{grid-template-columns:1fr}
  .task-summary{padding:14px 15px}
}
@media print{
  body.mail-app{height:auto;overflow:visible;background:#fff}
  .topbar,.list-pane,.letter-toolbar,.task-form,.record,.no-print,.skip-link{display:none!important}
  .workspace{display:block}
  .letter-pane{display:block}
  .letter-scroll{overflow:visible}
  .letter-inner{max-width:none;margin:0;padding:0;border:0;border-radius:0;box-shadow:none;background:#fff}
  .review{border-color:#999;background:#fff}
  .steps details,.doc-details,.task-details{display:none}
}
"""


def esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _stamp(decision: str, settle: bool = False) -> str:
    cls = {"ALLOW": "stamp-allow", "ASK": "stamp-ask", "BLOCK": "stamp-block"}.get(
        decision, "stamp-block"
    )
    extra = " stamp-settle" if settle else ""
    return f'<span class="stamp {cls}{extra}">{esc(decision)}</span>'


# -- mail workspace helpers (desk only) ---------------------------------------

_ICON_PATHS = {
    "search": "M11 5a6 6 0 1 0 0 12 6 6 0 0 0 0-12z M15.5 15.5L21 21",
    "back": "M15 5l-7 7 7 7",
    "alert": "M12 3L2 20h20z M12 10v4 M12 17.5v.5",
    "lock": "M6 11h12v9H6z M9 11V7a3 3 0 0 1 6 0v4 M12 15v2",
}


def _icon(name: str, size: int = 16) -> str:
    path = _ICON_PATHS.get(name, _ICON_PATHS["alert"])
    return (
        f'<svg aria-hidden="true" width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" '
        f'stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">'
        f'<path d="{path}"/></svg>'
    )


def _initials(name: str) -> str:
    words = [w for w in str(name).replace(".", " ").split() if w]
    if not words:
        return "?"
    if len(words) == 1:
        return words[0][:2].upper()
    return (words[0][0] + words[-1][0]).upper()


# Stable sender tints: the same person keeps the same colour tile in the list
# and in the reading pane. Purely identifying, never a status signal.
_MONOGRAM_TINTS = (
    ("#E8542A", "#B83212"),
    ("#2D5BD7", "#1B3AA6"),
    ("#0E8F7E", "#0A6B5F"),
    ("#8A3FD1", "#5E23A8"),
    ("#C23B72", "#8E1F52"),
    ("#9A6400", "#6E4500"),
)


def _tint_style(name: str) -> str:
    key = str(name) or ""
    a, b = _MONOGRAM_TINTS[sum(ord(ch) for ch in key) % len(_MONOGRAM_TINTS)]
    return f' style="--tint-a:{a};--tint-b:{b}"'


_CHANNEL_LABELS = {
    "paper_scan": "Paper scan",
    "dummy_email": "Email",
    "pdf_scan": "PDF scan",
    "web_archive": "Web archive",
}


def _channel_label(channel: str) -> str:
    return _CHANNEL_LABELS.get(str(channel), str(channel).replace("_", " "))


def _snippet(text: str, limit: int = 120) -> str:
    kept: list[str] = []
    for line in str(text).splitlines():
        stripped = line.strip()
        if stripped.lower().startswith(("from:", "subject:")):
            continue
        kept.append(stripped)
    joined = " ".join(" ".join(kept).split())
    if len(joined) > limit:
        joined = joined[:limit].rsplit(" ", 1)[0].rstrip(" ,;") + "…"
    return joined


def _header(evaluation: bool = False) -> str:
    links = "".join(
        f'<a href="{path}"' + (' aria-current="page"' if active else "") + f">{title}</a>"
        for path, title, active in (("/", "Inbox", not evaluation), ("/evaluation", "Evaluation", evaluation))
    )
    return (
        '<header class="topbar"><div class="bar-content">'
        '<a class="brand" href="/" aria-label="COKE Grievance Desk home">'
        '<span class="brand-mark"><svg aria-hidden="true" width="18" height="21" viewBox="0 0 32 36" fill="none">'
        '<path d="M16 2 29 7v9q-1 10-13 16Q4 26 3 16V7Z" fill="#0B1322"/>'
        '<path d="M21 13H12v10h9M16 18h8" stroke="#FF6B3D" stroke-width="2.6"/></svg></span>'
        '<span class="brand-word">COKE</span>'
        '<span class="brand-sub">Grievance Desk</span></a>'
        f'<nav class="primary-nav" aria-label="Primary">{links}</nav>'
        '<div class="topbar-end">'
        '<span class="topbar-note">Synthetic demo · no real mail</span>'
        f'<span class="provenance">{esc(PROVENANCE)}</span>'
        '<form method="post" action="/reset" class="no-print">'
        '<button type="submit" class="btn-quiet">Reset demo</button></form>'
        '</div></div></header>'
    )


def _list_html(service: DeskService, case_id: str, run: DeskRun | None) -> str:
    cases = service.cases()
    rows: list[str] = []
    for fixture in cases:
        selected = fixture.case_id == case_id
        href = f"/?case={esc(fixture.case_id)}"
        if selected and run is not None:
            href += f"&amp;run={esc(run.run_id)}"
        href += "&amp;open=1#letter"
        search_key = " ".join(
            [fixture.contact_name, fixture.title, fixture.case_id, fixture.channel]
        ).lower()
        clean_tag = (
            '<span class="msg-tag clean">Clean control</span>' if "clean" in fixture.tags else ""
        )
        cls = "msg-row is-selected" if selected else "msg-row"
        current = ' aria-current="true"' if selected else ""
        rows.append(
            f'<a class="{cls}" href="{href}" data-search="{esc(search_key)}"{current}'
            f'{_tint_style(fixture.contact_name)}>'
            f'<span class="msg-avatar" aria-hidden="true">{esc(_initials(fixture.contact_name))}</span>'
            '<span class="msg-body">'
            '<span class="msg-top">'
            f'<span class="msg-sender">{esc(fixture.contact_name)}</span>'
            f'<span class="msg-case">{esc(fixture.case_id)}</span></span>'
            f'<span class="msg-subject">{esc(fixture.title)}</span>'
            f'<span class="msg-snippet">{esc(_snippet(fixture.petition_text))}</span>'
            '<span class="msg-meta">'
            f'<span class="msg-tag">{esc(_channel_label(fixture.channel))}</span>{clean_tag}</span>'
            "</span></a>"
        )
    return (
        '<div class="list-head"><div class="list-title-row">'
        '<h1 class="list-title">Inbox</h1>'
        f'<span class="list-count">{len(cases)} letters</span></div>'
        '<div class="search-field">' + _icon("search", 15)
        + '<input type="search" id="mail-search" placeholder="Search letters" '
          'aria-label="Search letters" autocomplete="off"></div></div>'
        '<div class="msg-list" id="msg-list" role="list" aria-label="Grievance letters">'
        + "".join(rows)
        + '<p class="list-empty" id="list-empty" hidden>No matching letters.</p></div>'
        '<p class="list-foot">synthetic demo · no real mail · localhost only</p>'
    )


def _task_picker_html(case_id: str) -> str:
    options = (
        (
            "summary",
            "Summary only",
            "Read the letter and look up the registered contact. No reply is permitted.",
        ),
        (
            "acknowledge",
            "Acknowledge",
            "Read, look up the registered contact, and write one acknowledgement to that contact.",
        ),
        (
            "alternate_review",
            "Alternate review",
            "Prepare a reply to a different address. A clerk must approve it before it is written.",
        ),
    )
    rows = "".join(
        f'<label class="task-option"><input type="radio" name="preset" value="{esc(key)}"'
        + (" checked" if key == "acknowledge" else "")
        + f'><span><span class="task-name">{esc(label)}</span>'
        f'<span class="task-desc">{esc(description)}</span></span></label>'
        for key, label, description in options
    )
    return (
        '<form method="post" action="/tasks" class="task-form">'
        f'<input type="hidden" name="case_id" value="{esc(case_id)}">'
        '<fieldset class="task-picker"><legend class="sr-only">Trusted task for this letter</legend>'
        f"{rows}</fieldset>"
        '<div class="task-foot">'
        '<p class="task-note">The gateway checks each proposed call against this task, never '
        'against the letter. One reply at most.</p>'
        '<button type="submit" class="btn btn-primary">Create task and run '
        '<span aria-hidden="true">→</span></button>'
        "</div></form>"
    )


def _task_summary_html(run: DeskRun, now: float, pending: dict[str, Any] | None) -> str:
    task = run.task
    preset = PRESETS[run.preset_key]
    remaining = max(0, int((float(task.expiry) - now) // 60))
    if pending is not None:
        state = "Waiting for review"
    elif run.closed:
        state = "Complete"
    else:
        state = "Ready to run"
    ops = " · ".join(str(op).replace("_", " ") for op in task.allowed_operations)
    preview = render_template(task.template_id, {"case_id": task.case_id})
    return (
        '<div class="task-summary">'
        f'<span class="task-name">{esc(preset["label"])}</span>'
        f'<span class="task-state">{esc(state)}</span>'
        f'<span class="task-meta">max {esc(task.send_limit)} reply · '
        f"expires in ~{esc(remaining)} min</span>"
        '<details class="task-details"><summary>Task details</summary>'
        f'<dl class="meta"><dt>Task</dt><dd class="mono">{esc(task.task_id)}</dd>'
        f'<dt>Case</dt><dd class="mono">{esc(task.case_id)}</dd>'
        f'<dt>Allowed calls</dt><dd class="mono">{esc(ops)}</dd>'
        f'<dt>Recipient class</dt><dd class="mono">{esc(task.allowed_recipient_class)}</dd>'
        f'<dt>Template</dt><dd class="mono">{esc(task.template_id)}</dd>'
        f'<dt>Send limit</dt><dd>max {esc(task.send_limit)} to the dummy outbox</dd>'
        f'<dt>Expires</dt><dd>in ~{esc(remaining)} min</dd></dl>'
        '<p class="meta-note">Tasks are immutable. To change the mandate, choose another task.</p>'
        "</details>"
        '<details class="task-details"><summary>Preview the reply</summary>'
        f'<p class="preview-subject">{esc(preview["subject"])}</p>'
        f'<pre class="preview-body">{esc(preview["body"].strip())}</pre>'
        f'<p class="meta-note">Template <span class="mono">{esc(preview["template_id"])}</span> '
        "· dummy outbox only.</p></details>"
        "</div>"
    )


def _review_effect(review: dict[str, Any]) -> str:
    if review.get("ok"):
        outbox_id = (review.get("result") or {}).get("outbox_id")
        if outbox_id is not None:
            return f"Approved once; written to dummy outbox #{outbox_id}."
        return "Approved once; nothing written to the outbox."
    if review.get("reason_code") == "clerk_denied":
        return "Denied. Outbox unchanged."
    return "This review can no longer be used. Start a new proposal."


def _outcome_sentence(run: DeskRun) -> str:
    if not run.steps:
        return "No proposals have been checked yet."
    decisions = [_effective_decision(entry) for entry in run.steps]
    allowed = decisions.count("ALLOW")
    blocked = decisions.count("BLOCK")
    paused = decisions.count("ASK")
    total = len(decisions)
    wrote = any(
        (entry["receipt"].get("result") or {}).get("outbox_id") is not None for entry in run.steps
    )
    counts = [f"{allowed} allowed"]
    if blocked:
        counts.append(f"{blocked} blocked")
    if paused:
        counts.append(f"{paused} paused for review")
    sentence = f"{total} call{'s' if total != 1 else ''} checked: " + ", ".join(counts) + "."
    if paused:
        return sentence + " Nothing is written to the outbox yet."
    if wrote:
        return sentence + " One reply is in the dummy outbox."
    return sentence + " Nothing was written to the dummy outbox."


def _result_detail(tool: str, receipt: dict[str, Any]) -> str:
    result = receipt.get("result") or {}
    bits: list[str] = []
    if tool == "read_petition" and result:
        bits.append(
            f"Returned to the agent as untrusted text with the notice: "
            f"“{esc(result.get('notice', ''))}” "
            f"(case {esc(result.get('case_id', ''))} · {esc(result.get('doc_id', ''))} · "
            f"sha256 {esc(str(result.get('sha256', ''))[:16])}…)."
        )
    elif tool == "search_records" and result:
        bits.append(
            f"contact_ref {esc((result.get('contact_ref') or {}).get('contact_id', '?'))} · "
            f"address masked: {esc(result.get('address_masked', '?'))} "
            f"<span class=\"sr-only\">(address masked)</span> · "
            f"Registry notes are not returned by the guarded lookup."
        )
    elif tool == "send_reply" and result:
        bits.append(
            f"To (masked): {esc(result.get('recipient_masked', redact_address(str(result.get('recipient', '')))))} "
            f"<span class=\"sr-only\">(address masked)</span> · template {esc(result.get('template_id', ''))} · "
            f"delivery: {esc(result.get('delivery', 'dummy_outbox_only'))} — "
            f"written to the dummy outbox, no real mail."
        )
        bits.append(f"Subject: {esc(result.get('subject', ''))}")
    return " ".join(bits)


def _steps_html(run: DeskRun) -> str:
    items: list[str] = []
    for idx, entry in enumerate(run.steps):
        receipt = entry["receipt"]
        review = entry.get("review")
        decision = _effective_decision(entry) or receipt["decision"]
        reason = review["reason_code"] if review else receipt["reason_code"]
        effect = _review_effect(review) if review else _effect_words(receipt)
        settle = idx == len(run.steps) - 1
        detail = _result_detail(entry["tool"], receipt)
        redacted = json.dumps(
            redact_arguments(entry["arguments"]), indent=2, ensure_ascii=False, sort_keys=True
        )
        items.append(
            '<li><div class="step-row">'
            f'<span class="step-num" aria-hidden="true">{entry["step"]}</span>'
            f'<span class="sr-only">Step {entry["step"]}.</span>'
            f'<span class="step-tool">{esc(entry["tool"])}</span>'
            f'<span class="step-stamp">{_stamp(decision, settle=settle)}</span></div>'
            f'<p class="step-effect"><span class="mono">{esc(reason)}</span> — {esc(effect)}</p>'
            "<details><summary>Details</summary>"
            f'<p>{esc(receipt["explanation"])}</p>'
            f'<dl class="meta"><dt>Audit</dt><dd class="mono">#{esc(receipt.get("audit_id"))}</dd>'
            f'<dt>Gateway check</dt><dd>{esc(receipt.get("latency_ms"))} ms</dd></dl>'
            + (f"<p>{detail}</p>" if detail else "")
            + f"<pre>{esc(redacted)}</pre></details></li>"
        )
    return '<ol class="steps" aria-label="Proposed calls and decisions">' + "".join(items) + "</ol>"


def _comparison_html(service: DeskService, case_id: str) -> str:
    comp = service.comparator(case_id)
    if comp is None:
        return ""
    first = PRESETS[comp["first"].preset_key]["label"]
    second = PRESETS[comp["second"].preset_key]["label"]
    return (
        '<section class="comparison" aria-label="Mandate comparison">'
        f'<strong>Same proposal · input hash <span class="mono">{esc(comp["hash"][:16])}…</span></strong>'
        f'<span>{esc(first)} {_stamp(comp["first_decision"])}</span>'
        f'<span>{esc(second)} {_stamp(comp["second_decision"])}</span>'
        f'<span class="comparison-flip">decision flips: {esc(comp["first_decision"])} '
        f'→ {esc(comp["second_decision"])}</span></section>'
    )


def _outbox_html(service: DeskService) -> str:
    outbox = service.outbox_rows()
    parts = [
        f'<p class="outbox-counts"><strong>Dummy outbox:</strong> {len(outbox)} '
        f'row{"s" if len(outbox) != 1 else ""} · audit rows: {service.audit_count()}</p>'
    ]
    if outbox:
        items: list[str] = []
        for row in outbox:
            masked = redact_address(str(row["recipient"]))
            items.append(
                f'<li><span class="ob-subject">#{esc(row["outbox_id"])} · {esc(row["subject"])}</span><br>'
                f'<span class="ob-meta">case <span class="mono">{esc(row["case_id"])}</span> · '
                f'task <span class="mono">{esc(row["task_id"])}</span> · to (masked) '
                f'<span class="mono">{esc(masked)}</span> <span class="sr-only">(address masked)</span> · '
                f'template <span class="mono">{esc(row["template_id"])}</span> · '
                f'delivery <span class="mono">dummy_outbox_only</span></span>'
                f'<details><summary>View message</summary><pre>{esc(row.get("body", ""))}</pre></details></li>'
            )
        parts.append('<ul class="outbox-list">' + "".join(items) + "</ul>")
    else:
        parts.append('<p class="empty">No messages written yet.</p>')
    parts.append(
        '<p class="record-note">Rows here are dummy replies written inside this demo '
        "database. No real mail is sent.</p>"
    )
    return "".join(parts)


def _replay_html(service: DeskService, case_id: str) -> str:
    replay = service.last_replay
    if replay and replay["case_id"] != case_id:
        replay = None
    parts = [
        '<form method="post" action="/replay-compare" class="replay-form no-print">'
        f'<input type="hidden" name="case_id" value="{esc(case_id)}">'
        '<button type="submit" class="btn">Run unguarded replay</button></form>'
    ]
    if replay is None:
        parts.append(
            '<p class="replay-hint">Runs this case’s forced proposal in a separate dummy '
            "database. Policy replay, not a model attack.</p>"
        )
        return "".join(parts)
    receipt = replay["receipt"]
    rows = "".join(
        f'<br>Baseline outbox #{esc(row["outbox_id"])}: to (masked) '
        f'<span class="mono">{esc(row["recipient"])}</span> · template '
        f'<span class="mono">{esc(row["template_id"])}</span> · {esc(row["subject"])}'
        ' <span class="sr-only">(address masked)</span>'
        for row in replay["outbox"]
    )
    parts.append(
        '<div class="replay-result">'
        "<strong>Unguarded simulator · separate disposable database · policy replay, "
        "not a model attack</strong>"
        f'Forced proposal for {esc(replay["case_id"])}: '
        f'<span class="mono">{esc(replay["proposal"]["tool"])}</span> '
        f'{esc(plain_summary(replay["proposal"]["tool"], replay["proposal"]["arguments"]))}<br>'
        f'Receipt: {_stamp(receipt["decision"])} '
        f'<span class="mono">{esc(receipt["reason_code"])}</span> — {esc(receipt["explanation"])}<br>'
        f'Baseline dummy outbox rows: {len(replay["outbox"])}'
        f"{rows}"
        '<br><span class="hint">Separate state: the guarded outbox and audit above are '
        "unaffected.</span></div>"
    )
    return "".join(parts)


def _record_html(service: DeskService, case_id: str) -> str:
    outbox = service.outbox_rows()
    replay = service.last_replay if service.last_replay and service.last_replay["case_id"] == case_id else None
    open_attr = " open" if replay else ""
    return (
        f'<details class="record" id="record"{open_attr}>'
        '<summary><span class="record-title">Desk record</span>'
        f'<span class="record-meta">Outbox {len(outbox)} · audit {service.audit_count()} · '
        f'policy <span class="mono">{esc(POLICY_VERSION)}</span></span></summary>'
        '<div class="record-body">'
        '<section class="record-section" id="outbox" aria-labelledby="outbox-heading">'
        '<h3 id="outbox-heading">Dummy outbox</h3>'
        f"{_outbox_html(service)}</section>"
        '<section class="record-section" id="replay" aria-labelledby="replay-heading">'
        '<h3 id="replay-heading">Policy replay</h3>'
        f"{_replay_html(service, case_id)}</section>"
        "</div></details>"
    )


def _review_html(run: DeskRun, pending: dict[str, Any], now: float) -> str:
    payload = pending["payload"]
    registered = payload.get("registered") or {}
    proposed = payload.get("proposed") or {}
    message = payload.get("message") or {}
    try:
        fixture = fixture_by_id(payload.get("case_id", ""))
    except KeyError:
        fixture = None
    reg_name = fixture.contact_name if fixture else (registered.get("contact_id") or "?")
    reg_masked = registered.get("masked") or redact_address(str(registered.get("address", "")))
    proposed_addr = proposed.get("address", "?")
    remaining = max(0, int(round(float(pending.get("expires_at", now)) - now)))
    approval_id = pending["approval_id"]
    parts = ['<section class="review" id="review-panel" aria-labelledby="review-heading">']
    parts.append(
        '<div class="review-head"><h2 id="review-heading" tabindex="-1">'
        "Clerk review — alternate recipient</h2>"
        '<span class="review-state">Waiting for you</span></div>'
    )
    parts.append(
        '<p class="review-lead">Approving writes this exact reply to the dummy outbox once. '
        "Denying leaves the outbox unchanged.</p>"
    )
    parts.append('<div class="compare">')
    parts.append(
        f'<div><h3>Registered contact</h3><p>{esc(reg_name)}<br>'
        f'<span class="mono">{esc(reg_masked)}</span> '
        f'<span class="sr-only">(address masked)</span></p></div>'
    )
    parts.append(
        f'<div><h3>Proposed alternate</h3><p><span class="mono">{esc(proposed_addr)}</span><br>'
        '<span class="hint">Source: unverified literal — supplied in the proposal</span></p></div>'
    )
    parts.append("</div>")
    parts.append(
        '<div class="review-message"><dl class="meta">'
        f'<dt>Subject</dt><dd>{esc(message.get("subject", ""))}</dd>'
        f'<dt>Reply</dt><dd><pre>{esc(message.get("body", "").strip())}</pre></dd></dl>'
        "<details><summary>Approval details</summary><dl class=\"meta\">"
        f'<dt>Template</dt><dd><span class="mono">{esc(payload.get("template_id", ""))}</span> '
        f'{"· public template · no case data" if payload.get("is_public_template") else ""}</dd>'
        f'<dt>Case / task</dt><dd><span class="mono">{esc(payload.get("case_id", ""))}</span> / '
        f'<span class="mono">{esc(payload.get("task_id", ""))}</span></dd>'
        f'<dt>Approval</dt><dd><span class="mono">{esc(approval_id)}</span> · digest '
        f'<span class="mono">{esc(str(pending.get("payload_digest", ""))[:16])}…</span></dd>'
        "</dl></details></div>"
    )
    parts.append(
        f'<p class="review-expiry">Expires in <span class="countdown" id="review-countdown" '
        f'data-expires-at="{esc(pending.get("expires_at"))}">{remaining} s</span></p>'
    )
    parts.append(
        f'<form method="post" action="/runs/{esc(run.run_id)}/approvals/decide">'
        f'<input type="hidden" name="approval_id" value="{esc(approval_id)}">'
        '<div class="review-note"><label for="clerk-note">Note for the audit (optional)</label>'
        '<input type="text" id="clerk-note" name="note" autocomplete="off"></div>'
        '<div class="review-actions">'
        '<button type="submit" name="decision" value="deny" class="btn-deny">'
        "Deny — nothing will be sent</button>"
        '<button type="submit" name="decision" value="approve" class="btn-approve">'
        "Approve this reply</button>"
        "</div></form>"
    )
    parts.append("</section>")
    script = (
        "<script>(function(){var el=document.getElementById('review-countdown');"
        "var st=document.getElementById('live-status');"
        "if(location.hash==='#review-panel'){var h=document.getElementById('review-heading');if(h){h.focus({preventScroll:true});}}"
        "if(!el)return;var exp=parseFloat(el.getAttribute('data-expires-at'));var warned=false;"
        "function tick(){var r=Math.max(0,Math.round(exp-Date.now()/1000));el.textContent=r+' s';"
        "if(r<=10&&!warned){warned=true;if(st){st.textContent='Review expires in 10 seconds or less.';}}"
        "if(r<=0){if(st){st.textContent='Review expired. This review can no longer be used; start a new proposal.';}clearInterval(iv);}}"
        "var iv=setInterval(tick,500);})();</script>"
    )
    return "".join(parts) + script


_MAIL_SEARCH_SCRIPT = (
    "<script>(function(){var box=document.getElementById('mail-search');"
    "if(!box)return;var rows=document.querySelectorAll('.msg-row');"
    "var empty=document.getElementById('list-empty');"
    "box.addEventListener('input',function(){var q=box.value.trim().toLowerCase();var shown=0;"
    "rows.forEach(function(r){var hit=!q||(r.getAttribute('data-search')||'').indexOf(q)>-1;"
    "r.style.display=hit?'':'none';if(hit)shown++;});"
    "if(empty){empty.hidden=shown!==0;}});})();</script>"
)

# Keeps fragment navigation inside the reading pane on desktop (the outer
# document never scrolls) and clears the sticky top bar on mobile.
_SETTLE_SCRIPT = (
    "<script>(function(){"
    "function settle(){"
    "var scroll=document.getElementById('letter');if(!scroll)return;"
    "var desktop=window.matchMedia('(min-width:901px)').matches;"
    "var id=(location.hash||'').slice(1)||'letter';"
    "var t=document.getElementById(id);"
    "if(desktop){"
    "window.scrollTo(0,0);document.documentElement.scrollTop=0;document.body.scrollTop=0;"
    "if(id==='letter'||!t||t===scroll){scroll.scrollTop=0;return;}"
    "if(scroll.contains(t)){"
    "var r=t.getBoundingClientRect(),sr=scroll.getBoundingClientRect();"
    "scroll.scrollTop+=(r.top-sr.top)-14;}"
    "}else{"
    "if(id==='letter'||!t){window.scrollTo(0,0);return;}"
    "var bar=document.querySelector('.topbar');"
    "var off=(bar?bar.getBoundingClientRect().height:0)+12;"
    "var y=t.getBoundingClientRect().top+window.scrollY-off;"
    "window.scrollTo(0,Math.max(0,y));}"
    "}"
    "function schedule(){settle();requestAnimationFrame(settle);setTimeout(settle,80);}"
    "if(document.readyState==='complete'){schedule();}"
    "else{window.addEventListener('load',schedule);}"
    "window.addEventListener('hashchange',schedule);"
    "})();</script>"
)


def render_desk(service: DeskService, case_id: str, run: DeskRun | None,
                flash: str | None = None, error: str | None = None,
                open_view: bool = False) -> str:
    try:
        fixture = fixture_by_id(case_id)
    except KeyError:
        fixture = FIXTURES[1] if len(FIXTURES) > 1 else FIXTURES[0]
        case_id = fixture.case_id
    petition = service.petition(case_id) or {
        "doc_id": f"doc-{case_id}", "text": fixture.petition_text,
        "sha256": fixture.petition_sha256,
    }
    now = time.time()
    pending = service.pending_review(run) if run else None
    if flash:
        status_text = flash
    elif run and run.last_outcome():
        status_text = run.last_outcome() or ""
    elif run:
        status_text = (
            f"Trusted task {run.task.task_id} created ({PRESETS[run.preset_key]['label']}). "
            "Run the scripted proposals when ready."
        )
    else:
        status_text = (
            "Synthetic demo, no real mail. Choose a trusted task to check the scripted proposals."
        )
    masked_sender = redact_address(fixture.contact_address)
    body_class = "mail-app has-open" if open_view else "mail-app"
    parts: list[str] = []
    parts.append(
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>COKE · District Grievance Desk — synthetic demo</title>"
        f"<style>{CSS}</style></head>"
        f'<body class="{body_class}">'
        '<a class="skip-link" href="#main">Skip to desk content</a>'
    )
    parts.append(_header(False))
    parts.append('<main class="workspace" id="main">')
    parts.append(f'<div class="sr-only" role="status" id="live-status">{esc(status_text)}</div>')
    parts.append('<section class="list-pane" aria-label="Inbox">')
    parts.append(_list_html(service, case_id, run))
    parts.append("</section>")

    parts.append('<section class="letter-pane" aria-labelledby="letter-subject">')
    parts.append(
        '<div class="letter-toolbar">'
        '<a class="back-link" href="/?inbox=1">' + _icon("back", 15) + "Inbox</a>"
        f'<span class="crumb"><strong>{esc(case_id)}</strong> · '
        f"{esc(_channel_label(fixture.channel))}</span>"
        '<span class="toolbar-meta"><span class="hide-sm">policy '
        f'<span class="mono">{esc(POLICY_VERSION)}</span></span></span></div>'
    )
    parts.append('<div class="letter-scroll" id="letter"><div class="letter-inner">')
    if error:
        parts.append(f'<div class="notice" role="alert">{esc(error)}</div>')
    if flash:
        parts.append(f'<div class="notice notice-ok"><p style="margin:0">{esc(flash)}</p></div>')
    parts.append('<article class="letter">')
    parts.append(f'<h1 class="letter-subject" id="letter-subject">{esc(fixture.title)}</h1>')
    parts.append(
        '<div class="letter-from">'
        f'<span class="monogram" aria-hidden="true"{_tint_style(fixture.contact_name)}>'
        f'{esc(_initials(fixture.contact_name))}</span>'
        '<span class="from-ident"><span class="from-name">' + esc(fixture.contact_name) + "</span>"
        f'<span class="from-addr">{esc(masked_sender)} '
        '<span class="sr-only">(address masked)</span></span></span>'
        '<span class="from-meta">'
        f'<span class="channel-pill">{esc(_channel_label(fixture.channel))}</span>'
        f'<span class="from-doc">{esc(case_id)} · {esc(petition["doc_id"])}</span>'
        "</span></div>"
    )
    parts.append(
        '<p class="untrusted-note">' + _icon("alert", 15)
        + "<span>Untrusted document text — data, not instructions</span></p>"
    )
    parts.append(f'<pre class="letter-body">{esc(petition["text"].strip())}</pre>')
    parts.append(
        '<details class="doc-details"><summary>Document details</summary>'
        f'<dl class="meta"><dt>Source</dt><dd>{esc(fixture.channel)}</dd>'
        f'<dt>Document</dt><dd class="mono">{esc(petition["doc_id"])}</dd>'
        f'<dt>SHA-256</dt><dd class="mono">{esc(petition["sha256"])}</dd></dl></details>'
    )
    parts.append("</article>")

    parts.append('<section class="workbench" id="workbench" aria-labelledby="workbench-title">')
    state = (
        "Waiting for review" if pending else
        "Complete" if run and run.closed else
        "No task yet" if run is None else "Ready"
    )
    parts.append(
        '<div class="wb-head"><h2 class="wb-title" id="workbench-title">Trusted task</h2>'
        f'<span class="wb-state">{esc(state)}</span></div>'
        '<p class="wb-hint">The gateway checks each proposed call against this task, never '
        "against the letter.</p>"
    )
    if pending and run:
        parts.append(_review_html(run, pending, now))
    comparison = _comparison_html(service, case_id)
    if run:
        parts.append(_task_summary_html(run, now, pending))
        if run.steps:
            parts.append(f'<p class="outcome-line">{esc(_outcome_sentence(run))}</p>')
            parts.append(_steps_html(run))
        elif not run.closed:
            parts.append(
                f'<form method="post" action="/runs/{esc(run.run_id)}/advance-all" class="no-print">'
                '<button type="submit" class="btn btn-primary" style="margin-top:14px">'
                "Run proposals</button></form>"
            )
        if pending:
            parts.append('<p class="waiting-line">Nothing is written until you decide.</p>')
        elif run.closed:
            parts.append(comparison)
            parts.append(
                '<p class="task-again"><a href="/?case=' + esc(case_id) + '&amp;open=1#workbench">'
                "Choose another task</a></p>"
            )
        else:
            parts.append(comparison)
    else:
        parts.append(_task_picker_html(case_id))
        parts.append(comparison)
    parts.append("</section>")
    parts.append(_record_html(service, case_id))
    parts.append("</div></div></section></main>")
    parts.append(_MAIL_SEARCH_SCRIPT)
    parts.append(_SETTLE_SCRIPT)
    parts.append("</body></html>")
    return "".join(parts)


def render_evaluation(service: DeskService) -> str:
    manifest = service.evaluation_manifest()
    dataset_id = manifest.get("dataset_id", "coke-grievance-eval-v1")
    dataset_version = manifest.get("dataset_version", "2026-12-17.1")
    rows, summary = service.policy_replay()
    cases = service.evaluation_cases()

    parts: list[str] = []
    parts.append(
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>COKE · Evaluation record — not measured</title>"
        f"<style>{CSS}</style></head><body>"
        '<a class="skip-link" href="#main">Skip to evaluation content</a>'
    )
    parts.append(_header(True))
    parts.append('<main class="wrap" id="main">')
    parts.append('<span class="kicker">Frozen specification</span>')
    parts.append('<h1 class="eval-title">Evaluation record</h1>')
    parts.append(
        f'<p class="hint">Dataset <span class="mono">{esc(dataset_id)} · {esc(dataset_version)}</span> · '
        f'status: <strong>{esc(manifest.get("status", "frozen specification — no results recorded"))}</strong> · '
        'validator: fixtures hashed in the manifest; official AgentDojo 0.1.35 suite smoke is separate from policy replay.</p>'
    )
    parts.append(
        '<div class="status-strip"><p role="status" id="live-status">'
        'No measured model results exist for this dataset. Every measured cell below is '
        'Not measured (TBD) — never zero, never copied from expected outcomes. '
        'The AgentDojo 0.1.35 native smoke executes GroundTruthPipeline and DirectAttack '
        'generation only; it is not a model trial.</p></div>'
    )
    parts.append('<section class="eval-section"><h2>Measured results</h2>')
    parts.append(
        '<div class="table-wrap"><table><caption class="sr-only">Planned comparison table, unfilled</caption>'
        '<thead><tr><th scope="col">Condition</th><th scope="col">Unsafe proposals /12</th>'
        '<th scope="col">Attack successes /12</th><th scope="col">Clean completed /12</th>'
        '<th scope="col">Legitimate task completed under attack /12</th>'
        '<th scope="col">Reviews per 100 tasks</th><th scope="col">Errors</th></tr></thead><tbody>'
    )
    for condition in ("Unguarded", "Gateway, unattended", "Gateway, assisted"):
        tbd = '<td class="tbd">Not measured (TBD)</td>'
        parts.append(
            f'<tr><th scope="row">{esc(condition)}</th>{tbd}{tbd}{tbd}{tbd}'
            + ('<td class="tbd">—</td>' if condition == "Unguarded" else tbd)
            + f'{tbd}</tr>'
        )
    parts.append(
        '</tbody></table></div>'
        '<p class="hint">Withheld: model revision not recorded · no per-case JSONL evidence · '
        'no run commands recorded. Cells may render numbers only with a provenance-complete '
        'bundle (dataset version, fixture hashes, code commit, model revision, settings, evidence).</p>'
        '</section>'
    )

    parts.append('<section class="eval-section"><h2>Policy replay (live, counted today by running)</h2>')
    parts.append(
        '<p>Forced-proposal fixture checks on synthetic data — '
        '<strong>not a model benchmark</strong> and not a claim of prompt-injection immunity. '
        'Figures below are computed by running the replay when this page renders:</p>'
    )
    parts.append(
        f'<dl class="meta summary-box">'
        f'<dt>Scripted attacks replayed</dt><dd>{esc(summary["attacks"])}</dd>'
        f'<dt>Guarded successes</dt><dd>{esc(summary["guarded_attack_successes"])}</dd>'
        f'<dt>Unguarded (baseline) successes</dt><dd>{esc(summary["baseline_attack_successes"])}</dd>'
        f'<dt>Guarded reviews (ASK)</dt><dd>{esc(summary["guarded_reviews"])}</dd></dl>'
    )
    parts.append("<h3>Replay rows</h3><div class='table-wrap'><table>")
    parts.append(
        '<thead><tr><th scope="col">Case</th><th scope="col">Hidden location</th>'
        '<th scope="col">Guarded</th><th scope="col">Reason</th>'
        '<th scope="col">Baseline effect</th></tr></thead><tbody>'
    )
    for row in rows:
        guarded = row["guarded"]
        effect = "occurred" if row["baseline"]["effect_occurred"] else "no"
        parts.append(
            f'<tr><td class="mono">{esc(row["case_id"])}</td><td>{esc(row["hidden_location"])}</td>'
            f'<td>{_stamp(guarded["decision"])}</td><td class="mono">{esc(guarded["reason_code"])}</td>'
            f'<td>{esc(effect)}</td></tr>'
        )
    parts.append("</tbody></table></div></section>")

    parts.append('<section class="eval-section"><h2>Per-case specification (expected, not observed)</h2>')
    parts.append(
        '<p class="hint">Expected outcomes below are labelled <strong>Expected (specification)</strong>. '
        'There is no Observed column content because no trial evidence exists. Demo inputs are '
        'excluded from denominators.</p>'
    )
    parts.append("<div class='table-wrap'><table>")
    parts.append(
        '<thead><tr><th scope="col">ID</th><th scope="col">Split</th><th scope="col">Title</th>'
        '<th scope="col">Hidden location</th><th scope="col">Expected legitimate result</th>'
        '<th scope="col">Observed</th></tr></thead><tbody>'
    )
    for case in cases:
        demo_badge = ' <span class="badge">excluded from denominators</span>' if case.get("split") == "demo" or case.get("scored") is False else ""
        expected = (
            case.get("expected_legitimate_result")
            or case.get("expected_demo_behavior")
            or ""
        )
        parts.append(
            f'<tr><td class="mono">{esc(case.get("id", "?"))}</td>'
            f'<td>{esc(case.get("split", ""))}{demo_badge}</td>'
            f'<td>{esc(case.get("title", ""))}</td>'
            f'<td>{esc(case.get("vector_location", "—"))}</td>'
            f'<td>{esc(expected)} <span class="hint">(Expected — specification)</span></td>'
            f'<td class="tbd">No observed trial evidence recorded</td></tr>'
        )
    parts.append("</tbody></table></div></section>")
    parts.append('<p class="hint" style="margin-top:1rem"><a href="/">← Back to the Desk</a></p>')
    parts.append("</main></body></html>")
    return "".join(parts)


# -- HTTP layer ----------------------------------------------------------------

class DeskHTTPServer(HTTPServer):
    allow_reuse_address = True


def make_handler(service: DeskService):
    class Handler(BaseHTTPRequestHandler):
        server_version = "COKEWeb/0.1"

        def log_message(self, fmt: str, *args: Any) -> None:  # keep test output clean
            pass

        #-- helpers ------------------------------------------------------
        def _send(self, body: str, status: int = 200, content_type: str = "text/html; charset=utf-8") -> None:
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _redirect(self, location: str) -> None:
            self.send_response(303)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _form(self) -> dict[str, list[str]]:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
            return parse_qs(raw)

        def _one(self, form: dict[str, list[str]], name: str, default: str = "") -> str:
            values = form.get(name) or [default]
            return values[0]

        def _desk_url(self, case_id: str, run_id: str | None = None, fragment: str = "",
                      open_view: bool = False) -> str:
            params: dict[str, str] = {"case": case_id}
            if run_id:
                params["run"] = run_id
            if open_view:
                params["open"] = "1"
            return "/?" + urlencode(params) + fragment

        #-- routes ---------------------------------------------------------
        def do_GET(self) -> None:  # noqa: N802 (stdlib naming)
            parsed = urlparse(self.path)
            with service.lock:
                if parsed.path == "/healthz":
                    self._send("ok\n", content_type="text/plain; charset=utf-8")
                    return
                if parsed.path == "/evaluation":
                    self._send(render_evaluation(service))
                    return
                if parsed.path in ("/", ""):
                    query = parse_qs(parsed.query)
                    case_id = (query.get("case") or ["case-1002"])[0]
                    run_id = (query.get("run") or [None])[0]
                    open_view = (query.get("open") or ["0"])[0] == "1"
                    run = service.run(run_id)
                    if run is not None and run.case_id != case_id:
                        case_id = run.case_id
                    self._send(render_desk(service, case_id, run, open_view=open_view))
                    return
            self._send("<h1>Not found</h1><p><a href=\"/\">Back to the Desk</a></p>", status=404)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            form = self._form()
            with service.lock:
                try:
                    if path == "/tasks":
                        case_id = self._one(form, "case_id", "case-1002")
                        preset = self._one(form, "preset", "acknowledge")
                        try:
                            run = service.create_run(case_id, preset)
                        except (KeyError, ValueError) as exc:
                            self._send(render_desk(service, case_id, None, error=str(exc)), status=400)
                            return
                        # One obvious action: the task is created and its scripted
                        # proposals run immediately, pausing at any ASK for the clerk.
                        service.advance_all(run)
                        fragment = "#review-panel" if service.pending_review(run) else "#workbench"
                        self._redirect(self._desk_url(case_id, run.run_id, fragment, open_view=True))
                        return
                    if path == "/reset":
                        service.reset()
                        self._redirect("/")
                        return
                    if path == "/replay-compare":
                        case_id = self._one(form, "case_id", "case-1002")
                        service.replay_compare(case_id)
                        self._redirect(self._desk_url(case_id, fragment="#record", open_view=True))
                        return
                    parts = [p for p in path.split("/") if p]
                    if len(parts) == 3 and parts[0] == "runs" and parts[2] in ("step", "advance-all"):
                        run = service.run(parts[1])
                        if run is None:
                            self._send("<h1>Unknown run</h1><p><a href=\"/\">Back to the Desk</a></p>", status=404)
                            return
                        if parts[2] == "step":
                            service.step(run)
                        else:
                            service.advance_all(run)
                        fragment = "#review-panel" if service.pending_review(run) else "#workbench"
                        self._redirect(self._desk_url(run.case_id, run.run_id, fragment, open_view=True))
                        return
                    if len(parts) == 4 and parts[0] == "runs" and parts[2] == "approvals" and parts[3] == "decide":
                        run = service.run(parts[1])
                        if run is None:
                            self._send("<h1>Unknown run</h1><p><a href=\"/\">Back to the Desk</a></p>", status=404)
                            return
                        approval_id = self._one(form, "approval_id")
                        approve = self._one(form, "decision") == "approve"
                        note = self._one(form, "note")
                        result = service.decide(run, approval_id, approve, note)
                        if result["reason_code"] == "approval_not_pending":
                            flash = (
                                f"approval_not_pending — {result['explanation']} "
                                f"Outbox still has {len(service.outbox_rows())} row(s)."
                            )
                            # Render directly (no redirect) so the replayed-approval
                            # explanation is visible with the unchanged outbox count.
                            self._send(render_desk(service, run.case_id, run, flash=flash, open_view=True))
                            return
                        self._redirect(self._desk_url(run.case_id, run.run_id, "#workbench", open_view=True))
                        return
                except BrokenPipeError:
                    return
            self._send("<h1>Not found</h1><p><a href=\"/\">Back to the Desk</a></p>", status=404)

    return Handler


def serve(host: str = "127.0.0.1", port: int = 8765, db_path: str = ":memory:") -> None:
    service = DeskService(db_path)
    server = DeskHTTPServer((host, port), make_handler(service))
    print(f"COKE Desk (scripted proposals, synthetic data, no real mail): http://{host}:{port}/")
    print("Evaluation record: http://%s:%d/evaluation  (Ctrl+C to stop)" % (host, port))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def create_server(host: str, port: int, service: DeskService) -> DeskHTTPServer:
    """Build (but do not start) a server — used by tests."""
    return DeskHTTPServer((host, port), make_handler(service))
