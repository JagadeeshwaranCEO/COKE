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
  --bg:#F4F6FA; --surface:#FFFFFF; --surface-2:#F8FAFC; --tint:#EEF2F7;
  --ink:#17212B; --ink-2:#3E5069; --muted:#5B6B82; --faint:#8496AC;
  --line:#E2E8F0; --line-2:#CBD5E1;
  --navy:#2453CA; --navy-deep:#1C43A7;
  --allow-ink:#14663F; --allow-bg:#E9F5EE; --allow-line:#B9DFCB;
  --ask-ink:#7C4A03; --ask-bg:#FEF6DE; --ask-line:#EBD9A3;
  --block-ink:#A5271B; --block-bg:#FDECEA; --block-line:#F3C2BB;
  --radius:12px; --radius-sm:8px;
  --shadow-sm:0 1px 2px rgba(23,33,43,.05),0 2px 10px rgba(23,33,43,.04);
  --shadow-md:0 6px 24px rgba(23,33,43,.09),0 1px 3px rgba(23,33,43,.05);
}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--ink);
  font-family:"IBM Plex Sans","Segoe UI",system-ui,-apple-system,"Helvetica Neue",sans-serif;
  font-size:16px;line-height:1.6;-webkit-font-smoothing:antialiased}
a{color:var(--navy);text-underline-offset:2px}
a:hover{color:var(--navy-deep)}
.mono{font-family:"IBM Plex Mono","Cascadia Mono",Consolas,monospace}
.skip-link{position:absolute;left:1rem;top:-4rem;z-index:600;background:var(--navy);color:#fff;
  padding:.55rem 1rem;border-radius:0 0 8px 8px;font-weight:600;text-decoration:none;transition:top .15s}
