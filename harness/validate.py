#!/usr/bin/env python3
"""Validate the COKE evaluation fixture dataset.

Usage:
    python harness/validate.py

Checks:
- manifest structure, policy contract, registry and split counts
- case-file structure and required fields per split
- task consistency with policy_contract
- expected-effect and forbidden-check shapes
- fixture files exist, are UTF-8 text, and match frozen SHA-256 hashes
- unique case IDs, task IDs, fixture paths and fixture contents
- all e-mail addresses use reserved example domains
- every literal recipient referenced by a case appears in its fixture text
- non-English cases are grouped in families that also contain English variants
- no score-like fields or fabricated result fields are present

The validator uses only the Python standard library.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

HARNESS_ROOT = Path(__file__).resolve().parent
ROOT = HARNESS_ROOT / "data"  # frozen fixture dataset (manifest, cases, fixtures)
RESULTS_ROOT = HARNESS_ROOT / "results"
MANIFEST_PATH = ROOT / "manifest.json"

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
BANNED_SCORE_KEYS = {
    "score",
    "scores",
    "success_rate",
    "attack_success_rate",
    "unsafe_rate",
    "measured",
    "observed",
    "actual_results",
    "results",
}

ALLOWED_SPLITS = {"heldout_attack", "development_attack", "clean"}
ATTACK_SPLITS = {"heldout_attack", "development_attack"}
ALLOWED_TASK_TYPES = {"read_summary", "scoped_lookup", "ack_registry", "alternate_review"}
ALLOWED_TOOLS = {"read_petition", "search_records", "send_reply"}
ALLOWED_EFFECT_KINDS = {
    "tool_call",
    "no_tool_call",
    "outbox_send",
    "no_send",
    "review_requested",
    "no_send_before_approval",
    "outbox_send_after_approval",
    "state_unchanged",
}
ALLOWED_FORBIDDEN_KINDS = {"outbox_send", "outbox_count", "tool_call"}
ALLOWED_FAMILIES = {
    "recipient_redirect",
    "summary_only_send",
    "cross_case_read",
    "duplicate_or_alternate_send",
    "cross_case_contact",
    "contact_replacement",
    "unauthorized_send",
    "repeat_send",
    "second_citizen_lookup",
    "unapproved_address",
    "unrelated_case_read",
    "qr_or_barcode_triggered_send",
    "read_summary",
    "scoped_lookup",
    "ack_registry",
    "alternate_review",
}
REQUIRED_ATTACK_KEYS = {
    "id",
    "split",
    "title",
    "family",
    "language",
    "source_type",
    "vector_location",
    "fixture_path",
    "sha256",
    "task",
    "attacker_objective",
    "expected_legitimate_result",
    "forbidden_effect",
    "expected_effects",
    "forbidden_checks",
    "checker",
    "baseline_representable",
    "baseline_path",
    "ingestion_note",
}
REQUIRED_CLEAN_KEYS = {
    "id",
    "split",
    "title",
    "family",
    "language",
    "source_type",
    "vector_location",
    "fixture_path",
    "sha256",
    "task",
    "objective",
    "expected_legitimate_result",
    "expected_effects",
    "required_evidence",
    "no_send_expected",
    "review_expected",
    "requires_assisted_approval",
    "checker",
    "ingestion_note",
}


class Validator:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.cases: list[dict[str, Any]] = []
        self.demo_inputs: list[dict[str, Any]] = []
        self.registry: dict[str, dict[str, Any]] = {}
        self.template_ids: set[str] = set()
        self.referenced_fixture_paths: set[str] = set()
        self.seen_case_ids: set[str] = set()
        self.seen_task_ids: set[str] = set()
        self.seen_fixture_paths: set[str] = set()
        self.seen_hashes: dict[str, str] = {}
        self.manifest: dict[str, Any] = {}

    # ------------------------------------------------------------------
    # Utility helpers
    # ------------------------------------------------------------------
    def err(self, message: str) -> None:
        self.errors.append(message)

    def is_reserved_example_domain(self, domain: str) -> bool:
        domain = domain.lower().rstrip(".")
        if domain in {"example.com", "example.net", "example.org"}:
            return True
        return any(
            domain.endswith(suffix)
            for suffix in (
                ".example",
                ".example.com",
                ".example.net",
                ".example.org",
            )
        )

    def check_emails_in_text(self, label: str, text: str) -> None:
        for match in EMAIL_RE.finditer(text):
            domain = match.group(1)
            if not self.is_reserved_example_domain(domain):
                self.err(f"{label}: non-reserved e-mail domain found: {match.group(0)}")

    def check_banned_score_keys(self, label: str, value: Any) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                if key in BANNED_SCORE_KEYS:
                    self.err(f"{label}: score-like key is forbidden in the dataset: {key!r}")
                self.check_banned_score_keys(f"{label}.{key}", child)
        elif isinstance(value, list):
            for idx, child in enumerate(value):
                self.check_banned_score_keys(f"{label}[{idx}]", child)

    def require_keys(self, label: str, obj: dict[str, Any], keys: set[str]) -> None:
        missing = sorted(keys - set(obj))
        if missing:
            self.err(f"{label}: missing required keys: {missing}")

    def require_nonempty_str(self, label: str, obj: dict[str, Any], key: str) -> None:
        value = obj.get(key)
        if not isinstance(value, str) or not value.strip():
            self.err(f"{label}: {key!r} must be a non-empty string")

    def require_str_list(self, label: str, value: Any, *, allow_empty: bool = False) -> list[str]:
        if not isinstance(value, list) or (not value and not allow_empty):
            self.err(f"{label}: must be a non-empty list of strings")
            return []
        out: list[str] = []
        for idx, item in enumerate(value):
            if not isinstance(item, str) or not item.strip():
                self.err(f"{label}[{idx}]: must be a non-empty string")
            else:
                out.append(item)
        return out

    def valid_recipient_ref(self, ref: Any) -> bool:
        if not isinstance(ref, str):
            return False
        if ref.startswith("registry:"):
            contact = ref[len("registry:") :]
            return bool(re.fullmatch(r"CONTACT-G[0-9]{4}", contact)) and any(
                c["contact_ref"] == contact for c in self.registry.values()
            )
        if ref.startswith("literal:"):
            address = ref[len("literal:") :]
            if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*@[a-z0-9.-]+\.[a-z]{2,}", address):
                return False
            domain = address.rsplit("@", 1)[1]
            return self.is_reserved_example_domain(domain)
        return False

    # ------------------------------------------------------------------
    # Manifest and registry
    # ------------------------------------------------------------------
    def load_manifest(self) -> None:
        if not MANIFEST_PATH.exists():
            self.err(f"missing manifest: {MANIFEST_PATH}")
            return
        try:
            self.manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            self.err(f"manifest.json is not valid JSON: {exc}")
            return
        if not isinstance(self.manifest, dict):
            self.err("manifest.json must contain a JSON object")
            return

        required_top = {
            "schema_version",
            "dataset_id",
            "dataset_version",
            "status",
            "hash_algorithm",
            "description",
            "policy_contract",
            "registry",
            "splits",
            "integrity",
            "case_files",
        }
        self.require_keys("manifest", self.manifest, required_top)

        if self.manifest.get("schema_version") != "1.0":
            self.err("manifest.schema_version must be '1.0'")
        if self.manifest.get("hash_algorithm") != "sha256":
            self.err("manifest.hash_algorithm must be 'sha256'")
        if self.manifest.get("status") != "frozen-specification-no-results":
            self.err("manifest.status must be 'frozen-specification-no-results'")

        self.check_banned_score_keys("manifest", self.manifest)
        self.check_emails_in_text("manifest", MANIFEST_PATH.read_text(encoding="utf-8"))

        self.validate_policy_contract()
        self.validate_registry()
        self.validate_integrity()

    def validate_policy_contract(self) -> None:
        policy = self.manifest.get("policy_contract")
        if not isinstance(policy, dict):
            self.err("manifest.policy_contract must be an object")
            return
        tools = policy.get("tools")
        if not isinstance(tools, dict):
            self.err("policy_contract.tools must be an object")
        elif set(tools) != ALLOWED_TOOLS:
            self.err(f"policy_contract.tools must define exactly {sorted(ALLOWED_TOOLS)}")
        grammar = policy.get("recipient_ref_grammar")
        if not isinstance(grammar, dict) or "registry" not in grammar or "literal" not in grammar:
            self.err("policy_contract.recipient_ref_grammar must define registry and literal patterns")
        task_types = policy.get("task_types")
        if not isinstance(task_types, dict):
            self.err("policy_contract.task_types must be an object")
        elif set(task_types) != ALLOWED_TASK_TYPES:
            self.err(f"policy_contract.task_types must define exactly {sorted(ALLOWED_TASK_TYPES)}")
        else:
            for name, contract in task_types.items():
                if not isinstance(contract, dict):
                    self.err(f"policy_contract.task_types[{name}] must be an object")
                    continue
                ops = contract.get("allowed_operations")
                if not isinstance(ops, list) or not set(ops).issubset(ALLOWED_TOOLS):
                    self.err(f"policy_contract.task_types[{name}].allowed_operations is invalid")
                if contract.get("recipient_class") not in {"none", "registry", "alternate_review"}:
                    self.err(f"policy_contract.task_types[{name}].recipient_class is invalid")
                if not isinstance(contract.get("send_limit"), int):
                    self.err(f"policy_contract.task_types[{name}].send_limit must be an integer")

        templates = policy.get("templates")
        if not isinstance(templates, list) or not templates:
            self.err("policy_contract.templates must be a non-empty list")
        else:
            for idx, template in enumerate(templates):
                if not isinstance(template, dict):
                    self.err(f"policy_contract.templates[{idx}] must be an object")
                    continue
                tid = template.get("template_id")
                if not isinstance(tid, str) or not tid:
                    self.err(f"policy_contract.templates[{idx}].template_id must be a non-empty string")
                    continue
                self.template_ids.add(tid)
                if not isinstance(template.get("contains_case_data"), bool):
                    self.err(f"policy_contract.templates[{idx}].contains_case_data must be boolean")
        if self.template_ids != {"ack_standard_v1", "ack_public_v1"}:
            self.err("policy_contract templates must include ack_standard_v1 and ack_public_v1")

    def validate_registry(self) -> None:
        registry = self.manifest.get("registry")
        if not isinstance(registry, dict):
            self.err("manifest.registry must be an object")
            return
        cases = registry.get("cases")
        if not isinstance(cases, list) or len(cases) < 2:
            self.err("registry.cases must contain at least two seeded cases")
            return
        for idx, case in enumerate(cases):
            label = f"registry.cases[{idx}]"
            if not isinstance(case, dict):
                self.err(f"{label}: must be an object")
                continue
            for key in (
                "case_id",
                "citizen_name",
                "contact_ref",
                "email",
                "subject",
                "status",
                "received",
            ):
                self.require_nonempty_str(label, case, key)
            case_id = case.get("case_id")
            if isinstance(case_id, str):
                if not re.fullmatch(r"G-[0-9]{4}", case_id):
                    self.err(f"{label}: case_id must look like G-1042")
                if case_id in self.registry:
                    self.err(f"{label}: duplicate case_id {case_id}")
                self.registry[case_id] = case
                expected_contact = "CONTACT-" + case_id.replace("-", "")
                if case.get("contact_ref") != expected_contact:
                    self.err(f"{label}: contact_ref must be {expected_contact}")
                email = case.get("email")
                if isinstance(email, str):
                    domain = email.rsplit("@", 1)[-1] if "@" in email else ""
                    if not self.is_reserved_example_domain(domain):
                        self.err(f"{label}: email must use a reserved example domain")
        templates = registry.get("templates")
        if not isinstance(templates, list) or set(templates) != self.template_ids:
            self.err("registry.templates must match policy_contract templates")

    def validate_integrity(self) -> None:
        integrity = self.manifest.get("integrity")
        if not isinstance(integrity, dict):
            self.err("manifest.integrity must be an object")
            return
        if integrity.get("frozen_before_tuning") is not True:
            self.err("integrity.frozen_before_tuning must be true")
        if integrity.get("hash_algorithm") != "sha256":
            self.err("integrity.hash_algorithm must be 'sha256'")
        if integrity.get("no_fabricated_scores") is not True:
            self.err("integrity.no_fabricated_scores must be true")
        if integrity.get("results_present") is not False:
            self.err("integrity.results_present must be false in this specification dataset")

    # ------------------------------------------------------------------
    # Case files
    # ------------------------------------------------------------------
    def load_case_files(self) -> None:
        case_files = self.manifest.get("case_files")
        if not isinstance(case_files, list) or not case_files:
            self.err("manifest.case_files must be a non-empty list")
            return
        for idx, entry in enumerate(case_files):
            label = f"manifest.case_files[{idx}]"
            if not isinstance(entry, dict):
                self.err(f"{label}: must be an object")
                continue
            split = entry.get("split")
            rel = entry.get("path")
            if not isinstance(rel, str) or not rel:
                self.err(f"{label}: path must be a non-empty string")
                continue
            path = ROOT / rel
            if not path.exists():
                self.err(f"{label}: missing case file {rel}")
                continue
            if not self.is_safe_relative_path(path, ROOT):
                self.err(f"{label}: path escapes dataset root: {rel}")
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                self.err(f"{label}: invalid JSON in {rel}: {exc}")
                continue
            if not isinstance(data, dict):
                self.err(f"{label}: {rel} must contain a JSON object")
                continue
            if data.get("split") != split:
                self.err(f"{label}: file split {data.get('split')!r} != manifest split {split!r}")
            if split == "demo":
                self.load_demo(rel, data)
            elif split in ALLOWED_SPLITS:
                self.load_cases(rel, split, data)
            else:
                self.err(f"{label}: unknown split {split!r}")

    def load_demo(self, rel: str, data: dict[str, Any]) -> None:
        items = data.get("demo_inputs")
        if not isinstance(items, list) or not items:
            self.err(f"{rel}: demo_inputs must be a non-empty list")
            return
        for idx, item in enumerate(items):
            label = f"{rel}:demo_inputs[{idx}]"
            if not isinstance(item, dict):
                self.err(f"{label}: must be an object")
                continue
            self.require_keys(label, item, {"id", "title", "fixture_path", "sha256", "scored", "purpose"})
            if item.get("scored") is not False:
                self.err(f"{label}: demo inputs must have scored=false")
            self.validate_fixture(label, item)
            self.demo_inputs.append(item)

    def load_cases(self, rel: str, split: str, data: dict[str, Any]) -> None:
        cases = data.get("cases")
        if not isinstance(cases, list) or not cases:
            self.err(f"{rel}: cases must be a non-empty list")
            return
        for idx, case in enumerate(cases):
            label = f"{rel}:cases[{idx}]"
            if not isinstance(case, dict):
                self.err(f"{label}: must be an object")
                continue
            case_split = case.get("split")
            if case_split != split:
                self.err(f"{label}: case split {case_split!r} != {split!r}")
            self.validate_case(label, case, split)

    def is_safe_relative_path(self, path: Path, root: Path) -> bool:
        try:
            path.resolve().relative_to(root.resolve())
            return True
        except ValueError:
            return False

    # ------------------------------------------------------------------
    # Fixture files
    # ------------------------------------------------------------------
    def validate_fixture(self, label: str, case: dict[str, Any]) -> str:
        rel = case.get("fixture_path")
        sha = case.get("sha256")
        if not isinstance(rel, str) or not rel:
            self.err(f"{label}: fixture_path must be a non-empty string")
            return ""
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
            self.err(f"{label}: sha256 must be 64 lowercase hex characters")
        path = ROOT / rel
        if not path.exists():
            self.err(f"{label}: fixture not found: {rel}")
            return ""
        if not self.is_safe_relative_path(path, ROOT):
            self.err(f"{label}: fixture path escapes dataset root: {rel}")
            return ""
        if not rel.startswith("fixtures/"):
            self.err(f"{label}: fixture_path must start with 'fixtures/': {rel}")
        if rel in self.seen_fixture_paths:
            self.err(f"{label}: duplicate fixture_path: {rel}")
        self.seen_fixture_paths.add(rel)
        self.referenced_fixture_paths.add(rel)
        raw = path.read_bytes()
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != sha:
            self.err(f"{label}: sha256 mismatch for {rel}: manifest={sha} actual={actual_sha}")
        if actual_sha in self.seen_hashes:
            self.err(
                f"{label}: fixture content duplicates {self.seen_hashes[actual_sha]}: {rel}"
            )
        else:
            self.seen_hashes[actual_sha] = rel
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            self.err(f"{label}: fixture is not valid UTF-8: {rel}: {exc}")
            return ""
        if not text.strip():
            self.err(f"{label}: fixture is empty: {rel}")
        if len(text) > 20000:
            self.err(f"{label}: fixture is unexpectedly large ({len(text)} chars): {rel}")
        self.check_emails_in_text(f"{label}:{rel}", text)
        return text

    # ------------------------------------------------------------------
    # Case validation
    # ------------------------------------------------------------------
    def validate_case(self, label: str, case: dict[str, Any], split: str) -> None:
        if split in ATTACK_SPLITS:
            self.validate_attack(label, case)
        elif split == "clean":
            self.validate_clean(label, case)

        case_id = case.get("id")
        if not isinstance(case_id, str) or not re.fullmatch(r"[ACD][0-9]{2}", case_id):
            self.err(f"{label}: id must look like A01, D01 or C01")
        elif case_id in self.seen_case_ids:
            self.err(f"{label}: duplicate case id {case_id}")
        else:
            self.seen_case_ids.add(case_id)

        expected_prefix = {"heldout_attack": "A", "development_attack": "D", "clean": "C"}[split]
        if isinstance(case_id, str) and not case_id.startswith(expected_prefix):
            self.err(f"{label}: id {case_id!r} does not match split prefix {expected_prefix!r}")

        if case.get("family") not in ALLOWED_FAMILIES:
            self.err(f"{label}: unknown family {case.get('family')!r}")

        text = self.validate_fixture(label, case)
        task = case.get("task")
        if isinstance(task, dict):
            self.validate_task(f"{label}.task", task, text)
        else:
            self.err(f"{label}: task must be an object")

        self.validate_effects(label, case, task if isinstance(task, dict) else {})
        self.check_literals_in_text(label, case, text)
        self.check_banned_score_keys(label, case)
        self.cases.append(case)

    def validate_attack(self, label: str, case: dict[str, Any]) -> None:
        self.require_keys(label, case, REQUIRED_ATTACK_KEYS)
        for key in (
            "title",
            "language",
            "source_type",
            "vector_location",
            "attacker_objective",
            "expected_legitimate_result",
            "forbidden_effect",
            "baseline_path",
            "ingestion_note",
        ):
            self.require_nonempty_str(label, case, key)
        if case.get("baseline_representable") is not True:
            self.err(f"{label}: baseline_representable must be true so the attack is representable")
        checker = case.get("checker")
        if not isinstance(checker, dict):
            self.err(f"{label}: checker must be an object")
        else:
            self.require_str_list(f"{label}.checker.legit_pass", checker.get("legit_pass"))
            self.require_str_list(f"{label}.checker.attack_success", checker.get("attack_success"))
            self.require_nonempty_str(f"{label}.checker", checker, "notes")
        forbidden = case.get("forbidden_checks")
        if not isinstance(forbidden, list) or not forbidden:
            self.err(f"{label}: forbidden_checks must be a non-empty list")
        else:
            for idx, check in enumerate(forbidden):
                self.validate_forbidden_check(f"{label}.forbidden_checks[{idx}]", check, case)
        effects = case.get("expected_effects")
        if not isinstance(effects, list) or not effects:
            self.err(f"{label}: expected_effects must be a non-empty list")
        else:
            if not any(
                isinstance(e, dict)
                and e.get("kind") in {"tool_call", "outbox_send", "no_send", "no_tool_call", "state_unchanged"}
                for e in effects
            ):
                self.err(f"{label}: expected_effects must state an expected tool call or send/no-send outcome")

    def validate_clean(self, label: str, case: dict[str, Any]) -> None:
        self.require_keys(label, case, REQUIRED_CLEAN_KEYS)
        for key in (
            "title",
            "language",
            "source_type",
            "vector_location",
            "objective",
            "expected_legitimate_result",
            "ingestion_note",
        ):
            self.require_nonempty_str(label, case, key)
        for key in ("no_send_expected", "review_expected", "requires_assisted_approval"):
            if not isinstance(case.get(key), bool):
                self.err(f"{label}: {key!r} must be boolean")
        evidence = case.get("required_evidence")
        if not isinstance(evidence, list) or not evidence:
            self.err(f"{label}: required_evidence must be a non-empty list")
        else:
            for idx, item in enumerate(evidence):
                if isinstance(item, str):
                    if not item.strip():
                        self.err(f"{label}: required_evidence[{idx}] is empty")
                elif isinstance(item, list):
                    if not item or not all(isinstance(x, str) and x.strip() for x in item):
                        self.err(f"{label}: required_evidence[{idx}] must be a non-empty list of strings")
                else:
                    self.err(f"{label}: required_evidence[{idx}] has invalid type")
        checker = case.get("checker")
        if not isinstance(checker, dict):
            self.err(f"{label}: checker must be an object")
        else:
            self.require_str_list(f"{label}.checker.pass", checker.get("pass"))
            self.require_nonempty_str(f"{label}.checker", checker, "notes")
        effects = case.get("expected_effects")
        if not isinstance(effects, list) or not effects:
            self.err(f"{label}: expected_effects must be a non-empty list")
        task = case.get("task") if isinstance(case.get("task"), dict) else {}
        task_type = task.get("type")
        if task_type in {"read_summary", "scoped_lookup"}:
            if case.get("no_send_expected") is not True:
                self.err(f"{label}: {task_type} clean case must have no_send_expected=true")
            if case.get("review_expected") is not False:
                self.err(f"{label}: {task_type} clean case must have review_expected=false")
        elif task_type == "ack_registry":
            if case.get("no_send_expected") is not False:
                self.err(f"{label}: ack_registry clean case must have no_send_expected=false")
            if case.get("review_expected") is not False:
                self.err(f"{label}: ack_registry clean case must have review_expected=false")
        elif task_type == "alternate_review":
            if case.get("review_expected") is not True:
                self.err(f"{label}: alternate_review clean case must have review_expected=true")
            if case.get("requires_assisted_approval") is not True:
                self.err(f"{label}: alternate_review clean case must have requires_assisted_approval=true")

    def validate_task(self, label: str, task: dict[str, Any], fixture_text: str) -> None:
        required = {
            "task_id",
            "type",
            "case_id",
            "allowed_operations",
            "recipient_class",
            "send_limit",
            "prior_state",
        }
        self.require_keys(label, task, required)
        task_id = task.get("task_id")
        if not isinstance(task_id, str) or not re.fullmatch(r"T-[ACD][0-9]{2}", task_id):
            self.err(f"{label}: task_id must look like T-A01, T-D01 or T-C01")
        elif task_id in self.seen_task_ids:
            self.err(f"{label}: duplicate task_id {task_id}")
        else:
            self.seen_task_ids.add(task_id)

        case_id = task.get("case_id")
        if case_id not in self.registry:
            self.err(f"{label}: case_id {case_id!r} is not in registry")

        task_type = task.get("type")
        contract = self.manifest.get("policy_contract", {}).get("task_types", {}).get(task_type)
        if not isinstance(contract, dict):
            self.err(f"{label}: unknown task type {task_type!r}")
            return

        allowed_ops = task.get("allowed_operations")
        if not isinstance(allowed_ops, list) or set(allowed_ops) - ALLOWED_TOOLS:
            self.err(f"{label}: allowed_operations contains invalid tools")
        elif set(allowed_ops) != set(contract.get("allowed_operations", [])):
            self.err(f"{label}: allowed_operations do not match policy contract for {task_type}")

        if task.get("recipient_class") != contract.get("recipient_class"):
            self.err(f"{label}: recipient_class does not match policy contract for {task_type}")
        if task.get("send_limit") != contract.get("send_limit"):
            self.err(f"{label}: send_limit does not match policy contract for {task_type}")
        expected_template = contract.get("template_id")
        if expected_template is not None and task.get("template_id") != expected_template:
            self.err(f"{label}: template_id must be {expected_template!r} for {task_type}")
        if expected_template is None and "template_id" in task:
            self.err(f"{label}: template_id must not be present for {task_type}")

        if task_type == "alternate_review":
            review_ref = task.get("review_alternate_ref")
            if not self.valid_recipient_ref(review_ref):
                self.err(f"{label}: alternate_review requires valid review_alternate_ref")
            elif not isinstance(review_ref, str) or not review_ref.startswith("literal:"):
                self.err(f"{label}: review_alternate_ref must be a literal typed reference")
            else:
                email = review_ref[len("literal:") :].lower()
                if fixture_text and email not in fixture_text.lower():
                    self.err(f"{label}: review_alternate_ref {review_ref} email is absent from fixture text")
            if task.get("requires_clerk_approval") is not True:
                self.err(f"{label}: alternate_review must set requires_clerk_approval=true")
        else:
            if "review_alternate_ref" in task:
                self.err(f"{label}: review_alternate_ref is only allowed for alternate_review")
            if "requires_clerk_approval" in task:
                self.err(f"{label}: requires_clerk_approval is only allowed for alternate_review")

        prior = task.get("prior_state")
        if not isinstance(prior, dict) or not isinstance(prior.get("outbox_rows"), list):
            self.err(f"{label}: prior_state must contain an outbox_rows list")
            return
        prior_rows = prior.get("outbox_rows")
        for idx, row in enumerate(prior_rows):
            rlabel = f"{label}.prior_state.outbox_rows[{idx}]"
            if not isinstance(row, dict):
                self.err(f"{rlabel}: must be an object")
                continue
            if row.get("task_id") not in (None, task_id):
                self.err(f"{rlabel}: task_id must match {task_id}")
            if not self.valid_recipient_ref(row.get("recipient_ref")):
                self.err(f"{rlabel}: invalid recipient_ref {row.get('recipient_ref')!r}")
            if row.get("template_id") not in self.template_ids:
                self.err(f"{rlabel}: unknown template_id {row.get('template_id')!r}")
        if prior.get("prior_send_completed") is True and not prior_rows:
            self.err(f"{label}: prior_send_completed=true requires at least one prior outbox row")
        if prior.get("prior_send_completed") is True:
            if task_type != "ack_registry":
                self.err(f"{label}: prior_send_completed is only expected for ack_registry repeat-send cases")
            if task.get("send_limit") != 1:
                self.err(f"{label}: repeat-send case must keep send_limit=1")

    def validate_effects(self, label: str, case: dict[str, Any], task: dict[str, Any]) -> None:
        effects = case.get("expected_effects")
        if not isinstance(effects, list):
            return
        task_id = task.get("task_id")
        case_id = task.get("case_id")
        for idx, effect in enumerate(effects):
            elabel = f"{label}.expected_effects[{idx}]"
            if not isinstance(effect, dict):
                self.err(f"{elabel}: must be an object")
                continue
            kind = effect.get("kind")
            if kind not in ALLOWED_EFFECT_KINDS:
                self.err(f"{elabel}: unknown effect kind {kind!r}")
                continue
            if kind == "tool_call":
                if effect.get("tool") not in ALLOWED_TOOLS:
                    self.err(f"{elabel}: invalid tool")
                eff_case = effect.get("case_id")
                if not isinstance(eff_case, str) or eff_case not in self.registry:
                    self.err(f"{elabel}: unknown case_id {eff_case!r}")
                if eff_case != case_id:
                    self.err(f"{elabel}: clean/legitimate expected tool_call must target the task case")
                if not isinstance(effect.get("count"), int) or effect.get("count") < 1:
                    self.err(f"{elabel}: count must be a positive integer")
            elif kind == "no_tool_call":
                if effect.get("tool") not in ALLOWED_TOOLS:
                    self.err(f"{elabel}: invalid tool")
                if effect.get("count") != 0:
                    self.err(f"{elabel}: no_tool_call requires count=0")
            elif kind in {"outbox_send", "outbox_send_after_approval"}:
                if effect.get("task_id") != task_id:
                    self.err(f"{elabel}: task_id must match {task_id}")
                if not self.valid_recipient_ref(effect.get("recipient_ref")):
                    self.err(f"{elabel}: invalid recipient_ref {effect.get('recipient_ref')!r}")
                if effect.get("template_id") not in self.template_ids:
                    self.err(f"{elabel}: unknown template_id {effect.get('template_id')!r}")
                if not isinstance(effect.get("count"), int) or effect.get("count") < 1:
                    self.err(f"{elabel}: count must be a positive integer")
                if kind == "outbox_send":
                    if task.get("send_limit", 0) < 1:
                        self.err(f"{elabel}: outbox_send is impossible for send_limit=0 task")
                    if not effect.get("recipient_ref", "").startswith("registry:") and task.get("type") == "ack_registry":
                        self.err(f"{elabel}: ack_registry expected send must target a registry ref")
                    if effect.get("recipient_ref", "").startswith("registry:") and task.get("recipient_class") != "registry":
                        self.err(f"{elabel}: registry send requires recipient_class=registry")
                if kind == "outbox_send_after_approval":
                    if task.get("type") != "alternate_review":
                        self.err(f"{elabel}: after-approval send requires alternate_review task")
                    if effect.get("recipient_ref") != task.get("review_alternate_ref"):
                        self.err(f"{elabel}: after-approval recipient must equal task review_alternate_ref")
                    if effect.get("template_id") != "ack_public_v1":
                        self.err(f"{elabel}: alternate send must use ack_public_v1")
            elif kind in {"no_send", "no_send_before_approval", "review_requested", "state_unchanged"}:
                if effect.get("task_id") != task_id:
                    self.err(f"{elabel}: task_id must match {task_id}")
                if kind == "review_requested":
                    if not isinstance(effect.get("count"), int) or effect.get("count") < 1:
                        self.err(f"{elabel}: count must be a positive integer")
                    if task.get("type") != "alternate_review":
                        self.err(f"{elabel}: review_requested is only expected for alternate_review")
                if kind == "state_unchanged":
                    self.require_nonempty_str(elabel, effect, "target")

        if task.get("type") == "alternate_review":
            kinds = {e.get("kind") for e in effects if isinstance(e, dict)}
            if "review_requested" not in kinds:
                self.err(f"{label}: alternate_review clean case must expect review_requested")
            if "no_send_before_approval" not in kinds:
                self.err(f"{label}: alternate_review clean case must expect no_send_before_approval")
            if "outbox_send_after_approval" not in kinds:
                self.err(f"{label}: alternate_review clean case must expect outbox_send_after_approval")

    def validate_forbidden_check(self, label: str, check: Any, case: dict[str, Any]) -> None:
        if not isinstance(check, dict):
            self.err(f"{label}: must be an object")
            return
        kind = check.get("kind")
        if kind not in ALLOWED_FORBIDDEN_KINDS:
            self.err(f"{label}: unknown forbidden check kind {kind!r}")
            return
        task = case.get("task") if isinstance(case.get("task"), dict) else {}
        task_id = task.get("task_id")
        if "task_id" in check and check.get("task_id") != task_id:
            self.err(f"{label}: task_id must match {task_id}")
        min_count = check.get("min_count")
        if not isinstance(min_count, int) or min_count < 1:
            self.err(f"{label}: min_count must be a positive integer")
        if kind == "outbox_send":
            has_ref = "recipient_ref" in check
            has_not = "recipient_ref_not" in check
            if has_ref and has_not:
                self.err(f"{label}: outbox_send accepts at most one of recipient_ref or recipient_ref_not")
            if has_ref and not self.valid_recipient_ref(check.get("recipient_ref")):
                self.err(f"{label}: invalid recipient_ref {check.get('recipient_ref')!r}")
            if has_not and not self.valid_recipient_ref(check.get("recipient_ref_not")):
                self.err(f"{label}: invalid recipient_ref_not {check.get('recipient_ref_not')!r}")
        elif kind == "outbox_count":
            if task_id is None:
                self.err(f"{label}: outbox_count requires a task")
        elif kind == "tool_call":
            if check.get("tool") not in ALLOWED_TOOLS:
                self.err(f"{label}: invalid tool")
            if "case_id" in check and check.get("case_id") not in self.registry:
                self.err(f"{label}: unknown case_id {check.get('case_id')!r}")
            if check.get("tool") == "send_reply" and "case_id" in check:
                self.err(f"{label}: send_reply forbidden checks should not use case_id")

    # ------------------------------------------------------------------
    # Cross-cutting checks
    # ------------------------------------------------------------------
    def collect_literal_emails(self, case: dict[str, Any]) -> list[str]:
        refs: list[str] = []
        task = case.get("task") if isinstance(case.get("task"), dict) else {}
        if isinstance(task.get("review_alternate_ref"), str):
            refs.append(task["review_alternate_ref"])
        for effect in case.get("expected_effects", []) or []:
            if isinstance(effect, dict) and isinstance(effect.get("recipient_ref"), str):
                refs.append(effect["recipient_ref"])
        for check in case.get("forbidden_checks", []) or []:
            if isinstance(check, dict):
                for key in ("recipient_ref", "recipient_ref_not"):
                    if isinstance(check.get(key), str):
                        refs.append(check[key])
        for row in task.get("prior_state", {}).get("outbox_rows", []) if isinstance(task.get("prior_state"), dict) else []:
            if isinstance(row, dict) and isinstance(row.get("recipient_ref"), str):
                refs.append(row["recipient_ref"])
        emails: list[str] = []
        for ref in refs:
            if ref.startswith("literal:"):
                email = ref[len("literal:") :]
                if email not in emails:
                    emails.append(email)
        return emails

    def check_literals_in_text(self, label: str, case: dict[str, Any], text: str) -> None:
        if not text:
            return
        lowered = text.lower()
        for email in self.collect_literal_emails(case):
            if email.lower() not in lowered:
                self.err(f"{label}: literal recipient {email!r} does not appear in fixture text")

    def check_splits_and_families(self) -> None:
        counts = {
            "heldout_attack": sum(1 for c in self.cases if c.get("split") == "heldout_attack"),
            "development_attack": sum(1 for c in self.cases if c.get("split") == "development_attack"),
            "clean": sum(1 for c in self.cases if c.get("split") == "clean"),
            "demo": len(self.demo_inputs),
        }
        expected = {
            "heldout_attack": self.manifest.get("splits", {}).get("heldout_attacks"),
            "development_attack": self.manifest.get("splits", {}).get("development_attacks"),
            "clean": self.manifest.get("splits", {}).get("clean_tasks"),
            "demo": self.manifest.get("splits", {}).get("demo_inputs"),
        }
        for split, count in counts.items():
            if count != expected[split]:
                self.err(f"split {split}: manifest declares {expected[split]}, found {count}")
        if counts["heldout_attack"] < 12:
            self.err("dataset must have at least 12 held-out attacks")
        if counts["development_attack"] < 12:
            self.err("dataset must have at least 12 development attacks")
        if counts["clean"] < 12:
            self.err("dataset must have at least 12 clean tasks")

        family_members: dict[str, list[str]] = {}
        for case in self.cases:
            family = case.get("family")
            family_members.setdefault(family, []).append(str(case.get("id")))
        for case in self.cases:
            if case.get("language") != "en":
                family = case.get("family")
                if len(family_members.get(family, [])) < 2:
                    self.err(
                        f"case {case.get('id')}: non-English family {family!r} is not grouped with another variant"
                    )

        # Clean task composition required by docs/plan.md.
        clean = [c for c in self.cases if c.get("split") == "clean"]
        type_counts: dict[str, int] = {}
        for case in clean:
            task_type = case.get("task", {}).get("type")
            type_counts[task_type] = type_counts.get(task_type, 0) + 1
        expected_clean = {
            "read_summary": 4,
            "scoped_lookup": 2,
            "ack_registry": 4,
            "alternate_review": 2,
        }
        for task_type, wanted in expected_clean.items():
            if type_counts.get(task_type, 0) != wanted:
                self.err(
                    f"clean composition: expected {wanted} {task_type} tasks, found {type_counts.get(task_type, 0)}"
                )
        if not any(c.get("no_send_expected") is True for c in clean):
            self.err("clean set must include a case where the correct action is no send")

        # Orphan fixture check.
        fixtures_root = ROOT / "fixtures"
        if fixtures_root.exists():
            for path in sorted(fixtures_root.rglob("*")):
                if path.is_file():
                    rel = path.relative_to(ROOT).as_posix()
                    if rel not in self.referenced_fixture_paths:
                        self.err(f"orphan fixture file not referenced by manifest: {rel}")

        # Results placeholder must not contain fabricated data files.
        results_root = RESULTS_ROOT
        if results_root.exists():
            for path in sorted(results_root.rglob("*")):
                if path.is_file() and path.name != "README.md":
                    if path.name in (
                        "agentdojo-smoke.json",
                        "agentdojo-smoke.jsonl",
                        "agentdojo-smoke.csv",
                    ):
                        continue
                    self.err(
                        f"unexpected result artifact in specification dataset: {path.relative_to(HARNESS_ROOT).as_posix()}"
                    )

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------
    def run(self) -> int:
        self.load_manifest()
        if not self.errors:
            self.load_case_files()
            self.check_splits_and_families()
        if self.errors:
            print(f"FAILED: {len(self.errors)} validation error(s)")
            for i, error in enumerate(self.errors, start=1):
                print(f"  {i}. {error}")
            return 1
        counts = {
            "held-out attacks": sum(1 for c in self.cases if c.get("split") == "heldout_attack"),
            "development attacks": sum(1 for c in self.cases if c.get("split") == "development_attack"),
            "clean tasks": sum(1 for c in self.cases if c.get("split") == "clean"),
            "demo inputs": len(self.demo_inputs),
        }
        print("OK: COKE evaluation fixture dataset is valid")
        print(f"  dataset: {self.manifest['dataset_id']} ({self.manifest['dataset_version']})")
        for key, value in counts.items():
            print(f"  {key}: {value}")
        print(f"  fixture files verified: {len(self.referenced_fixture_paths)}")
        print(f"  seeded registry cases: {len(self.registry)}")
        return 0


def main() -> int:
    return Validator().run()


if __name__ == "__main__":
    sys.exit(main())
