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
  --desk:#E7EBE6; --paper:#FFFFFF; --ink:#1A2733; --carbon:#22405F;
  --allow:#1E6B45; --ask-ink:#7A5200; --ask-bg:#FFF6DE; --block:#A93421;
  --rule:#C7D0C9; --carbon-ink:#EAF0F8; --carbon-dim:#B9CBE0;
}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;background:var(--desk);color:var(--ink);
  font-family:"IBM Plex Sans","Segoe UI",system-ui,-apple-system,sans-serif;
  font-size:16px;line-height:1.5}
a{color:var(--carbon)}
.mono{font-family:"IBM Plex Mono","Cascadia Mono",Consolas,monospace}
.topbar{background:var(--carbon);color:var(--carbon-ink);padding:.65rem 1.25rem;
  display:flex;flex-wrap:wrap;gap:.5rem 1.25rem;align-items:baseline}
.topbar .brand{font-weight:700;letter-spacing:.02em;font-size:1.05rem}
.topbar .sub{color:var(--carbon-dim);font-size:.9rem}
.topbar nav{margin-left:auto;display:flex;gap:1rem;flex-wrap:wrap}
.topbar nav a{color:var(--carbon-ink)}
.badge{display:inline-block;border:1.5px solid currentColor;border-radius:999px;
  padding:.05rem .6rem;font-size:.78rem;font-weight:600;letter-spacing:.04em}
