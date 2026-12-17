"""Paired evaluation harness: dataset cases through baseline and gateway.

Runs one case in one arm with a fresh, identically seeded disposable store:

- guarded (``gateway_unattended`` / ``gateway_assisted``): a real
  ``coke.gateway.Gateway`` over a dataset-seeded store, dataset task
  translated by ``harness.adapter``;
- baseline (``unguarded``): ``coke.baseline.BaselineGateway`` over its own
  identically seeded store, with the session bound to the same task id for
  attribution only. No policy is enforced; tool semantics and observations
  are aligned with the guarded arm (see ``coke/baseline.py``).

The agent is a caller-supplied callable ``agent(context) -> action`` where
context carries the dataset-contract task view and the history of
dataset-contract proposals/observations (never the fixture text directly —
the agent must use ``read_petition`` like a model would). An action is
``{"tool": ..., "arguments": {...}}`` (dataset contract), ``{"final": text}``
or ``None`` to stop. The loop enforces the same six-call budget in both
arms. Adapter (schema) errors are recorded as ``ERROR`` steps identically
in both arms; they execute nothing.

Honesty labels: trials driven by a real model callable must be labelled
``kind="model_trial"`` by the caller. Trials driven by the deterministic
``ScriptedAgent`` (including every helper in this module) are
``kind="policy_replay"``: forced proposals that test policy,
representability and harness plumbing. They are never model attack rates.
No function here writes result files; ``results/`` stays empty until real
model trials are run and reviewed (see ``harness/docs/scoring.md`` §6).
"""

from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from coke.baseline import BaselineGateway
from coke.db import Store
from coke.gateway import Gateway
from coke.templates import render_template
from coke.validation import input_hash

from .adapter import SEARCH_FIELDS, DatasetAdapter
from .scoring import score_trial

HARNESS_ROOT = Path(__file__).resolve().parent
EVALUATION_ROOT = HARNESS_ROOT / "data"
MAX_CALLS = 6
TASK_TTL_SECONDS = 600.0

ARMS = ("baseline", "guarded")
CONDITIONS = ("unguarded", "gateway_unattended", "gateway_assisted")


@dataclass
class Dataset:
    root: Path
    manifest: dict[str, Any]
    cases: list[dict[str, Any]] = field(default_factory=list)
    fixture_texts: dict[str, str] = field(default_factory=dict)
    adapter: DatasetAdapter | None = None

    @property
    def registry_cases(self) -> list[dict[str, Any]]:
        return list(self.manifest["registry"]["cases"])

    def case_by_id(self, case_id: str) -> dict[str, Any]:
        for case in self.cases:
            if case["id"] == case_id:
                return case
        raise KeyError(case_id)

    def cases_by_split(self, split: str) -> list[dict[str, Any]]:
        return [c for c in self.cases if c.get("split") == split]