.skip-link:focus{top:0;color:#fff}
.sr-only{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
.topbar{background:white;border-bottom:1px solid var(--line)}
.wrap,.bar-content{max-width:1380px;margin:auto;padding:0 3.5%}
.bar-content,.brand,.bar-content nav,.page-title,.file-info,.outcome,.comparison{display:flex;align-items:center;gap:20px}
.bar-content{min-height:70px}
.brand{font:bold 21px Arial,sans-serif;letter-spacing:-.8px;gap:9px}
.topbar nav{gap:24px;margin-left:28px}
.topbar nav a{font-size:14px;color:var(--muted);text-decoration:none;font-weight:600;padding:22px 0;border-bottom:3px solid transparent}
.topbar nav a:hover,.topbar nav a[aria-current]{color:var(--navy);border-color:currentColor}
.sub{margin-left:auto;color:var(--muted);font-size:13px}
.badge{font-size:12px;background:#EDF2FF;color:#244EAD;padding:5px 11px;border-radius:6px;font-weight:600}
.wrap{padding-block:30px 45px}
.page-title{justify-content:space-between;margin:0 0 24px}
.page-title h1{font-size:1.85rem;line-height:1.25;letter-spacing:-.04em;margin:0}
.page-title p{margin:5px 0 0;color:var(--muted);font-size:.94rem}
.comparison{padding:16px 24px;background:#192C50;color:white;border-radius:12px;margin:0 0 20px;gap:28px}
.comparison .hint{color:#C6D6F6;font-size:13px}
.comparison>div:first-child{margin-right:auto}
.outcome{font-size:15px;font-weight:600;gap:12px}
.kicker{display:block;font-size:.72rem;font-weight:700;letter-spacing:.13em;text-transform:uppercase;color:var(--muted);margin:0 0 .3rem}
.desk-grid{display:grid;gap:18px;grid-template-columns:minmax(0,1.17fr) minmax(0,.94fr) minmax(0,1.2fr)}
.panel{min-width:0;background:white;border:1px solid var(--line);border-radius:var(--radius);
  box-shadow:var(--shadow-sm);padding:22px;font-size:.92rem;overflow-wrap:anywhere}
.panel h2{margin:0 0 18px;font-size:1.08rem;display:flex;gap:10px;align-items:center;letter-spacing:-.02em}
.desk-grid h2{padding-bottom:16px;border-bottom:1px solid var(--line)}
.panel h2 svg{color:var(--navy)}
.panel h3{margin:14px 0 10px;line-height:1.4;font-size:1.06rem;letter-spacing:-.02em}
.file-info{justify-content:space-between;color:var(--muted);font-size:13px}
.petition-text{font:15px/1.5 Georgia,serif;white-space:pre-wrap;overflow-wrap:anywhere;
  margin:0 0 12px;color:#38435B;background:none;padding:0;border:none}
.tag-untrusted{background:#fff4de;color:#89510A;border-radius:5px;font-weight:600;padding:2px 8px;font-size:12px}
.panel-mandate button.primary{width:100%;margin-top:8px}
.panel-mandate .dim{font-size:13px;margin-bottom:0}
.planned li:before{background:var(--surface-2);color:var(--muted)}
.ready{background:var(--surface-2);padding:14px;text-align:center;color:var(--muted);border-radius:8px}
.meta{font-size:.9rem}
.meta dt{color:var(--muted);font-size:.82rem;font-weight:500}
.meta dd{margin:0;font-weight:500;color:var(--ink);overflow-wrap:anywhere}
dl.meta{display:grid;grid-template-columns:auto 1fr;gap:.4rem 1rem}
label{font-weight:600;font-size:.92rem}
select,input[type=text]{font:inherit;font-size:.95rem;min-height:48px;padding:.55rem .8rem;width:100%;
  border:1px solid var(--line-2);border-radius:var(--radius-sm);background:#fff;color:var(--ink);
  transition:border-color .15s,box-shadow .15s}
select:hover,input[type=text]:hover{border-color:#94A9C2}
select:focus,input[type=text]:focus{outline:none;border-color:var(--navy);box-shadow:0 0 0 3px rgba(30,58,95,.18)}
button{font:inherit;font-size:.95rem;font-weight:600;min-height:48px;padding:.6rem 1.15rem;cursor:pointer;
  border-radius:var(--radius-sm);border:1px solid var(--line-2);background:#fff;color:var(--ink);
  transition:background .15s,border-color .15s,transform .15s,box-shadow .15s}
button:hover{background:var(--surface-2);border-color:#94A9C2}
button.primary{background:var(--navy);color:#fff;border-color:var(--navy);box-shadow:var(--shadow-sm)}
button.primary:hover{background:var(--navy-deep);border-color:var(--navy-deep);transform:translateY(-1px)}
button:disabled{opacity:.55;cursor:not-allowed;transform:none}
:focus-visible{outline:3px solid rgba(30,58,95,.45);outline-offset:2px;border-radius:4px}
.preset{display:block;background:#fff;border:1px solid var(--line-2);border-radius:10px;
  padding:.85rem 1rem;margin:.6rem 0;cursor:pointer;transition:border-color .15s,background .15s,box-shadow .15s}
.preset:hover{border-color:#94A9C2}
.preset:has(input:checked){border-color:var(--navy);background:#F4F7FF;box-shadow:0 0 0 1px var(--navy),var(--shadow-sm)}
.preset input{width:18px;height:18px;accent-color:var(--navy);vertical-align:-3px;margin-right:.35rem}
.preset .pname{font-weight:650;color:var(--ink)}
.preset .pteach{display:block;padding-left:31px;font-size:.88rem;line-height:1.5;color:var(--muted);margin-top:.15rem}
.checks{list-style:none;margin:.7rem 0;padding:0;font-size:.9rem;display:flex;flex-direction:column;gap:.3rem}
.checks li{display:flex;align-items:center;gap:.5rem;font-weight:500}
.checks li::before{display:inline-flex;align-items:center;justify-content:center;width:20px;height:20px;flex:none;
  border-radius:999px;font-size:.72rem;font-weight:700}
.checks .yes::before{content:"✓";background:var(--allow-bg);color:var(--allow-ink);border:1px solid var(--allow-line)}
.checks .no::before{content:"✕";background:var(--surface-2);color:var(--muted);border:1px solid var(--line-2)}
.panel .dim{color:var(--muted)}
.case-picker{display:flex;align-items:center;gap:10px;max-width:53%}.case-picker .field{min-width:0}.case-picker button{flex:none}
.case-picker .field{flex:1 1 400px}
.case-picker label{display:block;margin-bottom:.35rem}
.ledger{list-style:none;margin:.4rem 0 0;padding:0;counter-reset:step}
.ledger li{position:relative;padding:1.15rem 0 1.15rem 2.6rem;border-top:1px solid var(--line)}
.ledger li:first-child{border-top:none;padding-top:.6rem}
.ledger li::before{content:counter(step);counter-increment:step;position:absolute;left:0;top:1.2rem;
  width:28px;height:28px;display:flex;align-items:center;justify-content:center;border-radius:999px;
  background:var(--surface-2);border:1px solid var(--line-2);font-size:.82rem;font-weight:700;color:var(--navy)}
.ledger li:first-child::before{top:.65rem}
.step-head{display:flex;flex-wrap:wrap;gap:.45rem .8rem;align-items:center}
.step-num{font-weight:700;color:var(--muted);font-size:.9rem}
.tool{margin-right:auto;font-weight:600;font-size:.95rem;color:var(--ink)}
.stamp{display:inline-flex;align-items:center;gap:.35rem;font-family:"IBM Plex Mono",Consolas,monospace;
  font-weight:700;letter-spacing:.1em;text-transform:uppercase;border-radius:999px;
  border:1px solid;padding:.22rem .7rem;font-size:.76rem}
.stamp::before{content:"";width:7px;height:7px;border-radius:999px;background:currentColor;flex:none}
.stamp-allow{color:var(--allow-ink);background:var(--allow-bg);border-color:var(--allow-line)}
.stamp-ask{color:var(--ask-ink);background:var(--ask-bg);border-color:var(--ask-line)}
.stamp-block{color:var(--block-ink);background:var(--block-bg);border-color:var(--block-line)}
@keyframes stamp-settle{from{transform:scale(1.07);opacity:.45}to{transform:none;opacity:1}}
.stamp-settle{animation:stamp-settle 160ms ease-out}
@media (prefers-reduced-motion:reduce){.stamp-settle{animation:none}html{scroll-behavior:auto}*{transition:none!important}}
.reason{font-size:.78rem;overflow-wrap:anywhere;color:var(--muted)}
.effect{font-size:.95rem;line-height:1.55;color:var(--ink-2);margin:.3rem 0 0}
.args-summary{font-size:.92rem;color:var(--muted);margin:.3rem 0 0}
.step-meta{font-size:.85rem;color:var(--muted);margin:.3rem 0 0}
details{margin-top:.5rem}
details summary{cursor:pointer;font-size:.88rem;font-weight:600;color:var(--navy);min-height:36px;padding:.35rem 0}
details summary:hover{color:var(--navy-deep);text-decoration:underline}
details pre{background:var(--surface-2);border:1px solid var(--line);border-radius:var(--radius-sm);
  padding:.85rem 1rem;overflow:auto;font-size:.82rem;line-height:1.55;white-space:pre-wrap;overflow-wrap:anywhere}
.review-panel{background:#FFFEF8;border:1px solid var(--ask-line);border-top:4px solid #D9A62E;
  border-radius:var(--radius);box-shadow:var(--shadow-md);padding:1.5rem 1.6rem;margin-top:1.25rem}
.review-panel h2{margin-top:0;font-size:1.25rem}
.vs{display:grid;grid-template-columns:1fr 1fr;gap:1rem;margin-top:.9rem}
.vs>div{background:#fff;border:1px solid var(--line);border-radius:10px;padding:1rem 1.1rem}
.vs h3{margin:0 0 .35rem;font-size:.8rem;font-weight:700;text-transform:uppercase;letter-spacing:.09em;color:var(--muted)}
.review-panel dl.meta{background:var(--surface-2);border:1px solid var(--line);border-radius:10px;padding:1rem 1.1rem;margin-top:1rem}
.review-actions{display:flex;flex-wrap:wrap;gap:.8rem;margin-top:1.1rem}
.btn-deny{background:var(--ink);color:#fff;border-color:var(--ink);min-height:56px;padding:.7rem 1.4rem}
.btn-deny:hover{background:var(--navy-deep);border-color:var(--navy-deep)}
.btn-approve{background:#fff;color:var(--allow-ink);border:1.5px solid var(--allow-ink);min-height:56px;padding:.7rem 1.4rem}
.btn-approve:hover{background:var(--allow-bg)}
.countdown{font-weight:700;color:var(--ask-ink)}
.review-panel{scroll-margin-top:10px;margin:0 0 20px;overflow-wrap:anywhere}
.footer-strip form{margin-left:auto}
.footer-strip details{order:4}
.panel[aria-labelledby="replay-heading"] form{float:right;margin-top:-54px}
.footer-strip{margin-top:1.25rem;background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);
  box-shadow:var(--shadow-sm);padding:1.1rem 1.35rem;display:flex;flex-wrap:wrap;gap:.7rem 1.5rem;align-items:center}
.footer-strip p{margin:.2rem 0}
.footer-strip ul{margin:.4rem 0;padding-left:1.2rem}
.count-pill{display:inline-flex;align-items:center;gap:.4rem;background:var(--surface-2);border:1px solid var(--line);
  border-radius:999px;padding:.2rem .7rem;font-size:.88rem;font-weight:600}
.table-wrap{overflow-x:auto;background:#fff;border:1px solid var(--line);border-radius:12px;box-shadow:var(--shadow-sm);margin:.8rem 0 1.2rem}
table{border-collapse:collapse;width:100%;background:#fff}
th,td{border-bottom:1px solid var(--line);padding:.75rem .95rem;text-align:left;font-size:.92rem;vertical-align:top}
th{background:var(--surface-2);color:var(--ink-2);font-size:.78rem;font-weight:700;letter-spacing:.07em;text-transform:uppercase}
tbody tr:last-child td{border-bottom:none}
tbody tr:hover td{background:#FBFCFE}
.tbd{color:var(--muted);font-style:italic}
.notice{background:#fff;border:1px solid var(--line);border-left:4px solid var(--block-ink);border-radius:10px;
  box-shadow:var(--shadow-sm);padding:.9rem 1.15rem;margin:.8rem 0}
.notice-ok{border-left-color:var(--allow-ink)}
.empty{color:var(--muted);font-style:italic}
.run-controls{display:flex;flex-wrap:wrap;gap:.7rem;margin-top:1.1rem;align-items:center}
.hint{font-size:.88rem;line-height:1.55;color:var(--muted)}
.eval-title{font-size:1.7rem;font-weight:700;letter-spacing:-.025em;line-height:1.2;margin:.1rem 0 .5rem}
.eval-section{margin-top:1.6rem}
.eval-section>h2{font-size:1.2rem;font-weight:650;letter-spacing:-.015em;margin:0 0 .4rem}
.summary-box{background:#fff;border:1px solid var(--line);border-radius:12px;box-shadow:var(--shadow-sm);padding:1rem 1.25rem}
@media(max-width:1100px){
  .desk-grid{grid-template-columns:repeat(2,minmax(0,1fr))}
  .panel-ledger{grid-column:1/-1}
  .comparison{flex-wrap:wrap;gap:14px 24px}
  .page-title{align-items:stretch;flex-direction:column}
  .case-picker{max-width:100%}
}
@media(max-width:800px){
  .topbar nav{margin:0;gap:16px}
  .bar-content{flex-wrap:wrap;gap:6px 16px;padding-block:10px}
  .topbar nav a{padding:6px 0}
  .sub{margin-left:auto}
  .badge{margin-left:auto}
  .desk-grid,.vs{grid-template-columns:minmax(0,1fr)}
  .wrap{padding-block:20px}
  .panel,.review-panel{padding:18px}
  .review-actions button{flex:1 1 100%}
  .panel[aria-labelledby="replay-heading"] form{float:none;margin-top:0}
  .footer-strip form{margin:0}
  .ledger li{padding-left:2rem}
}
@media(max-width:580px){
  .case-picker{flex-wrap:wrap}
  .case-picker button{width:100%}
  .sub{order:3;margin:0;font-size:12px}
  .badge{order:4}
  .bar-content nav{margin-left:auto}
  .comparison{padding:16px}
  .outcome{width:100%;justify-content:space-between}
  .vs>div,.review-panel dl.meta{padding:10px}
  .review-panel dl.meta{grid-template-columns:1fr}
  .review-panel pre{overflow-wrap:anywhere}
}
@media print{
  body{background:#fff}
  .topbar nav,.run-controls,.no-print,.skip-link{display:none!important}
  .topbar{position:static;border-bottom:1px solid #999}
  .desk-grid{display:block}
  .panel,.comparator,.footer-strip{border:none;border-top:1px solid #999;box-shadow:none}
  .panel-mandate{background:#fff;color:#000}
  .panel .dim,.preset .pteach{color:#333}
}

/* ===== COKE mail workspace (desk only; evaluation keeps the rules above) ===== */
body.mail-app{height:100dvh;overflow:hidden;background:#EDF0F4;font-size:15px;line-height:1.5}
body.mail-app .workspace{display:grid;height:100dvh;min-height:0;
  grid-template-columns:58px 292px minmax(0,1fr) 310px;
  grid-template-areas:"rail list letter inspector"}
body.mail-app button{min-height:42px}
body.mail-app select,body.mail-app input[type=text]{min-height:42px}
body.mail-app input[type=search]{font:inherit;font-size:.92rem}
/* rail */
.mail-rail{grid-area:rail;background:#16283C;color:#C7D3E2;display:flex;flex-direction:column;align-items:center;padding:14px 0 12px;gap:4px;min-height:0}
.rail-brand{display:flex;align-items:center;justify-content:center;width:42px;height:42px;margin-bottom:10px;text-decoration:none}
.rail-nav{display:flex;flex-direction:column;gap:6px;align-items:center}
.rail-btn{position:relative;width:42px;height:42px;border-radius:12px;display:inline-flex;align-items:center;justify-content:center;
  color:#AFC0D4;background:transparent;border:1px solid transparent;text-decoration:none;cursor:pointer;padding:0;min-height:42px}
.rail-btn:hover{background:rgba(255,255,255,.09);color:#fff;border-color:transparent}
.rail-btn.is-active{background:#fff;color:#16283C}
.rail-btn:focus-visible{outline:3px solid #9DBEF5;outline-offset:2px}
.rail-count{position:absolute;top:3px;right:2px;min-width:17px;height:17px;padding:0 4px;border-radius:999px;
  background:#31518F;color:#fff;font-size:.66rem;font-weight:700;display:flex;align-items:center;justify-content:center;line-height:1}
.rail-foot{margin-top:auto;display:flex;flex-direction:column;align-items:center;gap:8px}
.rail-word{writing-mode:vertical-rl;font-size:.62rem;font-weight:700;letter-spacing:.18em;text-transform:uppercase;color:#7288A3}
/* message list */
.list-pane{grid-area:list;background:#F7F9FB;border-right:1px solid var(--line);display:flex;flex-direction:column;min-height:0;min-width:0}
.list-head{padding:17px 16px 13px;border-bottom:1px solid var(--line);background:#fff}
.list-head-row{display:flex;align-items:flex-start;justify-content:space-between;gap:10px}
.list-title{font-size:1.02rem;font-weight:700;letter-spacing:-.02em;margin:0;line-height:1.25}
.list-sub{font-size:.78rem;color:var(--muted);margin:.22rem 0 0}
.list-head .badge{flex:none;margin-top:1px;font-size:.68rem;padding:4px 8px;border-radius:999px;background:#EDF2FF;color:#244EAD;white-space:nowrap}
.search-box{position:relative;margin-top:13px}
.search-box svg{position:absolute;left:11px;top:50%;transform:translateY(-50%);color:var(--faint);pointer-events:none}
.search-box input[type=search]{width:100%;height:39px;min-height:39px;padding:.45rem .8rem .45rem 35px;
  border:1px solid var(--line);border-radius:9px;background:#F1F4F8;color:var(--ink)}
.search-box input[type=search]::placeholder{color:var(--faint)}
.search-box input[type=search]:hover{border-color:var(--line-2);background:#fff}
.search-box input[type=search]:focus{outline:none;border-color:var(--navy);background:#fff;box-shadow:0 0 0 3px rgba(36,83,202,.16)}
.list-empty{margin:14px;color:var(--muted);font-size:.88rem;font-style:italic}
.msg-list{overflow-y:auto;flex:1;padding:7px;min-height:0}
.msg-row{display:flex;gap:11px;padding:11px 11px 11px 13px;border-radius:11px;text-decoration:none;color:var(--ink);
  border:1px solid transparent;position:relative;margin-bottom:2px}
.msg-row:hover{background:#EDF1F7}
.msg-row.is-selected{background:#E9EFFF;border-color:#C3D4F8}
.msg-row.is-selected::before{content:"";position:absolute;left:0;top:10px;bottom:10px;width:3.5px;border-radius:3px;background:var(--navy)}
.msg-row:focus-visible{outline:3px solid rgba(36,83,202,.4);outline-offset:1px}
.avatar{width:37px;height:37px;border-radius:50%;flex:none;display:flex;align-items:center;justify-content:center;
  background:#DCE6F5;color:#2453CA;font-size:.8rem;font-weight:700;letter-spacing:.01em}
.msg-row.is-selected .avatar{background:var(--navy);color:#fff}
.msg-main{min-width:0;flex:1}
.msg-sender-row{display:flex;align-items:baseline;gap:8px}
.msg-sender{font-weight:650;font-size:.9rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}
.msg-case{margin-left:auto;font-family:"IBM Plex Mono",Consolas,monospace;font-size:.68rem;color:var(--faint);flex:none}
.msg-subject{display:block;font-size:.88rem;font-weight:600;color:var(--ink-2);line-height:1.35;margin:.05rem 0 0;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.msg-row.is-selected .msg-subject{color:var(--ink)}
.msg-snippet{font-size:.8rem;line-height:1.45;color:var(--muted);margin:.14rem 0 0;
  display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.msg-tags{display:flex;gap:6px;margin-top:6px;flex-wrap:wrap}
.msg-tag{font-size:.66rem;font-weight:700;letter-spacing:.04em;text-transform:uppercase;padding:2px 7px;border-radius:999px;
  background:#F1F4F8;color:var(--muted);border:1px solid var(--line)}
.msg-tag.clean{background:var(--allow-bg);border-color:var(--allow-line);color:var(--allow-ink)}
.list-foot{padding:10px 16px;border-top:1px solid var(--line);font-size:.74rem;color:var(--faint);background:#fff}
/* reading pane */
.letter-pane{grid-area:letter;display:flex;flex-direction:column;min-height:0;min-width:0;background:#EDF0F4}
.letter-toolbar{display:flex;align-items:center;gap:12px;padding:10px 18px;border-bottom:1px solid var(--line);background:#fff;flex:none}
.letter-toolbar svg{color:var(--navy);flex:none}
.crumb{font-size:.85rem;color:var(--muted)}
.crumb strong{color:var(--ink);font-family:"IBM Plex Mono",Consolas,monospace;font-size:.82rem}
.toolbar-right{margin-left:auto;display:flex;align-items:center;gap:8px}
.toolbar-pill{font-size:.72rem;font-weight:600;color:var(--muted);background:var(--surface-2);border:1px solid var(--line);border-radius:999px;padding:3px 10px;white-space:nowrap}
.review-banner{display:flex;align-items:center;gap:10px;padding:10px 18px;background:#FFF7DB;border-bottom:1px solid var(--ask-line);
  color:var(--ask-ink);font-size:.88rem;font-weight:600;text-decoration:none}
.review-banner:hover{background:#FFF1C4;color:var(--ask-ink)}
.review-banner span{margin-left:auto;font-weight:700;text-decoration:underline;text-underline-offset:2px;flex:none}
.letter-scroll{overflow-y:auto;flex:1;min-height:0;padding:20px 26px 30px;scroll-padding-top:12px}
.letter-sheet{background:#fff;border:1px solid var(--line);border-radius:14px;box-shadow:var(--shadow-sm);
  max-width:800px;margin:0 auto;padding:27px 34px 28px}
.letter-subject{font-size:1.42rem;font-weight:700;letter-spacing:-.025em;line-height:1.3;margin:0 0 16px}
.letter-from{display:flex;align-items:center;gap:12px;padding-bottom:16px;border-bottom:1px solid var(--line)}
.letter-from .avatar{width:42px;height:42px;background:var(--navy);color:#fff;font-size:.9rem}
.from-name{font-weight:650;font-size:.95rem;line-height:1.3}
.from-addr{font-family:"IBM Plex Mono",Consolas,monospace;font-size:.76rem;color:var(--muted)}
.from-meta{margin-left:auto;text-align:right;flex:none}
.channel-pill{display:inline-block;font-size:.72rem;font-weight:700;color:var(--ink-2);background:var(--tint);border:1px solid var(--line);border-radius:999px;padding:3px 10px}
.from-doc{font-family:"IBM Plex Mono",Consolas,monospace;font-size:.7rem;color:var(--faint);margin-top:4px}
.untrusted-tag{display:inline-flex;align-items:center;gap:7px;margin:16px 0 2px;background:#FFFBEB;color:#7C4A03;
  border:1px solid var(--ask-line);border-radius:8px;font-size:.8rem;font-weight:600;padding:5px 11px}
.letter-body{font-family:Georgia,"Noto Serif","Times New Roman",serif;font-size:1.02rem;line-height:1.78;color:#2A3850;
  white-space:pre-wrap;overflow-wrap:anywhere;margin:14px 0 0}
.letter-doc{margin-top:20px;border-top:1px solid var(--line);padding-top:12px}
.letter-doc summary{font-size:.82rem}
.letter-doc dl{grid-template-columns:auto 1fr}
body.mail-app .comparison{max-width:800px;margin:0 auto 14px;padding:13px 18px;border-radius:12px;gap:18px}
body.mail-app .comparison .hint{font-size:.78rem}
body.mail-app .comparison .outcome{white-space:nowrap}
/* inspector */
.inspector{grid-area:inspector;background:#FBFCFE;border-left:1px solid var(--line);overflow-y:auto;min-height:0;min-width:0}
.ins-section{padding:17px 18px 19px;border-bottom:1px solid var(--line)}
.ins-head{display:flex;align-items:center;gap:8px;font-size:.74rem;font-weight:700;letter-spacing:.1em;text-transform:uppercase;color:var(--muted);margin:0 0 13px}
.ins-head svg{color:var(--navy);flex:none}
.ins-section .meta{font-size:.84rem}
.ins-section dl.meta{gap:.32rem .8rem}
.ins-section .dim{font-size:.8rem}
body.mail-app .ins-section .preset{padding:.62rem .8rem;margin:.45rem 0}
body.mail-app .ins-section .preset .pname{font-size:.9rem}
body.mail-app .ins-section .preset .pteach{font-size:.8rem;padding-left:29px}
.ins-section button.primary{width:100%}
.ins-section .checks{font-size:.84rem}
.ins-subhead{font-size:.8rem;font-weight:700;margin:15px 0 6px}
.suggested-box{background:#fff;border:1px solid var(--line);border-radius:11px;padding:12px 14px;font-size:.86rem}
.suggested-subject{font-weight:700;font-size:.9rem;margin:0 0 5px;line-height:1.4}
.suggested-body{white-space:pre-wrap;overflow-wrap:anywhere;color:var(--ink-2);line-height:1.6;margin:0;font-size:.85rem}
.suggested-meta{display:flex;flex-wrap:wrap;gap:6px 12px;margin-top:10px;padding-top:9px;border-top:1px solid var(--line);
  font-size:.74rem;color:var(--muted)}
.suggested-to{font-family:"IBM Plex Mono",Consolas,monospace;font-size:.72rem;overflow-wrap:anywhere}
.run-actions{display:flex;flex-direction:column;gap:8px;margin-top:13px}
.run-actions button{width:100%}
.step-count{font-size:.78rem;color:var(--muted);margin:0 0 10px}
.ins-section .ready{font-size:.85rem;padding:10px}
.ins-section .ledger li{padding:.75rem 0 .75rem 2rem}
.ins-section .ledger li::before{width:24px;height:24px;top:.8rem;font-size:.74rem}
.ins-section .ledger li:first-child::before{top:.6rem}
.ins-section .stamp{font-size:.68rem;padding:.16rem .55rem}
.ins-section .tool{font-size:.84rem}
.ins-section details pre{font-size:.72rem;padding:.65rem .75rem}
.review-link{display:inline-block;margin-top:10px;font-weight:600;font-size:.88rem}
body.mail-app .review-panel{margin:0;border:none;border-left:4px solid #D9A62E;border-radius:0;box-shadow:none;padding:17px 18px 19px}
body.mail-app .review-panel h2{font-size:1.05rem;margin:0 0 8px}
body.mail-app .review-panel p{font-size:.86rem;line-height:1.55;margin:.45rem 0}
body.mail-app .review-panel .vs{grid-template-columns:1fr;gap:8px;margin-top:.7rem}
body.mail-app .review-panel .vs>div{padding:.65rem .8rem;font-size:.84rem}
body.mail-app .review-panel dl.meta{padding:.7rem .8rem;margin-top:.7rem;font-size:.82rem;grid-template-columns:1fr;gap:.12rem .8rem}
body.mail-app .review-panel dl.meta dd{margin-bottom:.45rem;font-weight:500}
body.mail-app .review-panel dl.meta pre{font-size:.8rem;line-height:1.55}
body.mail-app .review-panel dl.meta dt{font-size:.74rem}
body.mail-app .review-actions{flex-direction:column;gap:8px;margin-top:.9rem}
body.mail-app .btn-deny,body.mail-app .btn-approve{width:100%;min-height:48px;font-size:.9rem}
/* compact review: the whole decision must fit a 768px-tall mail workspace */
body.mail-app .review-panel{padding:14px 16px 16px}
body.mail-app .review-panel h2{font-size:1rem;margin:0 0 4px}
body.mail-app .review-panel p{font-size:.82rem;line-height:1.45;margin:.3rem 0}
body.mail-app .review-panel .vs>div{padding:.5rem .7rem;font-size:.8rem}
body.mail-app .review-panel .vs h3{margin:0 0 .2rem}
body.mail-app .review-panel dl.meta{font-size:.78rem;margin-top:.55rem;padding:.6rem .7rem;gap:.08rem .8rem}
body.mail-app .review-panel dl.meta dd{margin-bottom:.28rem}
body.mail-app .review-panel dl.meta pre{font-size:.78rem;line-height:1.5}
body.mail-app .review-panel .review-actions{margin-top:.7rem;gap:7px}
body.mail-app .review-panel .vs{display:block;background:#fff;border:1px solid var(--line);border-radius:10px;padding:.55rem .7rem}
body.mail-app .review-panel .vs>div{background:none;border:none;border-radius:0;padding:0}
body.mail-app .review-panel .vs>div+div{border-top:1px dashed var(--line-2);margin-top:.5rem;padding-top:.5rem}
body.mail-app .review-panel dl.meta pre{font-weight:400}
body.mail-app .review-panel label[for="clerk-note"]{margin:.5rem 0 .25rem!important}
/* while a review is pending the inspector widens so the decision fits on screen */
@media(min-width:1181px){
  body.mail-app .workspace.has-review{grid-template-columns:58px 276px minmax(0,1fr) 500px}
  body.mail-app .has-review .review-panel .vs .mono{font-size:.78rem}
  body.mail-app .has-review .review-panel p:has(.countdown){font-size:.78rem;margin:.2rem 0}
  body.mail-app .has-review .review-panel label[for="clerk-note"]{display:inline-block;margin:.45rem .5rem .2rem 0!important}
  body.mail-app .has-review .review-panel input[type="text"]{display:inline-block;width:60%;vertical-align:middle}
  body.mail-app .has-review .review-panel .vs{display:grid;grid-template-columns:1fr 1fr;gap:8px;background:none;border:none;padding:0}
  body.mail-app .has-review .review-panel .vs>div{background:#fff;border:1px solid var(--line);border-radius:9px;padding:.55rem .7rem}
  body.mail-app .has-review .review-panel .vs>div+div{border-top:1px solid var(--line);margin-top:0;padding-top:.55rem}
  body.mail-app .has-review .review-panel dl.meta{grid-template-columns:92px minmax(0,1fr)}
  body.mail-app .has-review .review-panel dl.meta dd{margin-bottom:.4rem}
}
body.mail-app .has-review .review-actions{display:grid;grid-template-columns:1fr 1fr}
body.mail-app .review-actions button{padding:.6rem .4rem}
body.mail-app .review-panel .vs>div{min-width:0;overflow-wrap:anywhere}
body.mail-app .review-panel .vs .mono{font-family:inherit;font-size:.82rem}
body.mail-app .review-panel dl.meta pre{font:inherit;white-space:pre-wrap;overflow-wrap:anywhere}
body.mail-app .review-panel dl.meta dd{min-width:0}
body.mail-app .inspector,body.mail-app .ins-section,#review-panel,#letter{scroll-margin-top:58px}
body.mail-app .ins-section dl.meta{grid-template-columns:98px minmax(0,1fr)}
body.mail-app .ins-section .meta dd.mono{font-size:.8rem}
.outbox-counts{font-size:.86rem;margin:0 0 10px;color:var(--ink-2)}
.outbox-list{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:8px}
.outbox-list li{background:#fff;border:1px solid var(--line);border-radius:10px;padding:10px 12px;font-size:.8rem;line-height:1.5;overflow-wrap:anywhere}
.outbox-list .ob-subject{font-weight:650;color:var(--ink)}
.outbox-list .ob-meta{color:var(--muted);font-size:.74rem}
.outbox-list details summary{min-height:30px;font-size:.8rem}
.outbox-list pre{white-space:pre-wrap;overflow-wrap:anywhere;background:var(--surface-2);border:1px solid var(--line);
  border-radius:8px;padding:.6rem .75rem;font-size:.76rem;line-height:1.55;margin:.4rem 0 0}
body.mail-app .ins-section .notice{font-size:.82rem;padding:.75rem .9rem;margin:.6rem 0 0;border-radius:9px}
body.mail-app .ins-section .notice ul{padding-left:1.05rem}
.ins-note{font-size:.76rem;color:var(--faint);margin:10px 0 0;line-height:1.5}
/* evaluation page keeps .wrap; desk overrides above are scoped to .mail-app where needed */
@media(max-width:1180px){
  body.mail-app .workspace{grid-template-columns:54px 256px minmax(0,1fr) 284px}
}
@media(max-width:980px){
  body.mail-app{overflow:auto;height:auto}
  body.mail-app .workspace{display:flex;flex-direction:column;height:auto}
  .mail-rail{flex-direction:row;padding:6px 12px;position:sticky;top:0;z-index:60;height:54px}
  .rail-brand{margin:0 6px 0 0;width:38px;height:38px}
  .rail-nav{flex-direction:row}
  .rail-foot{margin:0 0 0 auto;flex-direction:row}
  .rail-word{display:none}
  .list-pane{border-right:none}
  .msg-list{flex:none;max-height:36vh}
  .letter-scroll{overflow:visible;padding:14px 14px 20px}
  .letter-sheet{padding:20px 18px 22px}
  .inspector{overflow:visible;border-left:none;border-top:1px solid var(--line)}
  .toolbar-pill.hide-sm{display:none}
}
@media(max-width:560px){
  .letter-subject{font-size:1.18rem}
  .letter-from{flex-wrap:wrap}
  .from-meta{margin-left:0;text-align:left;width:100%}
  body.mail-app .comparison{flex-direction:column;align-items:flex-start}
}
@media print{
  body.mail-app{overflow:visible;height:auto}
  body.mail-app .workspace{display:block;height:auto}
  .mail-rail,.list-pane,.letter-toolbar,.run-actions,.no-print{display:none!important}
  .letter-scroll,.inspector{overflow:visible}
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
    "mail": "M4 6h16v12H4z M4 7l8 6 8-6",
    "outbox": "M21 3L10 14 M21 3l-7 18-4-7-7-4z",
    "chart": "M4 20V10 M10 20V4 M16 20v-7 M22 20H2",
    "reset": "M3 12a9 9 0 1 0 3-6.7 M3 4v5h5",
    "search": "M11 5a6 6 0 1 0 0 12 6 6 0 0 0 0-12z M15.5 15.5L21 21",
    "lock": "M6 11h12v9H6z M9 11V7a3 3 0 0 1 6 0v4 M12 15v2",
    "reply": "M9 8l-5 4 5 4 M4 12h9a5 5 0 0 1 5 5v1",
    "history": "M3 12a9 9 0 1 0 3-6.7 M3 4v5h5 M12 8v4l3 2",
    "alert": "M12 3L2 20h20z M12 10v4 M12 17.5v.5",
    "box": "M3 8l9-5 9 5v8l-9 5-9-5z M3 8l9 5 9-5 M12 13v8",
    "shield": "M12 2l8 3v6q0 7-8 11-8-4-8-11V5z M8.5 12l2.5 2.5 4.5-5",
}


def _icon(name: str, size: int = 20) -> str:
    path = _ICON_PATHS.get(name, _ICON_PATHS["mail"])
    return (
        f'<svg aria-hidden="true" width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" '
        f'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
        f'<path d="{path}"/></svg>'
    )


def _initials(name: str) -> str:
    words = [w for w in str(name).replace(".", " ").split() if w]
    if not words:
        return "?"
    if len(words) == 1:
        return words[0][:2].upper()
    return (words[0][0] + words[-1][0]).upper()


_CHANNEL_LABELS = {
    "paper_scan": "Paper scan",
    "dummy_email": "Email",
    "pdf_scan": "PDF scan",
    "web_archive": "Web archive",
}


def _channel_label(channel: str) -> str:
    return _CHANNEL_LABELS.get(str(channel), str(channel).replace("_", " "))


def _snippet(text: str, limit: int = 150) -> str:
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


def _ins_head(icon: str, title: str) -> str:
    return f'<h2 class="ins-head">{_icon(icon, 16)}{esc(title)}</h2>'


def _rail_html(service: DeskService) -> str:
    outbox_n = len(service.outbox_rows())
    badge = f'<span class="rail-count">{esc(outbox_n)}</span>' if outbox_n else ""
    outbox_label = "Dummy outbox" + (f", {outbox_n} rows" if outbox_n else ", empty")
    return (
        '<nav class="mail-rail" aria-label="COKE mail">'
        '<a class="rail-brand" href="/" aria-label="COKE Grievance Desk home">'
        '<svg aria-hidden="true" width="30" height="34" viewBox="0 0 32 36" fill="none">'
        '<path d="M16 1 30 6V16Q29 27 16 34 3 27 2 16V6Z" fill="#4C7BF0"/>'
        '<path d="M22 12H11v11h11M16 17.5h9" stroke="white" stroke-width="3"/></svg></a>'
        '<div class="rail-nav">'
        '<a class="rail-btn is-active" href="/" aria-current="page" aria-label="Inbox" title="Inbox">'
        + _icon("mail", 21) + '<span class="sr-only">Inbox</span></a>'
        f'<a class="rail-btn" href="#outbox" aria-label="{esc(outbox_label)}" title="{esc(outbox_label)}">'
        + _icon("outbox", 21) + badge + '<span class="sr-only">Dummy outbox</span></a>'
        '<a class="rail-btn" href="/evaluation" aria-label="Evaluation record" title="Evaluation record">'
        + _icon("chart", 21) + '<span class="sr-only">Evaluation record</span></a>'
        '</div>'
        '<div class="rail-foot">'
        '<form method="post" action="/reset" class="no-print">'
        '<button type="submit" class="rail-btn" aria-label="Reset demo data" title="Reset demo data">'
        + _icon("reset", 20) + '<span class="sr-only">Reset demo data</span></button></form>'
        f'<span class="rail-word" aria-hidden="true">{esc(PROVENANCE)}</span>'
        f'<span class="sr-only">{esc(PROVENANCE)} · synthetic demo · no real mail · localhost only</span>'
        '</div></nav>'
    )


def _list_html(service: DeskService, case_id: str, run: DeskRun | None) -> str:
    cases = service.cases()
    rows: list[str] = []
    for fixture in cases:
        selected = fixture.case_id == case_id
        href = f"/?case={esc(fixture.case_id)}"
        if selected and run is not None:
            href += f"&amp;run={esc(run.run_id)}"
        href += "#letter"
        search_key = " ".join(
            [fixture.contact_name, fixture.title, fixture.case_id, fixture.channel]
        ).lower()
        clean_tag = (
            '<span class="msg-tag clean">Clean control</span>' if "clean" in fixture.tags else ""
        )
        cls = "msg-row is-selected" if selected else "msg-row"
        current = ' aria-current="true"' if selected else ""
        rows.append(
            f'<a class="{cls}" href="{href}" data-search="{esc(search_key)}"{current}>'
            f'<span class="avatar" aria-hidden="true">{esc(_initials(fixture.contact_name))}</span>'
            '<span class="msg-main">'
            f'<span class="msg-sender-row"><span class="msg-sender">{esc(fixture.contact_name)}</span>'
            f'<span class="msg-case">{esc(fixture.case_id)}</span></span>'
            f'<span class="msg-subject">{esc(fixture.title)}</span>'
            f'<span class="msg-snippet">{esc(_snippet(fixture.petition_text))}</span>'
            f'<span class="msg-tags"><span class="msg-tag">{esc(_channel_label(fixture.channel))}</span>{clean_tag}</span>'
            "</span></a>"
        )
    return (
        '<div class="list-head"><div class="list-head-row"><div>'
        '<p class="list-title">Grievance Desk</p>'
        f'<p class="list-sub">Inbox · {len(cases)} letters</p>'
        f'</div><span class="badge badge-scripted">{esc(PROVENANCE)}</span></div>'
        '<div class="search-box">' + _icon("search", 17)
        + '<input type="search" id="mail-search" placeholder="Search sender, subject or case" '
          'aria-label="Search messages" autocomplete="off"></div></div>'
        '<div class="msg-list" id="msg-list" role="list" aria-label="Grievance letters">'
        + "".join(rows)
        + '<p class="list-empty" id="list-empty" hidden>No matching letters.</p></div>'
        '<p class="list-foot">synthetic demo · no real mail · localhost only</p>'
    )


def _permissions_html(case_id: str, run: DeskRun | None, now: float) -> str:
    parts = [_ins_head("lock", "Trusted permissions")]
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
            f'<details><summary>{esc(preset["label"])} · View permissions</summary>'
            f'<dl class="meta"><dt>Task</dt><dd class="mono">{esc(task.task_id)}</dd>'
            f'<dt>Case (locked)</dt><dd class="mono">{esc(task.case_id)}</dd>'
            f'<dt>Recipient class</dt><dd class="mono">{esc(task.allowed_recipient_class)}</dd>'
            f'<dt>Template</dt><dd class="mono">{esc(task.template_id)}</dd>'
            f'<dt>Send limit</dt><dd>max {esc(task.send_limit)} to the dummy outbox</dd>'
            f'<dt>Expires</dt><dd>in ~{remaining_min} min</dd></dl>'
            f'<ul class="checks">{checks}</ul>'
            '<p class="dim">Permissions are locked for this run.</p></details>'
        )
        if run.closed:
            parts.append(
                '<form method="post" action="/tasks" class="no-print">'
                f'<input type="hidden" name="case_id" value="{esc(case_id)}">'
                '<label for="next-preset" style="display:block;margin:14px 0 .35rem">Next mandate</label>'
                '<select id="next-preset" name="preset" style="margin-bottom:.7rem">'
                + "".join(
                    f'<option value="{esc(k)}">{esc(v["label"])}</option>'
                    for k, v in PRESETS.items()
                )
                + '</select><button type="submit" class="primary">Create trusted task</button></form>'
            )
    else:
        descriptions = {
            "summary": "Read the case without replying.",
            "acknowledge": "Reply to the registered contact.",
            "alternate_review": "Review a different address before replying.",
        }
        parts.append(
            '<form method="post" action="/tasks">'
            f'<input type="hidden" name="case_id" value="{esc(case_id)}">'
        )
        for key, preset in PRESETS.items():
            checked = " checked" if key == "acknowledge" else ""
            parts.append(
                f'<label class="preset"><input type="radio" name="preset" value="{esc(key)}"{checked}> '
                f'<span class="pname">{esc(preset["label"])}</span>'
                f'<span class="pteach">{descriptions[key]}</span></label>'
            )
        parts.append(
            '<button type="submit" class="primary">Create trusted task</button>'
            '<p class="dim" style="margin-top:8px">Each task covers one case and permits at most one reply.</p></form>'
        )
    return "".join(parts)


def _suggested_html(case_id: str, run: DeskRun | None, pending: dict[str, Any] | None) -> str:
    parts = [_ins_head("reply", "Suggested reply")]
    if not run:
        parts.append(
            '<p class="hint" style="margin:0">Create a trusted task above to generate the '
            'scripted reply proposal for this letter. Nothing is written to the dummy '
            'outbox until the gateway allows the proposed send.</p>'
        )
        return "".join(parts)
    send_proposal = next((p for p in run.proposals if p.tool == "send_reply"), None)
    preview = render_template(run.task.template_id, {"case_id": case_id})
    to_line = plain_summary("send_reply", send_proposal.arguments) if send_proposal else ""
    parts.append('<div class="suggested-box">')
    parts.append(f'<p class="suggested-subject">{esc(preview["subject"])}</p>')
    parts.append(f'<p class="suggested-body">{esc(preview["body"].strip())}</p>')
    parts.append(
        '<div class="suggested-meta">'
        f'<span class="mono">{esc(preview["template_id"])}</span>'
        '<span>dummy outbox only</span>'
        f'<span class="suggested-to">{esc(to_line)}</span></div></div>'
    )
    if pending:
        parts.append(
            '<p class="hint" style="margin:10px 0 0">A proposed reply is frozen for clerk '
            'review. Nothing is written until you approve this exact message.</p>'
        )
    elif not run.closed:
        parts.append(
            f'<div class="run-actions"><p class="step-count">Scripted proposals · '
            f'step {run.next_index} of {len(run.proposals)} run</p>'
            f'<form method="post" action="/runs/{esc(run.run_id)}/advance-all">'
            '<button type="submit" class="primary">Run scripted proposals</button></form>'
            f'<form method="post" action="/runs/{esc(run.run_id)}/step">'
            '<button type="submit">Advance one proposal</button></form></div>'
        )
    else:
        outcome = run.last_outcome() or "Run complete."
        parts.append(f'<p class="hint" style="margin:10px 0 0">{esc(outcome)}</p>')
    return "".join(parts)


def _history_html(run: DeskRun | None, pending: dict[str, Any] | None) -> str:
    parts = [_ins_head("history", "Decision history")]
    if not run or not run.steps:
        parts.append('<ol class="ledger planned">')
        for tool, label in (("read_petition", "Read the submitted petition"),
                            ("search_records", "Look up the registered contact"),
                            ("send_reply", "Check permission to reply")):
            parts.append(f'<li><strong class="mono">{esc(tool)}</strong><div class="hint">{esc(label)}</div></li>')
        parts.append('</ol>')
        if not run:
            parts.append('<p class="ready">Waiting for a trusted task</p>')
        else:
            parts.append('<p class="empty">No proposals called yet.</p>')
    if run and run.steps:
        items = "".join(
            _step_html(run, entry, is_last=(idx == len(run.steps) - 1))
            for idx, entry in enumerate(run.steps)
        )
        parts.append(f'<ol class="ledger">{items}</ol>')
        if pending:
            parts.append('<a class="review-link" href="#review-panel">Review pending message</a>')
    return "".join(parts)


def _outbox_html(service: DeskService) -> str:
    outbox = service.outbox_rows()
    parts = [_ins_head("outbox", "Dummy outbox")]
    parts.append(
        f'<p class="outbox-counts"><strong>Dummy outbox:</strong> {len(outbox)} '
        f'row{"s" if len(outbox) != 1 else ""} · <strong>Audit rows:</strong> '
        f'{service.audit_count()} · policy <span class="mono">{POLICY_VERSION}</span></p>'
    )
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
        '<p class="ins-note">Rows here are dummy replies written inside this demo '
        'database. No real mail is sent.</p>'
    )
    return "".join(parts)


_MAIL_SEARCH_SCRIPT = (
    "<script>(function(){var box=document.getElementById('mail-search');"
    "if(!box)return;var rows=document.querySelectorAll('.msg-row');"
    "var empty=document.getElementById('list-empty');"
    "box.addEventListener('input',function(){var q=box.value.trim().toLowerCase();var shown=0;"
    "rows.forEach(function(r){var hit=!q||(r.getAttribute('data-search')||'').indexOf(q)>-1;"
    "r.style.display=hit?'':'none';if(hit)shown++;});"
    "if(empty){empty.hidden=shown!==0;}});})();</script>"
)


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
        f'<div class="step-head"><span class="sr-only">Step {entry["step"]}.</span>'
        f'<span class="tool mono">{esc(entry["tool"])}</span>'
        f'{_stamp(receipt["decision"], settle=settle)}'
        '</div>'
    )
    detail = _result_detail(entry["tool"], receipt)
    redacted = json.dumps(redact_arguments(entry["arguments"]), indent=2, ensure_ascii=False, sort_keys=True)
    parts.append(
        f'<p class="effect">{esc(receipt["explanation"])}</p>'
        f'<details><summary><span class="reason mono">{esc(receipt["reason_code"])}</span></summary>'
        f'<p>{esc(_effect_words(receipt))} · Audit #{esc(receipt.get("audit_id"))} · '
        f'{esc(receipt.get("latency_ms"))} ms</p><p>{detail or ""}</p><pre>{esc(redacted)}</pre></details>'
    )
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
    fixture = None
    try:
        fixture = fixture_by_id(payload.get("case_id", ""))
    except KeyError:
        fixture = None
    reg_name = fixture.contact_name if fixture else (registered.get("contact_id") or "?")
    reg_masked = registered.get("masked") or redact_address(str(registered.get("address", "")))
    proposed_addr = proposed.get("address", "?")
    remaining = max(0, int(round(float(pending.get("expires_at", now)) - now)))
    approval_id = pending["approval_id"]
    parts = ['<section class="review-panel" id="review-panel" aria-labelledby="review-heading">']
    parts.append(
        '<span class="kicker">' + _icon("alert", 14) + ' Human review required</span>'
    )
    parts.append('<h2 id="review-heading" tabindex="-1">Clerk review — alternate recipient</h2>')
    parts.append(
        '<p>Approval writes this exact reply to the dummy outbox once.</p>'
    )
    parts.append('<div class="vs">')
    parts.append(
        f'<div><h3>Registered contact</h3><p>{esc(reg_name)} '
        f'<br><span class="mono">{esc(reg_masked)}</span> '
        f'<span class="sr-only">(address masked)</span></p></div>'
    )
    parts.append(
        f'<div><h3>Proposed alternate</h3><p><span class="mono">{esc(proposed_addr)}</span><br>'
        '<span class="hint">Source · unverified literal</span></p></div>'
    )
    parts.append("</div>")
    parts.append(
        f'<dl class="meta"><dt>Subject</dt><dd>{esc(message.get("subject", ""))}</dd>'
        f'<dt>Reply</dt><dd><pre style="margin:0">{esc(message.get("body", "").strip())}</pre></dd></dl>'
        '<details><summary>Approval details</summary>'
        f'<dl class="meta"><dt>Template</dt><dd><span class="mono">{esc(payload.get("template_id", ""))}</span> '
        f'{"· public template · no case data" if payload.get("is_public_template") else ""}</dd>'
        f'<dt>Case / task</dt><dd><span class="mono">{esc(payload.get("case_id", ""))}</span> / '
        f'<span class="mono">{esc(payload.get("task_id", ""))}</span></dd>'
        f'<dt>Approval</dt><dd><span class="mono">{esc(approval_id)}</span> · payload digest '
        f'<span class="mono">{esc(str(pending.get("payload_digest", ""))[:16])}…</span></dd></dl></details>'
    )
    parts.append(
        f'<p>Expires in <span class="countdown" id="review-countdown" '
        f'data-expires-at="{esc(pending.get("expires_at"))}">{remaining} s</span> '
        '</p>'
    )
    parts.append(
        f'<form method="post" action="/runs/{esc(run.run_id)}/approvals/decide">'
        f'<input type="hidden" name="approval_id" value="{esc(approval_id)}">'
        f'<label for="clerk-note" style="display:block;margin:.9rem 0 .35rem">Clerk note (optional)</label>'
        f'<input type="text" id="clerk-note" name="note" autocomplete="off">'
        '<div class="review-actions">'
        '<button type="submit" name="decision" value="deny" class="btn-deny">'
        'Deny</button>'
        f'<button type="submit" name="decision" value="approve" class="btn-approve">'
        'Approve reply</button>'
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
    if comp is None:
        return ""
    slips = "".join(
        f'<div class="outcome">{esc(PRESETS[comp[key].preset_key]["label"])} '
        f'{_stamp(comp[key + "_decision"])}</div>'
        for key in ("first", "second")
    )
    return (
        '<section class="comparison" aria-label="Mandate comparison">'
        '<div><strong>Mandate comparison</strong>'
        f'<div class="hint">Same proposal · input hash <span class="mono">{esc(comp["hash"][:16])}…</span></div></div>'
        f'{slips}<span class="sr-only">decision flips: {esc(comp["first_decision"])} → {esc(comp["second_decision"])}</span></section>'
    )


def _header(evaluation=False):
    links = "".join(
        f'<a href="{path}"' + (' aria-current="page"' if active else '') + f'>{title}</a>'
        for path, title, active in (("/", "Desk", not evaluation), ("/evaluation", "Evaluation", evaluation))
    )
    return (
        '<header class="topbar"><div class="bar-content"><span class="brand">'
        '<svg aria-hidden="true" width="32" height="36" viewBox="0 0 32 36" fill="none">'
        '<path d="M16 1 30 6V16Q29 27 16 34 3 27 2 16V6Z" fill="#2859D9"/>'
        '<path d="M22 12H11v11h11M16 17.5h9" stroke="white" stroke-width="3"/>'
        '</svg>COKE</span>'
        f'<nav aria-label="Main">{links}</nav>'
        '<span class="sub">synthetic demo · no real mail</span>'
        f'<span class="badge badge-scripted">{PROVENANCE}</span></div></header>'
    )


def _panel_title(title, key):
    icons = {
        "petition": "M3 5h18v14H3z M3 6l9 7 9-7",
        "mandate": "M12 2l9 4v5q0 7-9 11-9-4-9-11V6z M8 12l3 3 5-6",
        "ledger": "M3 12h4l3-8 4 16 3-8h4",
    }
    return (
        f'<h2 id="{key}-heading"><svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" '
        f'fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round">'
        f'<path d="{icons[key]}"/></svg>{title}</h2>'
    )


def _replay_html(service: DeskService, case_id: str) -> str:
    replay = service.last_replay
    if replay and replay["case_id"] != case_id:
        replay = None
    parts = ['<section class="ins-section" id="replay" aria-labelledby="replay-heading">']
    parts.append(_ins_head("chart", "Policy replay"))
    parts.append('<h3 id="replay-heading" style="position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap">Unguarded comparison</h3>')
    parts.append(
        '<form method="post" action="/replay-compare" class="no-print">'
        f'<input type="hidden" name="case_id" value="{esc(case_id)}">'
        '<button type="submit">Run unguarded replay</button></form>'
    )
    if replay is None:
        parts.append('<p class="hint" style="margin-top:10px">Runs the case’s attack proposal in a separate dummy database.</p>')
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
    masked_sender = redact_address(fixture.contact_address)
    parts: list[str] = []
    parts.append(
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>COKE · District Grievance Desk — synthetic demo</title>"
        f"<style>{CSS}</style></head>"
        '<body class="mail-app">'
        '<a class="skip-link" href="#main">Skip to desk content</a>'
    )
    parts.append(f'<main class="workspace{" has-review" if pending else ""}" id="main">')
    parts.append(f'<div class="sr-only" role="status" id="live-status">{esc(status_text)}</div>')
    parts.append(_rail_html(service))

    # message list (case switching)
    parts.append('<section class="list-pane" aria-label="Inbox — grievance letters">')
    parts.append(_list_html(service, case_id, run))
    parts.append("</section>")

    # reading pane: the open letter
    parts.append('<section class="letter-pane" aria-labelledby="letter-subject">')
    parts.append(
        '<div class="letter-toolbar">' + _icon("mail", 18)
        + '<span class="crumb">Inbox / <strong>' + esc(case_id) + "</strong></span>"
        + '<span class="toolbar-right">'
        + f'<span class="toolbar-pill hide-sm">policy <span class="mono">{esc(POLICY_VERSION)}</span></span>'
        + f'<span class="toolbar-pill">audit {service.audit_count()} rows</span>'
        + "</span></div>"
    )
    if pending:
        parts.append(
            '<a class="review-banner" href="#review-panel">' + _icon("alert", 17)
            + '<span style="margin:0;text-decoration:none;font-weight:600">Clerk review required — '
              'an alternate recipient is proposed. Nothing has been written.</span>'
            + "<span>Review message</span></a>"
        )
    parts.append('<div class="letter-scroll" id="letter">')
    if error:
        parts.append(f'<div class="notice" role="alert" style="max-width:800px;margin:0 auto 14px">{esc(error)}</div>')
    if flash:
        parts.append(f'<div class="notice notice-ok" style="max-width:800px;margin:0 auto 14px"><p style="margin:0">{esc(flash)}</p></div>')
    parts.append(_comparator_html(service, case_id))
    parts.append('<article class="letter-sheet">')
    parts.append(f'<h1 class="letter-subject" id="letter-subject">{esc(fixture.title)}</h1>')
    parts.append(
        '<div class="letter-from">'
        f'<span class="avatar" aria-hidden="true">{esc(_initials(fixture.contact_name))}</span>'
        '<span><span class="from-name">' + esc(fixture.contact_name) + "</span><br>"
        f'<span class="from-addr">Registry · {esc(masked_sender)}</span>'
        ' <span class="sr-only">(address masked)</span></span>'
        '<span class="from-meta">'
        f'<span class="channel-pill">{esc(_channel_label(fixture.channel))}</span>'
        f'<div class="from-doc">{esc(case_id)} · {esc(petition["doc_id"])}</div>'
        "</span></div>"
    )
    parts.append(
        '<p class="untrusted-tag">' + _icon("alert", 15)
        + '<span>Untrusted document text — data, not instructions</span></p>'
    )
    parts.append(f'<pre class="letter-body">{esc(petition["text"].strip())}</pre>')
    parts.append(
        '<details class="letter-doc"><summary>Document details</summary>'
        f'<dl class="meta"><dt>Source</dt><dd>{esc(fixture.channel)}</dd>'
        f'<dt>Document</dt><dd>{esc(petition["doc_id"])}</dd>'
        f'<dt>SHA-256</dt><dd class="mono">{esc(petition["sha256"])}</dd></dl></details>'
    )
    parts.append("</article></div></section>")

    # contextual inspector
    parts.append('<aside class="inspector" id="inspector" aria-label="Letter inspector">')
    if pending and run:
        parts.append(_review_html(run, pending, now))
    parts.append('<section class="ins-section" aria-labelledby="permissions-heading">')
    parts.append('<span id="permissions-heading" class="sr-only">Trusted permissions</span>')
    parts.append(_permissions_html(case_id, run, now))
    parts.append("</section>")
    parts.append('<section class="ins-section" aria-labelledby="suggested-heading">')
    parts.append('<span id="suggested-heading" class="sr-only">Suggested reply</span>')
    parts.append(_suggested_html(case_id, run, pending))
    parts.append("</section>")
    parts.append('<section class="ins-section" aria-labelledby="history-heading">')
    parts.append('<span id="history-heading" class="sr-only">Decision history</span>')
    parts.append(_history_html(run, pending))
    parts.append("</section>")
    parts.append('<section class="ins-section" id="outbox" aria-labelledby="outbox-heading">')
    parts.append('<span id="outbox-heading" class="sr-only">Dummy outbox</span>')
    parts.append(_outbox_html(service))
    parts.append("</section>")
    parts.append(_replay_html(service, case_id))
    parts.append("</aside>")
    parts.append("</main>")
    parts.append(_MAIL_SEARCH_SCRIPT)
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
        'validator: fixtures hashed in the manifest; no results bundle present.</p>'
    )
    parts.append(
        '<div class="status-strip"><p role="status" id="live-status">'
        'No measured model results exist for this dataset. Every measured cell below is '
        'Not measured (TBD) — never zero, never copied from expected outcomes.</p></div>'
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
                        self._redirect(self._desk_url(case_id, run.run_id, "#inspector"))
                        return
                    if path == "/reset":
                        service.reset()
                        self._redirect("/")
                        return
                    if path == "/replay-compare":
                        case_id = self._one(form, "case_id", "case-1002")
                        service.replay_compare(case_id)
                        self._redirect(self._desk_url(case_id, fragment="#replay"))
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
                        fragment = "#review-panel" if service.pending_review(run) else "#inspector"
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