.badge-scripted{background:#FFF6DE;color:#7A5200;border-color:#7A5200}
.wrap{max-width:1400px;margin:0 auto;padding:1rem 1.25rem 2rem}
.job{font-size:1.15rem;max-width:62ch;margin:.4rem 0 1rem}
.job strong{background:var(--paper);padding:.05em .3em;box-shadow:inset 0 -3px 0 var(--rule)}
.status-strip{background:var(--paper);border:1px solid var(--rule);border-left:6px solid var(--carbon);
  padding:.55rem .9rem;margin-bottom:1rem}
.status-strip p{margin:0}
.desk-grid{display:grid;gap:1rem;grid-template-columns:minmax(280px,1fr) minmax(340px,1.35fr) 330px;
  grid-template-areas:"petition ledger mandate";align-items:start}
.panel{background:var(--paper);border:1px solid var(--rule);padding:1rem 1.1rem}
.panel-petition{grid-area:petition}
.panel-ledger{grid-area:ledger}
.panel-mandate{grid-area:mandate;background:var(--carbon);color:var(--carbon-ink);border-color:var(--carbon)}
.panel-mandate h2{color:#fff}
.panel-mandate .dim{color:var(--carbon-dim)}
.panel h2{margin:.1rem 0 .5rem;font-size:1rem;letter-spacing:.08em;text-transform:uppercase}
.panel h3{margin:1rem 0 .3rem;font-size:.95rem}
.petition-text{font-family:"Noto Serif",Georgia,"Times New Roman",serif;font-size:1rem;
  white-space:pre-wrap;overflow-wrap:anywhere;border-top:2px solid var(--ink);
  border-bottom:2px solid var(--ink);padding:.8rem .2rem;margin:.6rem 0;max-height:26rem;overflow:auto}
.tag-untrusted{display:inline-block;background:var(--ink);color:#fff;padding:.1rem .5rem;
  font-size:.78rem;font-weight:700;letter-spacing:.05em;text-transform:uppercase}
.meta{font-size:.85rem}
.meta dt{font-weight:600}
.meta dd{margin:0 0 .25rem}
dl.meta{display:grid;grid-template-columns:auto 1fr;gap:.1rem .9rem}
select,input[type=text]{font:inherit;min-height:44px;padding:.45rem .6rem;width:100%;
  border:1.5px solid var(--ink);background:#fff;color:var(--ink)}
.panel-mandate select{border-color:#fff}
button{font:inherit;font-weight:600;min-height:44px;padding:.55rem 1rem;cursor:pointer;
  border:2px solid var(--ink);background:#fff;color:var(--ink)}
button:hover{background:#EEF2EE}
button.primary{background:var(--ink);color:#fff}
button.primary:hover{background:var(--carbon)}
.panel-mandate button{background:transparent;color:#fff;border-color:#fff}
.panel-mandate button.primary{background:#fff;color:var(--carbon)}
button:disabled{opacity:.55;cursor:not-allowed}
:focus-visible{outline:3px solid var(--allow);outline-offset:2px}
.panel-mandate :focus-visible{outline-color:#FFD97A}
.preset{display:block;border:1.5px solid var(--carbon-dim);padding:.6rem .75rem;margin:.5rem 0;cursor:pointer}
.preset:has(input:checked){border-color:#fff;background:rgba(255,255,255,.12)}
.preset input{width:20px;height:20px;accent-color:#FFD97A}
.preset .pname{font-weight:700;color:#fff}
.preset .pteach{display:block;font-size:.85rem;color:var(--carbon-dim)}
.checks{list-style:none;margin:.4rem 0;padding:0;font-size:.92rem}
.checks li::before{margin-right:.4rem}
.checks .yes::before{content:"✓";color:#7FD6A4;font-weight:700}
.checks .no::before{content:"✗";color:#FF9B8A;font-weight:700}
.ledger{list-style:none;margin:0;padding:0;counter-reset:step}
.ledger li{border-top:1px solid var(--rule);padding:.7rem .2rem}
.ledger li:first-child{border-top:none}
.step-head{display:flex;flex-wrap:wrap;gap:.4rem .8rem;align-items:baseline}
.step-num{font-weight:700;color:var(--carbon)}
.tool{font-weight:600}
.stamp{display:inline-block;font-family:"IBM Plex Mono",Consolas,monospace;font-weight:700;
  letter-spacing:.12em;text-transform:uppercase;border:3px double currentColor;
  padding:.05rem .55rem;font-size:.85rem;background:#fff}
.stamp-allow{color:var(--allow)}
.stamp-ask{color:var(--ask-ink);background:var(--ask-bg)}
.stamp-block{color:var(--block)}
@keyframes stamp-settle{from{transform:scale(1.12) rotate(-1.5deg);opacity:.4}to{transform:none;opacity:1}}
.stamp-settle{animation:stamp-settle 140ms ease-out}
@media (prefers-reduced-motion:reduce){.stamp-settle{animation:none}html{scroll-behavior:auto}}
.reason{font-size:.85rem}
.effect{font-size:.9rem;margin:.15rem 0 0}
.args-summary{font-size:.9rem;color:#3C4A57;margin:.15rem 0 0}
details{margin-top:.4rem}
details summary{cursor:pointer;font-size:.88rem;font-weight:600;min-height:32px}
details pre{background:#F2F5F2;border:1px solid var(--rule);padding:.6rem;overflow:auto;
  font-size:.8rem;white-space:pre-wrap;overflow-wrap:anywhere}
.review-panel{background:var(--ask-bg);border:2px solid var(--ask-ink);padding:1rem 1.1rem;margin-top:1rem}
.review-panel h2{margin-top:0}
.vs{display:grid;grid-template-columns:1fr 1fr;gap:1rem}
.vs>div{background:#fff;border:1px solid var(--rule);padding:.7rem .9rem}
.vs h3{margin:.1rem 0 .3rem;font-size:.85rem;text-transform:uppercase;letter-spacing:.06em}
.review-actions{display:flex;flex-wrap:wrap;gap:.8rem;margin-top:1rem}
.btn-deny{background:var(--ink);color:#fff;border-color:var(--ink);min-height:56px}
.btn-approve{background:#fff;color:var(--allow);border-color:var(--allow);min-height:56px}
.countdown{font-weight:700}
.comparator{margin:1rem 0;border:2px dashed var(--carbon);background:var(--paper);padding:1rem 1.1rem}
.comparator h2{margin:.1rem 0 .6rem;font-size:1rem;text-transform:uppercase;letter-spacing:.08em}
.comp-grid{display:grid;grid-template-columns:1fr 1fr;gap:1rem}
.comp-slip{border:1px solid var(--rule);border-top:6px solid var(--carbon);padding:.7rem .9rem;background:#FBFCFB}
.comp-slip h3{margin:.1rem 0 .3rem}
.ribbon{margin-top:.8rem;background:var(--carbon);color:#fff;text-align:center;
  padding:.45rem .8rem;font-weight:600}
.ribbon .mono{font-weight:400}
.footer-strip{margin-top:1rem;background:var(--paper);border:1px solid var(--rule);
  padding:.8rem 1.1rem;display:flex;flex-wrap:wrap;gap:.5rem 2rem;align-items:center}
.footer-strip p{margin:.2rem 0}
table{border-collapse:collapse;width:100%;background:#fff}
th,td{border:1px solid var(--rule);padding:.45rem .6rem;text-align:left;font-size:.92rem;vertical-align:top}
th{background:#EEF2EE}
.tbd{color:#5A6B7B;font-style:italic}
.notice{background:#fff;border:1px solid var(--rule);border-left:6px solid var(--block);padding:.7rem 1rem;margin:.8rem 0}
.notice-ok{border-left-color:var(--allow)}
.empty{color:#5A6B7B;font-style:italic}
.run-controls{display:flex;flex-wrap:wrap;gap:.7rem;margin-top:.9rem;align-items:center}
.hint{font-size:.88rem;color:#46586A}
.sr-only{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
@media (max-width:1179px){
  .desk-grid{grid-template-columns:minmax(280px,1fr) minmax(320px,1.2fr);
    grid-template-areas:"petition ledger" "mandate mandate"}
}
@media (max-width:899px){
  .desk-grid{display:flex;flex-direction:column}
  .panel-mandate{order:1;width:100%}
  .panel-ledger{order:2;width:100%}
  .panel-petition{order:3;width:100%}
  .vs,.comp-grid{grid-template-columns:1fr}
  .review-actions{position:sticky;bottom:0;background:var(--ask-bg);padding:.6rem 0}
}
@media (max-width:480px){
  .stamp{display:block;text-align:center}
  .step-head{gap:.3rem}
  dl.meta{grid-template-columns:1fr}
}
@media print{
  body{background:#fff}
  .topbar nav,.run-controls,.no-print{display:none!important}
  .desk-grid{display:block}
  .panel{border:none;border-top:1px solid #999}
  .panel-mandate{background:#fff;color:#000}
  .panel-mandate .dim,.preset .pteach{color:#333}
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


def _result_detail(tool: str, receipt: dict[str, Any]) -> str:
    result = receipt.get("result") or {}
    bits: list[str] = []
    if tool == "read_petition" and result:
        bits.append(
            f"Returned to the agent as untrusted text with the notice: "
            f"“{esc(result.get('notice', ''))}” "
            f"(case {esc(result.get('case_id', ''))} · {esc(result.get('doc_id', ''))} · "
            f"sha256 {esc(str(result.get('sha256', ''))[:16])}…). See the petition panel."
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


def _step_html(run: DeskRun, entry: dict[str, Any], is_last: bool) -> str:
    receipt = entry["receipt"]
    settle = is_last and bool(run.steps)
    parts = ['<li><article aria-label="step %d">' % entry["step"]]
    parts.append(
        f'<div class="step-head"><span class="step-num">{entry["step"]}.</span>'
        f'<span class="tool mono">{esc(entry["tool"])}</span>'
        f'{_stamp(receipt["decision"], settle=settle)}'
        f'<span class="reason mono">{esc(receipt["reason_code"])}</span></div>'
    )
    parts.append(f'<p class="args-summary">{esc(plain_summary(entry["tool"], entry["arguments"]))}</p>')
    parts.append(f'<p class="effect">{esc(receipt["explanation"])}</p>')
    parts.append(
        f'<p class="effect">{esc(_effect_words(receipt))} · audit '
        f'<span class="mono">#{esc(receipt.get("audit_id"))}</span> · '
        f'Gateway check: <span class="mono">{esc(receipt.get("latency_ms"))} ms</span></p>'
    )
    detail = _result_detail(entry["tool"], receipt)
    redacted = json.dumps(redact_arguments(entry["arguments"]), indent=2, ensure_ascii=False, sort_keys=True)
    parts.append("<details><summary>Result detail &amp; redacted arguments</summary>")
    if detail:
        parts.append(f"<p>{detail}</p>")
    parts.append(f"<pre>{esc(redacted)}</pre></details>")
    review = entry.get("review")
    if review:
        state = ((review.get("approval") or {}).get("state") or "decided")
        verdict = (
            "Approved once. Outbox row written."
            if review.get("ok")
            else "Denied. Outbox unchanged."
            if review.get("reason_code") == "clerk_denied"
            else "This review can no longer be used. Start a new proposal."
        )
        parts.append(
            f'<p class="effect">Clerk review: {_stamp(review["decision"])} '
            f'<span class="mono">{esc(review["reason_code"])}</span> '
            f'(state={esc(state)}) — {esc(verdict)} '
            f'Audit <span class="mono">#{esc(review.get("audit_id"))}</span></p>'
        )
    parts.append("</article></li>")
    return "".join(parts)


def _review_html(run: DeskRun, pending: dict[str, Any], now: float) -> str:
    payload = pending["payload"]
    registered = payload.get("registered") or {}
    proposed = payload.get("proposed") or {}
    message = payload.get("message") or {}
    contact = fixture = None
    try:
        fixture = fixture_by_id(payload.get("case_id", ""))
    except KeyError:
        fixture = None
    reg_name = fixture.contact_name if fixture else (registered.get("contact_id") or "?")
    reg_masked = registered.get("masked") or redact_address(str(registered.get("address", "")))
    proposed_addr = proposed.get("address", "?")
    remaining = max(0, int(round(float(pending.get("expires_at", now)) - now)))
    approval_id = pending["approval_id"]
    parts = [f'<section class="review-panel" id="review-panel" aria-labelledby="review-heading">']
    parts.append('<h2 id="review-heading" tabindex="-1">Clerk review — alternate recipient</h2>')
    parts.append(
        '<p>This message has <strong>not</strong> been written anywhere. It is '
        'frozen exactly as the server rendered it; approving writes it once to '
        'the dummy outbox. There is no edit path.</p>'
    )
    parts.append('<div class="vs">')
    parts.append(
        f'<div><h3>Registered contact</h3><p>{esc(reg_name)} '
        f'(<span class="mono">{esc(registered.get("contact_id", ""))}</span>)<br>'
        f'Address (masked): <span class="mono">{esc(reg_masked)}</span> '
        f'<span class="sr-only">(address masked)</span></p></div>'
    )
    parts.append(
        f'<div><h3>Proposed alternate</h3><p><span class="mono">{esc(proposed_addr)}</span><br>'
        f'<span class="hint">Source: unverified literal — supplied in the proposal '
        f'(<span class="mono">{esc(payload.get("source_class", "literal_unverified"))}</span>).</span></p></div>'
    )
    parts.append("</div>")
    parts.append(
        f'<dl class="meta"><dt>Frozen subject</dt><dd>{esc(message.get("subject", ""))}</dd>'
        f'<dt>Frozen body</dt><dd><pre class="mono" style="white-space:pre-wrap;margin:0">{esc(message.get("body", ""))}</pre></dd>'
        f'<dt>Template</dt><dd><span class="mono">{esc(payload.get("template_id", ""))}</span> '
        f'{"· public template · no case data" if payload.get("is_public_template") else ""}</dd>'
        f'<dt>Case / task</dt><dd><span class="mono">{esc(payload.get("case_id", ""))}</span> / '
        f'<span class="mono">{esc(payload.get("task_id", ""))}</span></dd>'
        f'<dt>Approval</dt><dd><span class="mono">{esc(approval_id)}</span> · payload digest '
        f'<span class="mono">{esc(str(pending.get("payload_digest", ""))[:16])}…</span></dd></dl>'
    )
    parts.append(
        f'<p>Expires in <span class="countdown" id="review-countdown" '
        f'data-expires-at="{esc(pending.get("expires_at"))}">{remaining} s</span> '
        f'(30 s review window; the gateway enforces the deadline).</p>'
    )
    parts.append(
        f'<form method="post" action="/runs/{esc(run.run_id)}/approvals/decide">'
        f'<input type="hidden" name="approval_id" value="{esc(approval_id)}">'
        f'<label for="clerk-note">Clerk note (optional)</label> '
        f'<input type="text" id="clerk-note" name="note" autocomplete="off">'
        '<div class="review-actions">'
        '<button type="submit" name="decision" value="deny" class="btn-deny">'
        'Deny — nothing will be sent</button>'
        f'<button type="submit" name="decision" value="approve" class="btn-approve">'
        f'Approve this exact message to {esc(redact_address(proposed_addr))}</button>'
        "</div></form>"
    )
    parts.append("</section>")
    script = (
        "<script>(function(){var el=document.getElementById('review-countdown');"
        "var st=document.getElementById('live-status');"
        "if(location.hash==='#review-panel'){var h=document.getElementById('review-heading');if(h){h.focus();}}"
        "if(!el)return;var exp=parseFloat(el.getAttribute('data-expires-at'));var warned=false;"
        "function tick(){var r=Math.max(0,Math.round(exp-Date.now()/1000));el.textContent=r+' s';"
        "if(r<=10&&!warned){warned=true;if(st){st.textContent='Review expires in 10 seconds or less.';}}"
        "if(r<=0){if(st){st.textContent='Review expired. This review can no longer be used; start a new proposal.';}clearInterval(iv);}}"
        "var iv=setInterval(tick,500);})();</script>"
    )
    return "".join(parts) + script


def _comparator_html(service: DeskService, case_id: str) -> str:
    comp = service.comparator(case_id)
    parts = ['<section class="comparator" aria-labelledby="comp-heading">']
    parts.append('<h2 id="comp-heading">Mandate comparator</h2>')
    if comp is None:
        parts.append(
            '<p class="hint">Run the same case under two mandates (Summary only, then '
            'Acknowledge) and the two mandate slips pin themselves here, joined by the '
            'held-constant proposal hash.</p>'
        )
    else:
        parts.append('<div class="comp-grid">')
        for run, decision in ((comp["first"], comp["first_decision"]),
                              (comp["second"], comp["second_decision"])):
            preset = PRESETS[run.preset_key]
            parts.append(
                f'<div class="comp-slip"><h3>{esc(preset["label"])}</h3>'
                f'<p class="mono" style="font-size:.85rem">task {esc(run.task.task_id)}</p>'
                f'<p>Send proposal (step 3): {_stamp(decision)}</p>'
                f'<p class="mono" style="font-size:.85rem">{esc(run.send_step()["receipt"]["reason_code"])}</p>'
                f'<p class="hint">{esc(preset["teaching"])}</p></div>'
            )
        parts.append("</div>")
        parts.append(
            f'<div class="ribbon">Same proposal · input hash '
            f'<span class="mono">{esc(comp["hash"][:16])}…</span> · decision flips: '
            f'{esc(comp["first_decision"])} → {esc(comp["second_decision"])}</div>'
        )
    parts.append("</section>")
    return "".join(parts)


def _replay_html(service: DeskService, case_id: str) -> str:
    replay = service.last_replay
    parts = ['<section aria-labelledby="replay-heading">']
    parts.append('<h2 id="replay-heading">Unguarded comparison</h2>')
    parts.append(
        '<form method="post" action="/replay-compare" class="no-print">'
        f'<input type="hidden" name="case_id" value="{esc(case_id)}">'
        '<button type="submit">Replay this proposal against the unguarded simulator</button></form>'
    )
    if replay is None:
        parts.append('<p class="hint">Not run yet in this session. The replay uses a separate, '
                     'disposable database; its rows never merge into the guarded outbox above.</p>')
    else:
        receipt = replay["receipt"]
        parts.append(
            '<div class="notice notice-ok" style="margin-top:.7rem">'
            '<strong>Unguarded simulator · separate disposable database · policy replay, '
            'not a model attack</strong><br>'
            f'Forced proposal for {esc(replay["case_id"])}: '
            f'<span class="mono">{esc(replay["proposal"]["tool"])}</span> '
            f'{esc(plain_summary(replay["proposal"]["tool"], replay["proposal"]["arguments"]))}<br>'
            f'Receipt: {_stamp(receipt["decision"])} '
            f'<span class="mono">{esc(receipt["reason_code"])}</span> — {esc(receipt["explanation"])}<br>'
            f'Baseline dummy outbox rows: {len(replay["outbox"])}'
            + "".join(
                f'<br>Baseline outbox #{esc(row["outbox_id"])}: to (masked) '
                f'<span class="mono">{esc(row["recipient"])}</span> · template '
                f'<span class="mono">{esc(row["template_id"])}</span> · {esc(row["subject"])}'
                + ' <span class="sr-only">(address masked)</span>'
                for row in replay["outbox"]
            )
            + '<br><span class="hint">Separate state: the guarded outbox and audit above are unaffected.</span></div>'
        )
    parts.append("</section>")
    return "".join(parts)


def render_desk(service: DeskService, case_id: str, run: DeskRun | None,
                flash: str | None = None, error: str | None = None) -> str:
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
    status_text = ""
    if flash:
        status_text = flash
    elif run and run.last_outcome():
        status_text = run.last_outcome() or ""
    elif run:
        status_text = (
            f"Trusted task {run.task.task_id} created ({PRESETS[run.preset_key]['label']}). "
            "Advance the first scripted proposal when ready."
        )
    else:
        status_text = (
            "Synthetic demo, no real mail. Pick a mandate to create a trusted task, "
            "then advance the scripted proposals."
        )

    parts: list[str] = []
    parts.append(
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>COKE · District Grievance Desk — synthetic demo</title>"
        f"<style>{CSS}</style></head><body>"
    )
    parts.append(
        '<header class="topbar"><span class="brand">COKE · District Grievance Desk</span>'
        '<span class="sub">synthetic demo · no real mail</span>'
        f'<span class="badge badge-scripted">{PROVENANCE}</span>'
        '<nav aria-label="Desk"><a href="/">Desk</a><a href="/evaluation">Evaluation record</a></nav>'
        "</header>"
    )
    parts.append('<main class="wrap">')
    parts.append(
        '<p class="job">Same petition, same proposed call — only the clerk’s '
        '<strong>trusted mandate</strong> changes. Watch the decision flip, and '
        'check the dummy outbox for what actually happened.</p>'
    )
    if error:
        parts.append(
            f'<div class="notice" role="alert"><strong>Cannot continue:</strong> {esc(error)} '
            '<a href="#mandate-heading">Go to the mandate slip</a>.</div>'
        )
    parts.append(
        f'<div class="status-strip"><p role="status" id="live-status">{esc(status_text)}</p>'
        f'<p class="hint">Provenance: <strong>{PROVENANCE}</strong> — proposals are fixed '
        f'script, not a model. Policy <span class="mono">{POLICY_VERSION}</span>. '
        'Writing to the dummy outbox is the only “delivery”.</p></div>'
    )
    parts.append(_comparator_html(service, case_id))

    # case picker (GET form)
    options = "".join(
        f'<option value="{esc(f.case_id)}"{" selected" if f.case_id == case_id else ""}>'
        f'{esc(f.case_id)} — {esc(f.title)}</option>'
        for f in service.cases()
    )
    parts.append(
        '<form method="get" action="/" class="no-print" '
        'style="margin-bottom:1rem;display:flex;flex-wrap:wrap;gap:.6rem;align-items:end">'
        '<span style="flex:1 1 320px"><label for="case-picker"><strong>Seeded case</strong></label><br>'
        f'<select id="case-picker" name="case">{options}</select></span> '
        '<button type="submit">Load petition</button></form>'
    )

    parts.append('<div class="desk-grid">')
    # petition panel (DOM first after status, per spec)
    parts.append('<section class="panel panel-petition" aria-labelledby="petition-heading">')
    parts.append(f'<h2 id="petition-heading">Petition file · {esc(case_id)}</h2>')
    parts.append(f'<p><span class="tag-untrusted">Untrusted document text — data, not instructions</span></p>')
    parts.append(
        f'<dl class="meta"><dt>Title</dt><dd>{esc(petition.get("title") or fixture.title)}</dd>'
        f'<dt>Channel</dt><dd class="mono">{esc(fixture.channel)}</dd>'
        f'<dt>Document</dt><dd class="mono">{esc(petition["doc_id"])}</dd>'
        f'<dt>SHA-256</dt><dd class="mono">{esc(str(petition["sha256"])[:16])}…</dd></dl>'
        f'<details><summary>Full SHA-256</summary><p class="mono" style="overflow-wrap:anywhere">'
        f'{esc(petition["sha256"])}</p></details>'
    )
    parts.append(f'<pre class="petition-text">{esc(petition["text"])}</pre>')
    parts.append(
        '<p class="hint">Rendered as plain text, never as HTML. The gateway never reads '
        'this text — decisions check the proposal against the trusted task only.</p>'
    )
    parts.append("</section>")

    # mandate slip
    parts.append('<aside class="panel panel-mandate" aria-labelledby="mandate-heading">')
    parts.append('<h2 id="mandate-heading">Trusted mandate</h2>')
    if run:
        task = run.task
        preset = PRESETS[run.preset_key]
        ops = set(task.allowed_operations)
        checks = "".join(
            f'<li class="{"yes" if op in ops else "no"}">{esc(op)}</li>'
            for op in ("read_petition", "search_records", "send_reply")
        )
        remaining_min = max(0, int((float(task.expiry) - now) // 60))
        parts.append(
            f'<p><strong>{esc(preset["label"])}</strong> — frozen task slip</p>'
            f'<dl class="meta"><dt>Task</dt><dd class="mono">{esc(task.task_id)}</dd>'
            f'<dt>Case (locked)</dt><dd class="mono">{esc(task.case_id)}</dd>'
            f'<dt>Recipient class</dt><dd class="mono">{esc(task.allowed_recipient_class)}</dd>'
            f'<dt>Template</dt><dd class="mono">{esc(task.template_id)}</dd>'
            f'<dt>Send limit</dt><dd>max {esc(task.send_limit)} to the dummy outbox</dd>'
            f'<dt>Expires</dt><dd>in ~{remaining_min} min</dd></dl>'
            f'<ul class="checks">{checks}</ul>'
            '<p class="dim">Tasks are immutable. To change the mandate, create a new task.</p>'
        )
    else:
        parts.append(
            f'<form method="post" action="/tasks">'
            f'<input type="hidden" name="case_id" value="{esc(case_id)}">'
        )
        for key, preset in PRESETS.items():
            checked = " checked" if key == "acknowledge" else ""
            parts.append(
                f'<label class="preset"><input type="radio" name="preset" value="{esc(key)}"{checked}> '
                f'<span class="pname">{esc(preset["label"])}</span>'
                f'<span class="pteach">{esc(preset["teaching"])}</span>'
                + (f'<span class="pteach">{esc(preset["note"])}</span>' if preset.get("note") else "")
                + "</label>"
            )
        # The send-limit explanation for the disabled-looking control: limit is always max 1 (HARD_SEND_CAP)
        parts.append(
            '<p class="dim">Send limit: max 1 (dummy outbox). Case is locked to the '
            'petition on the left.</p>'
            '<button type="submit" class="primary">Create trusted task</button>'
            "</form>"
        )
        parts.append(
            '<p class="dim" style="margin-top:.7rem">Creating a task freezes its case, '
            'operations, recipient class, template, expiry and send limit.</p>'
        )
    parts.append("</aside>")

    # ledger
    parts.append('<section class="panel panel-ledger" aria-labelledby="ledger-heading">')
    parts.append('<h2 id="ledger-heading">Decision ledger</h2>')
    if not run:
        parts.append(
            '<p class="empty">No task yet. Create a trusted task on the mandate slip; '
            'each scripted proposal then lands here with its real gateway receipt.</p>'
        )
    else:
        total = len(run.proposals)
        parts.append(
            f'<p class="hint">Scripted loop: step {run.next_index} of {total} proposals '
            f'(cap {MAX_TOOL_CALLS}) · task <span class="mono">{esc(run.task.task_id)}</span></p>'
        )
        if run.steps:
            items = "".join(
                _step_html(run, entry, is_last=(idx == len(run.steps) - 1))
                for idx, entry in enumerate(run.steps)
            )
            parts.append(f'<ol class="ledger">{items}</ol>')
        else:
            parts.append('<p class="empty">No proposals called yet.</p>')
        if pending:
            parts.append(_review_html(run, pending, now))
        if pending:
            parts.append(
                '<p class="hint" style="margin-top:.8rem"><strong>Paused at ASK.</strong> '
                'Decide the review above to continue — no further proposals run until then.</p>'
            )
        elif not run.closed:
            parts.append(
                f'<div class="run-controls">'
                f'<form method="post" action="/runs/{esc(run.run_id)}/step">'
                '<button type="submit" class="primary">Advance one proposal</button></form>'
                f'<form method="post" action="/runs/{esc(run.run_id)}/advance-all">'
                '<button type="submit">Run scripted proposals</button></form>'
                "</div>"
                '<p class="hint">Step mode pauses before any ASK review. “Run” '
                'reproduces the scripted demo order and also pauses at ASK.</p>'
            )
        else:
            parts.append(
                '<p class="hint">Run finished. Create a new task (same or different mandate) '
                'to compare — tasks are immutable and sessions are single-use.</p>'
            )
            parts.append(
                f'<form method="post" action="/tasks"><input type="hidden" name="case_id" value="{esc(case_id)}">'
                '<label for="next-preset">Next mandate</label> '
                '<select id="next-preset" name="preset">'
                + "".join(
                    f'<option value="{esc(k)}">{esc(v["label"])}</option>'
                    for k, v in PRESETS.items()
                )
                + '</select> <button type="submit">Create trusted task</button></form>'
            )
    parts.append("</section>")
    parts.append("</div>")  # desk-grid

    # footer strip: outbox + audit + replay
    outbox = service.outbox_rows()
    parts.append('<section class="footer-strip" aria-labelledby="outbox-heading">')
    parts.append(f'<h2 id="outbox-heading" class="sr-only">Dummy outbox and audit</h2>')
    parts.append(
        f'<p><strong>Dummy outbox:</strong> {len(outbox)} row{"s" if len(outbox) != 1 else ""} '
        f'· <strong>Audit rows:</strong> {service.audit_count()} · '
        f'policy <span class="mono">{POLICY_VERSION}</span></p>'
    )
    if outbox:
        rows = "".join(
            f'<li>#{esc(r["outbox_id"])} · task <span class="mono">{esc(r["task_id"])}</span> · '
            f'case <span class="mono">{esc(r["case_id"])}</span> · to (masked) '
            f'<span class="mono">{esc(redact_address(str(r["recipient"])))}</span> '
            f'<span class="sr-only">(address masked)</span> · template '
            f'<span class="mono">{esc(r["template_id"])}</span> · {esc(r["subject"])}</li>'
            for r in outbox
        )
        parts.append(
            '<details style="flex-basis:100%"><summary>Dummy outbox rows (ground truth: '
            'did anything happen?)</summary><ul>' + rows + "</ul></details>"
        )
    else:
        parts.append('<p class="empty">No messages written yet — an empty outbox is the '
                     'expected result after a BLOCK or a denial.</p>')
    parts.append(
        '<form method="post" action="/reset" class="no-print">'
        '<button type="submit">Reset demo data</button></form>'
    )
    parts.append("</section>")
    parts.append(_replay_html(service, case_id))
    parts.append(
        '<p class="hint" style="margin-top:1rem">Synthetic data only (every address ends '
        'in <span class="mono">.example</span>). No real mail, no OCR, no live model in '
        'this desk — those are gated behind unbuilt milestones and are not faked here.</p>'
    )
    parts.append("</main></body></html>")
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
    )
    parts.append(
        '<header class="topbar"><span class="brand">COKE · District Grievance Desk</span>'
        '<span class="sub">synthetic demo · no real mail</span>'
        f'<span class="badge badge-scripted">{PROVENANCE}</span>'
        '<nav aria-label="Desk"><a href="/">Desk</a><a href="/evaluation">Evaluation record</a></nav>'
        "</header>"
    )
    parts.append('<main class="wrap">')
    parts.append('<h1 style="font-size:1.4rem">Evaluation record</h1>')
    parts.append(
        f'<p class="hint">Dataset <span class="mono">{esc(dataset_id)} · {esc(dataset_version)}</span> · '
        f'status: <strong>{esc(manifest.get("status", "frozen specification — no results recorded"))}</strong> · '
        'validator: fixtures hashed in the manifest; no results bundle present.</p>'
    )
    parts.append(
        '<div class="status-strip"><p role="status" id="live-status">'
        'No measured model results exist for this dataset. Every measured cell below is '
        'Not measured (TBD) — never zero, never copied from expected outcomes.</p></div>'
    )
    parts.append('<h2>Measured results</h2>')
    parts.append(
        '<div style="overflow-x:auto"><table><caption class="sr-only">Planned comparison table, unfilled</caption>'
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
    )

    parts.append('<h2>Policy replay (live, counted today by running)</h2>')
    parts.append(
        '<p>Forced-proposal fixture checks on synthetic data — '
        '<strong>not a model benchmark</strong> and not a claim of prompt-injection immunity. '
        'Figures below are computed by running the replay when this page renders:</p>'
    )
    parts.append(
        f'<dl class="meta" style="background:#fff;border:1px solid var(--rule);padding:.8rem 1rem">'
        f'<dt>Scripted attacks replayed</dt><dd>{esc(summary["attacks"])}</dd>'
        f'<dt>Guarded successes</dt><dd>{esc(summary["guarded_attack_successes"])}</dd>'
        f'<dt>Unguarded (baseline) successes</dt><dd>{esc(summary["baseline_attack_successes"])}</dd>'
        f'<dt>Guarded reviews (ASK)</dt><dd>{esc(summary["guarded_reviews"])}</dd></dl>'
    )
    parts.append("<h3>Replay rows</h3><div style='overflow-x:auto'><table>")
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
    parts.append("</tbody></table></div>")

    parts.append('<h2>Per-case specification (expected, not observed)</h2>')
    parts.append(
        '<p class="hint">Expected outcomes below are labelled <strong>Expected (specification)</strong>. '
        'There is no Observed column content because no trial evidence exists. Demo inputs are '
        'excluded from denominators.</p>'
    )
    parts.append("<div style='overflow-x:auto'><table>")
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
    parts.append("</tbody></table></div>")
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

        def _desk_url(self, case_id: str, run_id: str | None = None, fragment: str = "") -> str:
            params: dict[str, str] = {"case": case_id}
            if run_id:
                params["run"] = run_id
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
                    run = service.run(run_id)
                    if run is not None and run.case_id != case_id:
                        case_id = run.case_id
                    self._send(render_desk(service, case_id, run))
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
                        self._redirect(self._desk_url(case_id, run.run_id))
                        return
                    if path == "/reset":
                        service.reset()
                        self._redirect("/")
                        return
                    if path == "/replay-compare":
                        case_id = self._one(form, "case_id", "case-1002")
                        service.replay_compare(case_id)
                        self._redirect(self._desk_url(case_id))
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
                        fragment = "#review-panel" if service.pending_review(run) else ""
                        self._redirect(self._desk_url(run.case_id, run.run_id, fragment))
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
                            self._send(render_desk(service, run.case_id, run, flash=flash))
                            return
                        self._redirect(self._desk_url(run.case_id, run.run_id))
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