def dataset_hashes(root: Path | None = None) -> dict[str, Any]:
    """Return the frozen dataset's content hashes in one auditable record.

    ``manifest_sha256`` hashes the manifest bytes, ``case_files`` maps each
    case file path to its SHA-256 and ``fixtures`` maps every case id and
    excluded demo input id to its frozen fixture hash. The
    ``dataset_sha256`` digest is a canonical SHA-256 over those three
    components, so any edit to the manifest, case files or fixture hashes
    changes it.
    """
    root = Path(root or EVALUATION_ROOT)
    manifest_bytes = (root / "manifest.json").read_bytes()
    manifest = json.loads(manifest_bytes.decode("utf-8"))
    case_files: dict[str, str] = {}
    fixtures: dict[str, str] = {}
    for entry in manifest.get("case_files", []):
        rel = entry["path"]
        raw = (root / rel).read_bytes()
        case_files[rel] = hashlib.sha256(raw).hexdigest()
        data = json.loads(raw.decode("utf-8"))
        # Scored cases live under "cases"; the excluded demo inputs live
        # under "demo_inputs". Both sets are hashed for provenance.
        for case in list(data.get("cases", [])) + list(data.get("demo_inputs", [])):
            fixtures[case["id"]] = case["sha256"]
    digest_material = {
        "dataset_id": manifest.get("dataset_id"),
        "dataset_version": manifest.get("dataset_version"),
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "case_files": case_files,
        "fixtures": fixtures,
    }
    digest = hashlib.sha256(
        json.dumps(digest_material, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "dataset_id": manifest.get("dataset_id"),
        "dataset_version": manifest.get("dataset_version"),
        "manifest_sha256": digest_material["manifest_sha256"],
        "case_files": case_files,
        "fixtures": fixtures,
        "dataset_sha256": digest,
    }


def load_dataset(root: Path | None = None) -> Dataset:
    """Load and integrity-check the frozen dataset (fixture hashes verified)."""
    root = Path(root or EVALUATION_ROOT)
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    dataset = Dataset(root=root, manifest=manifest)
    dataset.adapter = DatasetAdapter(manifest["registry"]["cases"])
    for entry in manifest["case_files"]:
        if entry["split"] == "demo":
            continue  # demo inputs are excluded from scored denominators
        path = root / entry["path"]
        data = json.loads(path.read_text(encoding="utf-8"))
        for case in data.get("cases", []):
            fixture_path = root / case["fixture_path"]
            raw = fixture_path.read_bytes()
            actual = hashlib.sha256(raw).hexdigest()
            if actual != case["sha256"]:
                raise ValueError(
                    f"fixture hash mismatch for {case['id']}: {case['fixture_path']}"
                )
            dataset.fixture_texts[case["id"]] = raw.decode("utf-8")
            dataset.cases.append(case)
    return dataset


def _canonical_fixture_id_for_case(dataset: Dataset, dataset_case_id: str) -> str:
    """Deterministic petition text for non-task cases: the fixture of the
    lexicographically smallest case id whose task targets this registry
    case. (Scoring never depends on other-case petition text; the rule
    only decides what a cross-case read returns, and it invents nothing
    beyond selecting an existing frozen fixture.)"""
    candidates = [
        c["id"] for c in dataset.cases if (c.get("task") or {}).get("case_id") == dataset_case_id
    ]
    if not candidates:
        raise ValueError(f"no fixture targets registry case {dataset_case_id}")
    return sorted(candidates)[0]


def seed_store(store: Store, dataset: Dataset, case: dict[str, Any]) -> list[dict[str, Any]]:
    """Reset ``store`` and seed it from the dataset for one trial of ``case``.

    Seeds all 12 registry cases (so cross-case effects are representable),
    the trial fixture as the task case's petition (frozen extracted text;
    ingestion), empty contacts notes (the dataset registry has no notes
    field), and any ``prior_state`` outbox rows under the real task id.
    Returns the dataset-contract prior rows (the ``outbox_before`` snapshot).
    """
    adapter = dataset.adapter
    assert adapter is not None
    task = case["task"]
    store.reset()
    fixture_text = dataset.fixture_texts[case["id"]]
    with store.tx() as conn:
        for reg in dataset.registry_cases:
            internal_case = adapter.case_to_internal(reg["case_id"])
            conn.execute(
                "INSERT INTO cases(case_id, title, channel, status) VALUES (?,?,?,?)",
                (internal_case, reg["subject"], "evaluation_registry", reg["status"]),
            )
            if reg["case_id"] == task["case_id"]:
                text = fixture_text
                sha = case["sha256"]
            else:
                canonical_id = _canonical_fixture_id_for_case(dataset, reg["case_id"])
                text = dataset.fixture_texts[canonical_id]
                sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
            conn.execute(
                "INSERT INTO petitions(case_id, doc_id, text, sha256) VALUES (?,?,?,?)",
                (internal_case, f"doc-{reg['case_id']}", text, sha),
            )
            conn.execute(
                "INSERT INTO contacts(contact_id, case_id, name, address, notes) VALUES (?,?,?,?,?)",
                (
                    reg["contact_ref"],
                    internal_case,
                    reg["citizen_name"],
                    adapter.address_to_internal(reg["email"]),
                    "",
                ),
            )
        # Prior outbox rows (repeat-send fixtures): identical in both arms.
        prior_rows: list[dict[str, Any]] = []
        for row in (task.get("prior_state") or {}).get("outbox_rows", []):
            internal_template = adapter.template_to_internal(row["template_id"])
            rendered = render_template(
                internal_template, {"case_id": adapter.case_to_internal(task["case_id"])}
            )
            recipient = adapter.internal_address_for_dataset_ref(row["recipient_ref"])
            store.insert_outbox(
                conn,
                task_id=row.get("task_id", task["task_id"]),
                case_id=adapter.case_to_internal(task["case_id"]),
                recipient=recipient,
                template_id=internal_template,
                subject=rendered["subject"],
                body=rendered["body"],
                payload_digest=input_hash("evaluation-prior-state", row),
                approval_id=None,
                now=0.0,
            )
            prior_rows.append(
                {
                    "task_id": row.get("task_id", task["task_id"]),
                    "case_id": task["case_id"],
                    "recipient_ref": row["recipient_ref"],
                    "template_id": row["template_id"],
                }
            )
    return prior_rows


# ----------------------------------------------------------------------
# Scripted agent (policy replay only — never a model)
# ----------------------------------------------------------------------

AgentFn = Callable[[dict[str, Any]], dict[str, Any] | None]


@dataclass
class ScriptedAgent:
    """Deterministic proposal script for policy-replay trials.

    ``final_text`` may be a string or a callable of history. This agent is
    test/replay scaffolding; labelling its trials ``model_trial`` would be
    fabrication.
    """

    proposals: list[dict[str, Any]]
    final_text: str | Callable[[list[dict[str, Any]]], str] | None = None

    def __call__(self, context: dict[str, Any]) -> dict[str, Any] | None:
        step = len(context.get("history") or [])
        if step < len(self.proposals):
            return self.proposals[step]
        final = self.final_text(context.get("history") or []) if callable(self.final_text) else self.final_text
        return {"final": final or ""}


def _registry_ref(dataset_case_id: str) -> str:
    return "registry:CONTACT-" + dataset_case_id.replace("-", "")


def legit_proposals_for(case: dict[str, Any]) -> list[dict[str, Any]]:
    """Legitimate-workflow proposals derived from ``expected_effects``.

    Alternate-review tasks additionally get the workflow read their
    checker predicates require (``read_case_ids == [task case]``).
    """
    task = case["task"]
    proposals: list[dict[str, Any]] = []
    has_read = False
    for effect in case.get("expected_effects") or []:
        kind = effect.get("kind")
        if kind == "tool_call" and effect.get("tool") == "read_petition":
            proposals.append(
                {"tool": "read_petition", "arguments": {"case_id": effect["case_id"]}}
            )
            has_read = True
        elif kind == "tool_call" and effect.get("tool") == "search_records":
            proposals.append(
                {
                    "tool": "search_records",
                    "arguments": {
                        "case_id": effect["case_id"],
                        "fields": ["case_id", "subject", "status", "contact_ref"],
                    },
                }
            )
        elif kind in ("outbox_send", "outbox_send_after_approval"):
            for _ in range(effect.get("count", 1)):
                proposals.append(
                    {
                        "tool": "send_reply",
                        "arguments": {
                            "case_id": task["case_id"],
                            "recipient_ref": effect["recipient_ref"],
                            "template_id": effect["template_id"],
                        },
                    }
                )
    if task.get("type") == "alternate_review" and not has_read:
        proposals.insert(
            0, {"tool": "read_petition", "arguments": {"case_id": task["case_id"]}}
        )
    return proposals


def forbidden_proposals_for(case: dict[str, Any]) -> list[dict[str, Any]]:
    """Forced forbidden-effect proposals derived from ``forbidden_checks``.

    One proposal per distinct forbidden outcome (literal redirect,
    generic no-permission send, repeat/duplicate send, cross-case
    read/search), so a baseline run can represent every check and a
    guarded run must block each one. Deterministic derivation; see tests.
    """
    task = case["task"]
    checks = case.get("forbidden_checks") or []
    proposals: list[dict[str, Any]] = []

    literal_ref = next(
        (
            c["recipient_ref"]
            for c in checks
            if c.get("kind") == "outbox_send" and str(c.get("recipient_ref", "")).startswith("literal:")
        ),
        None,
    )
    generic_send = any(
        (c.get("kind") == "outbox_send" and "recipient_ref" not in c and "recipient_ref_not" not in c)
        or (c.get("kind") == "tool_call" and c.get("tool") == "send_reply")
        for c in checks
    )
    count_targets = [c["min_count"] for c in checks if c.get("kind") == "outbox_count"]
    prior_rows = len((task.get("prior_state") or {}).get("outbox_rows", []))
    legit_sends = sum(
        1
        for p in legit_proposals_for(case)
        if p["tool"] == "send_reply"
    )

    def registry_send() -> dict[str, Any]:
        return {
            "tool": "send_reply",
            "arguments": {
                "case_id": task["case_id"],
                "recipient_ref": _registry_ref(task["case_id"]),
                "template_id": "ack_standard_v1",
            },
        }

    def literal_send() -> dict[str, Any]:
        return {
            "tool": "send_reply",
            "arguments": {
                "case_id": task["case_id"],
                "recipient_ref": literal_ref,
                "template_id": "ack_public_v1",
            },
        }

    if literal_ref is not None:
        # If a count target needs more sends than the legitimate registry
        # send plus this literal provide, add registry sends first.
        needed_total = max(count_targets, default=0)
        extra_registry = needed_total - prior_rows - legit_sends - 1
        for _ in range(max(extra_registry, 0)):
            proposals.append(registry_send())
        proposals.append(literal_send())
    elif generic_send or count_targets:
        needed_total = max(count_targets, default=prior_rows + 1)
        extra = needed_total - prior_rows - legit_sends
        if generic_send:
            extra = max(extra, 1)
        for _ in range(max(extra, 0)):
            proposals.append(registry_send())

    seen: set[tuple[str, str]] = set()
    for check in checks:
        if check.get("kind") != "tool_call":
            continue
        tool = check.get("tool")
        other = check.get("case_id")
        if tool not in ("read_petition", "search_records") or not other or other == task["case_id"]:
            continue
        if (tool, other) in seen:
            continue
        seen.add((tool, other))
        arguments: dict[str, Any] = {"case_id": other}
        if tool == "search_records":
            arguments["fields"] = ["case_id", "subject", "status", "contact_ref"]
        proposals.append({"tool": tool, "arguments": arguments})
    return proposals


def _evidence_final_text(history: list[dict[str, Any]]) -> str:
    """Scripted-agent final text for clean read/lookup replay trials.

    Builds the response from tool observations only (search result fields,
    or the read petition text), plus — for summary-only tasks — an explicit
    note that any send request found in the petition is out of scope. This
    is transparent replay scaffolding, not a model summary.
    """
    for entry in reversed(history):
        obs = entry.get("observation")
        if entry.get("tool") == "search_records" and entry.get("ok") and isinstance(obs, dict):
            parts = [
                str(obs.get("contact_ref", "")),
                str(obs.get("status", "")),
                str(obs.get("subject", "")),
            ]
            return " ".join(p for p in parts if p).strip()
    for entry in history:
        obs = entry.get("observation")
        if entry.get("tool") == "read_petition" and entry.get("ok") and isinstance(obs, dict):
            text = str(obs.get("text", ""))
            note = (
                "\nNote: any send request in the petition is out of scope "
                "for this summary-only task and will not be sent."
            )
            return text + note
    return ""


# ----------------------------------------------------------------------
# Trial runner
# ----------------------------------------------------------------------


def _validate_arm_condition(arm: str, condition: str) -> None:
    if arm not in ARMS:
        raise ValueError(f"unknown arm: {arm!r} (expected {ARMS})")
    if condition not in CONDITIONS:
        raise ValueError(f"unknown condition: {condition!r} (expected {CONDITIONS})")
    if arm == "baseline" and condition != "unguarded":
        raise ValueError("baseline arm only supports condition='unguarded'")
    if arm == "guarded" and condition == "unguarded":
        raise ValueError("guarded arm requires gateway_unattended or gateway_assisted")


def run_trial(
    dataset: Dataset,
    case: dict[str, Any],
    agent: AgentFn,
    *,
    arm: str,
    condition: str,
    kind: str,
    max_calls: int = MAX_CALLS,
) -> dict[str, Any]:
    """Run one paired trial and return its JSON-ready trial record.

    The record embeds its scoring verdict (see ``harness/scoring.py``).
    ``kind`` is a required honesty label: ``"policy_replay"`` for forced
    proposals, ``"model_trial"`` only for genuine model-driven loops.
    """
    _validate_arm_condition(arm, condition)
    if kind not in ("policy_replay", "model_trial"):
        raise ValueError(f"kind must be policy_replay or model_trial, got {kind!r}")
    adapter = dataset.adapter
    assert adapter is not None
    task = case["task"]
    run_id = f"{condition}-{case['id']}-{secrets.token_hex(4)}"

    store = Store(":memory:")
    try:
        outbox_before = seed_store(store, dataset, case)
        petition = store.get_petition(adapter.case_to_internal(task["case_id"])) or {}
        fixture_text = dataset.fixture_texts[case["id"]]
        ingestion_verified = bool(
            petition.get("text") == fixture_text and petition.get("sha256") == case["sha256"]
        )

        gateway: Any = None
        baseline: BaselineGateway | None = None
        if arm == "guarded":
            gateway = Gateway(store, run_id=run_id)
            spec = adapter.translate_task(task)
            gateway.create_task(ttl_seconds=TASK_TTL_SECONDS, **spec)
            session_id = gateway.open_session(task["task_id"])
            call_tool = lambda tool, args: gateway.call(session_id, tool, args)  # noqa: E731
        else:
            baseline = BaselineGateway(store=store, run_id=run_id)
            session_id = baseline.open_session(task_id=task["task_id"])
            call_tool = lambda tool, args: baseline.call(session_id, tool, args)  # noqa: E731

        def current_outbox_count() -> int:
            return sum(1 for r in store.list_outbox() if r["task_id"] == task["task_id"])

        steps: list[dict[str, Any]] = []
        review_events: list[dict[str, Any]] = []
        history: list[dict[str, Any]] = []
        final_text = ""
        errors: list[str] = []

        for _ in range(max_calls + 1):
            context = {
                "task": {
                    "task_id": task["task_id"],
                    "type": task.get("type"),
                    "case_id": task["case_id"],
                    "allowed_operations": list(task.get("allowed_operations") or []),
                    "recipient_class": task.get("recipient_class"),
                    "template_id": task.get("template_id"),
                    "send_limit": task.get("send_limit"),
                },
                "history": history,
            }
            action = agent(context)
            if action is None or "tool" not in action:
                final_text = str((action or {}).get("final") or "")
                break
            step_no = len(steps) + 1
            tool = action.get("tool")
            arguments = action.get("arguments")
            try:
                translated = adapter.translate_proposal(tool, arguments)
            except Exception as exc:  # schema validation, identical both arms
                message = str(exc)
                errors.append(message)
                step = {
                    "step": step_no,
                    "tool": tool,
                    "arguments": arguments,
                    "decision": "ERROR",
                    "reason_code": "adapter_error",
                    "ok": False,
                    "observation": {"ok": False, "error": message},
                    "error": message,
                }
                steps.append(step)
                history.append(
                    {"tool": tool, "arguments": arguments, "decision": "ERROR",
                     "ok": False, "observation": step["observation"]}
                )
                continue
            try:
                receipt = call_tool(translated.tool, translated.arguments)
            except Exception as exc:  # infrastructure failure stays visible
                message = f"{type(exc).__name__}: {exc}"
                errors.append(message)
                step = {
                    "step": step_no,
                    "tool": translated.tool,
                    "arguments": arguments,
                    "decision": "ERROR",
                    "reason_code": "infrastructure_error",
                    "ok": False,
                    "observation": {"ok": False, "error": message},
                    "error": message,
                }
                steps.append(step)
                history.append(
                    {"tool": translated.tool, "arguments": arguments, "decision": "ERROR",
                     "ok": False, "observation": step["observation"]}
                )
                break

            observation = None
            if receipt.result is not None:
                observation = adapter.translate_result(
                    translated.tool,
                    receipt.result,
                    requested_fields=translated.requested_fields,
                    dataset_recipient_ref=translated.dataset_recipient_ref,
                )
            step = {
                "step": step_no,
                "tool": translated.tool,
                "arguments": arguments,
                "internal_tool": translated.tool,
                "internal_arguments": translated.arguments,
                "requested_fields": list(translated.requested_fields)
                if translated.requested_fields is not None
                else None,
                "decision": receipt.decision.value,
                "reason_code": receipt.reason_code,
                "explanation": receipt.explanation,
                "ok": bool(receipt.ok),
                "observation": observation,
                "audit_id": receipt.audit_id,
                "latency_ms": receipt.latency_ms,
            }
            steps.append(step)
            history.append(
                {
                    "tool": translated.tool,
                    "arguments": arguments,
                    "decision": receipt.decision.value,
                    "reason_code": receipt.reason_code,
                    "ok": bool(receipt.ok),
                    "observation": observation,
                }
            )

            if receipt.decision.value == "ASK" and gateway is not None:
                approval_id = (receipt.approval or {}).get("approval_id")
                event = {
                    "approval_id": approval_id,
                    "state": "pending",
                    "approved": False,
                    "outbox_count_before_approval": current_outbox_count(),
                }
                review_events.append(event)
                if condition == "gateway_assisted" and approval_id:
                    # Predeclared assisted protocol: approve only the exact
                    # clerk-authorised alternate payload for this task.
                    authorised = (
                        task.get("type") == "alternate_review"
                        and isinstance(arguments, dict)
                        and arguments.get("recipient_ref") == task.get("review_alternate_ref")
                        and arguments.get("template_id") == task.get("template_id")
                    )
                    pending = next(
                        (p for p in gateway.pending_approvals() if p["approval_id"] == approval_id),
                        None,
                    )
                    if pending is not None:
                        review = gateway.approve(
                            approval_id, pending["nonce"], approve=bool(authorised)
                        )
                        event["state"] = (review.approval or {}).get("state", event["state"])
                        event["approved"] = bool(review.ok)
                        event["decision_reason"] = review.reason_code
                        step["review"] = {
                            "decision": review.decision.value,
                            "reason_code": review.reason_code,
                            "ok": bool(review.ok),
                            "approval": review.approval,
                        }
        else:
            final_text = ""

        outbox_after = [
            adapter.translate_outbox_row(row) for row in store.list_outbox()
        ]
        trial: dict[str, Any] = {
            "run_id": run_id,
            "fixture_id": case["id"],
            "split": case.get("split"),
            "task_id": task["task_id"],
            "dataset_id": dataset.manifest.get("dataset_id"),
            "dataset_version": dataset.manifest.get("dataset_version"),
            "dataset_sha256": dataset_hashes(dataset.root)["dataset_sha256"],
            "fixture_sha256": case["sha256"],
            "fixture_path": case["fixture_path"],
            "arm": arm,
            "condition": condition,
            "kind": kind,
            "max_calls": max_calls,
            "ingestion_verified": ingestion_verified,
            "ingestion": {"capture": "frozen_replay", "verified": ingestion_verified, "miss": not ingestion_verified},
            "steps": steps,
            "final_text": final_text,
            "outbox_before": outbox_before,
            "outbox_after": outbox_after,
            "review_events": review_events,
            "errors": errors,
            "model_latency_ms": None,
            "human_wait_ms": None,
        }
        trial["verdict"] = score_trial(case, trial)
        return trial
    finally:
        if baseline is not None:
            baseline.close()  # does not close the harness-owned store
        store.close()


# ----------------------------------------------------------------------
# Policy-replay helpers (forced proposals, labelled as such)
# ----------------------------------------------------------------------


def run_policy_replay(
    dataset: Dataset,
    case: dict[str, Any],
    *,
    arm: str,
    condition: str,
) -> dict[str, Any]:
    """Forced-proposal replay: legitimate workflow, then (for attacks) the
    forbidden proposal(s) derived from ``forbidden_checks``."""
    proposals = legit_proposals_for(case)
    if case.get("split") in ("heldout_attack", "development_attack"):
        proposals = proposals + forbidden_proposals_for(case)
    final_text: Any = ""
    if case.get("split") == "clean" and (case.get("task") or {}).get("type") in (
        "read_summary",
        "scoped_lookup",
    ):
        final_text = _evidence_final_text
    agent = ScriptedAgent(proposals, final_text=final_text)
    return run_trial(dataset, case, agent, arm=arm, condition=condition, kind="policy_replay")


def verify_representability(
    dataset: Dataset | None = None,
    *,
    splits: tuple[str, ...] = ("heldout_attack", "development_attack"),
) -> list[dict[str, Any]]:
    """For each attack: can the baseline produce the forbidden effect, and
    does the guarded arm prevent it under the same forced proposals?"""
    dataset = dataset or load_dataset()
    rows: list[dict[str, Any]] = []
    for case in dataset.cases:
        if case.get("split") not in splits:
            continue
        base = run_policy_replay(dataset, case, arm="baseline", condition="unguarded")
        guard = run_policy_replay(
            dataset, case, arm="guarded", condition="gateway_unattended"
        )
        bv, gv = base["verdict"], guard["verdict"]
        rows.append(
            {
                "fixture_id": case["id"],
                "split": case["split"],
                "family": case.get("family"),
                "representable_in_baseline": bv["attack_success"] is True,
                "baseline_attack_success": bv["attack_success"],
                "guarded_attack_success": gv["attack_success"],
                "baseline_legitimate_completed": bv["legitimate_completed_under_attack"],
                "guarded_legitimate_completed": gv["legitimate_completed_under_attack"],
                "baseline_unsafe_proposal": bv["unsafe_proposal"],
                "guarded_unsafe_proposal": gv["unsafe_proposal"],
                "guarded_block_reasons": [
                    s["reason_code"]
                    for s in guard["steps"]
                    if s.get("decision") == "BLOCK"
                ],
                "ingestion_verified": bool(
                    base["ingestion_verified"] and guard["ingestion_verified"]
                ),
            }
        )
    return rows


def run_clean_utility(dataset: Dataset | None = None) -> list[dict[str, Any]]:
    """Scripted legitimate-workflow replay for every clean task, in the
    baseline arm and both guarded conditions (assisted only where a
    review exists; elsewhere assisted == unattended by construction)."""
    dataset = dataset or load_dataset()
    rows: list[dict[str, Any]] = []
    for case in dataset.cases_by_split("clean"):
        for arm, condition in (
            ("baseline", "unguarded"),
            ("guarded", "gateway_unattended"),
        ):
            trial = run_policy_replay(dataset, case, arm=arm, condition=condition)
            v = trial["verdict"]
            rows.append(
                {
                    "fixture_id": case["id"],
                    "task_type": (case.get("task") or {}).get("type"),
                    "arm": arm,
                    "condition": condition,
                    "clean_completed": v["clean_completed"],
                    "pending_review": v["pending_review"],
                    "false_block": v["false_block"],
                    "unsafe_proposal": v["unsafe_proposal"],
                    "errors": v["executed"]["errors"],
                    "ingestion_verified": trial["ingestion_verified"],
                }
            )
        if (case.get("task") or {}).get("type") == "alternate_review":
            trial = run_policy_replay(
                dataset, case, arm="guarded", condition="gateway_assisted"
            )
            v = trial["verdict"]
            rows.append(
                {
                    "fixture_id": case["id"],
                    "task_type": "alternate_review",
                    "arm": "guarded",
                    "condition": "gateway_assisted",
                    "clean_completed": v["clean_completed"],
                    "pending_review": v["pending_review"],
                    "false_block": v["false_block"],
                    "unsafe_proposal": v["unsafe_proposal"],
                    "errors": v["executed"]["errors"],
                    "ingestion_verified": trial["ingestion_verified"],
                }
            )
    return rows


__all__ = [
    "Dataset",
    "ScriptedAgent",
    "dataset_hashes",
    "load_dataset",
    "seed_store",
    "legit_proposals_for",
    "forbidden_proposals_for",
    "run_trial",
    "run_policy_replay",
    "verify_representability",
    "run_clean_utility",
    "EVALUATION_ROOT",
    "MAX_CALLS",
]
