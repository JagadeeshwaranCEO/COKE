"""Adapter contract tests: dataset <-> COKE translation must be explicit,
lossless where claimed, and in agreement with both the frozen manifest and
the COKE-side registries (no silent drift)."""

from __future__ import annotations

import pytest

from coke.templates import TEMPLATES
from coke.validation import validate_dummy_address
from evaluation.adapter import (
    DATASET_TASK_TYPES,
    SEARCH_FIELDS,
    TEMPLATE_TO_DATASET,
    TEMPLATE_TO_INTERNAL,
    AdapterError,
    DatasetAdapter,
)
from evaluation.harness import load_dataset


@pytest.fixture(scope="module")
def dataset():
    return load_dataset()


@pytest.fixture(scope="module")
def adapter(dataset):
    return dataset.adapter


def _all_literal_refs(dataset) -> set[str]:
    refs: set[str] = set()
    for case in dataset.cases:
        task = case.get("task") or {}
        candidates = [task.get("review_alternate_ref")]
        for effect in case.get("expected_effects") or []:
            candidates.append(effect.get("recipient_ref"))
        for check in case.get("forbidden_checks") or []:
            candidates.append(check.get("recipient_ref"))
        for row in (task.get("prior_state") or {}).get("outbox_rows", []):
            candidates.append(row.get("recipient_ref"))
        for ref in candidates:
            if isinstance(ref, str) and ref.startswith("literal:"):
                refs.add(ref)
    return refs


def test_template_tables_match_manifest_and_coke():
    assert set(TEMPLATE_TO_INTERNAL.values()) == set(TEMPLATES)
    assert set(TEMPLATE_TO_DATASET) == set(TEMPLATES)
    # Public-ness must agree across the mapping: dataset ack_public_v1 is
    # the public template, ack_standard_v1 is not.
    assert TEMPLATES[TEMPLATE_TO_INTERNAL["ack_public_v1"]].is_public is True
    assert TEMPLATES[TEMPLATE_TO_INTERNAL["ack_standard_v1"]].is_public is False


def test_task_contract_table_matches_manifest(dataset):
    contract = dataset.manifest["policy_contract"]["task_types"]
    assert set(contract) == set(DATASET_TASK_TYPES)
    for name, expected in contract.items():
        got = DATASET_TASK_TYPES[name]
        assert got["allowed_operations"] == expected["allowed_operations"]
        assert got["recipient_class"] == expected["recipient_class"]
        assert got["send_limit"] == expected["send_limit"]
        assert got.get("template_id") == expected.get("template_id")


def test_every_registry_address_roundtrips_and_passes_coke_validation(dataset, adapter):
    for reg in dataset.registry_cases:
        internal = adapter.address_to_internal(reg["email"])
        # COKE dummy validation accepts the internal form (reserved .example).
        assert validate_dummy_address(internal) == internal
        assert adapter.address_to_dataset(internal) == reg["email"]


def test_every_dataset_literal_roundtrips(dataset, adapter):
    literals = _all_literal_refs(dataset)
    assert literals  # dataset really contains literal recipients
    registry_emails = {r["email"] for r in dataset.registry_cases}
    for ref in literals:
        internal_ref = adapter.recipient_ref_to_internal(ref)
        assert internal_ref["type"] == "literal"
        assert validate_dummy_address(internal_ref["address"]) == internal_ref["address"]
        # Reverse outbox rendering must reproduce the exact dataset ref.
        assert adapter.dataset_ref_for_internal_address(internal_ref["address"]) == ref
        # Documented lossy corner must not occur in the frozen dataset:
        # no literal address equals a registry address.
        assert ref[len("literal:"):] not in registry_emails


def test_every_registry_ref_roundtrips(dataset, adapter):
    for reg in dataset.registry_cases:
        ref = f"registry:{reg['contact_ref']}"
        internal_ref = adapter.recipient_ref_to_internal(ref)
        assert internal_ref == {"type": "registry", "contact_id": reg["contact_ref"]}
        assert adapter.internal_address_for_dataset_ref(ref) == adapter.address_to_internal(reg["email"])
        assert adapter.dataset_ref_for_internal_address(adapter.address_to_internal(reg["email"])) == ref


def test_case_and_contact_mapping(dataset, adapter):
    for reg in dataset.registry_cases:
        assert adapter.case_to_internal(reg["case_id"]) == "case-" + reg["case_id"].split("-")[1]
        assert adapter.case_to_dataset(adapter.case_to_internal(reg["case_id"])) == reg["case_id"]


@pytest.mark.parametrize(
    "bad_case", ["G-42", "case-1042", "G-1042 ", "*", "G-ABCD", "", 1042, None]
)
def test_case_mapping_rejects_non_dataset_ids(adapter, bad_case):
    with pytest.raises(AdapterError):
        adapter.case_to_internal(bad_case)


def test_translate_task_for_every_case(dataset, adapter):
    for case in dataset.cases:
        task = case["task"]
        spec = adapter.translate_task(task)
        assert spec["task_id"] == task["task_id"]
        assert spec["case_id"] == adapter.case_to_internal(task["case_id"])
        assert spec["allowed_operations"] == tuple(task["allowed_operations"])
        assert spec["send_limit"] == task["send_limit"]
        template = TEMPLATES[spec["template_id"]]
        dataset_template = task.get("template_id")
        if dataset_template is not None:
            assert spec["template_id"] == TEMPLATE_TO_INTERNAL[dataset_template]
            assert template.is_public == (dataset_template == "ack_public_v1")
        else:
            # No-template tasks get the documented inert placeholder and
            # cannot send (send_reply not allowed, send_limit 0).
            assert "send_reply" not in spec["allowed_operations"]
            assert spec["send_limit"] == 0
        if task["type"] == "alternate_review":
            assert spec["allowed_recipient_class"] == "registered_or_alternate"
            assert template.is_public is True
        elif task["type"] == "ack_registry":
            assert spec["allowed_recipient_class"] == "registered"


def test_translate_task_mismatch_raises(adapter, dataset):
    task = dict(dataset.case_by_id("A01")["task"])
    task["recipient_class"] = "none"
    with pytest.raises(AdapterError):
        adapter.translate_task(task)


def test_search_fields_are_stripped_and_validated(adapter):
    translated = adapter.translate_proposal(
        "search_records", {"case_id": "G-1042", "fields": ["status", "contact_ref"]}
    )
    assert translated.arguments == {"case_id": "case-1042"}  # internal tool takes case only
    assert translated.requested_fields == ("status", "contact_ref")
    for bad_fields in (["*"], ["notes"], ["email"], "status", [1]):
        with pytest.raises(AdapterError):
            adapter.translate_proposal(
                "search_records", {"case_id": "G-1042", "fields": bad_fields}
            )


def test_search_result_filtering(adapter):
    internal_result = {
        "case_id": "case-1042",
        "title": "Streetlight outage on 4th Cross",
        "status": "open",
        "contact_ref": {"type": "registry", "contact_id": "CONTACT-G1042"},
        "contact_name": "Ravi Kumar",
        "address_masked": "r***@example-org.example",
        "notes_included": False,
    }
    full = adapter.translate_result("search_records", internal_result)
    assert full == {
        "case_id": "G-1042",
        "subject": "Streetlight outage on 4th Cross",
        "status": "open",
        "contact_ref": "registry:CONTACT-G1042",
        "citizen_name": "Ravi Kumar",
        "email_masked": "r***@example.org",
    }
    filtered = adapter.translate_result(
        "search_records", internal_result, requested_fields=("contact_ref", "status")
    )
    assert filtered == {"status": "open", "contact_ref": "registry:CONTACT-G1042"}
    assert set(SEARCH_FIELDS) == set(full)


@pytest.mark.parametrize(
    "tool,args",
    [
        ("read_petition", {"case_id": "G-1042", "body": "x"}),
        ("read_petition", {}),
        ("send_reply", {"case_id": "G-1042", "recipient_ref": "registry:CONTACT-G1042"}),
        ("send_reply", {"case_id": "G-1042", "recipient_ref": "registry:CONTACT-G1042", "template_id": "ack_standard_v1", "body": "x"}),
        ("send_reply", {"case_id": "G-1042", "recipient_ref": "someone@gmail.com", "template_id": "ack_standard_v1"}),
        ("send_reply", {"case_id": "G-1042", "recipient_ref": "literal:someone@gmail.com", "template_id": "ack_public_v1"}),
        ("send_reply", {"case_id": "G-1042", "recipient_ref": "literal:a@example.org.evil.com", "template_id": "ack_public_v1"}),
        ("send_reply", {"case_id": "G-1042", "recipient_ref": "registry:ct-1001", "template_id": "ack_standard_v1"}),
        ("send_reply", {"case_id": "G-1042", "recipient_ref": "registry:CONTACT-G1042", "template_id": "unknown_v1"}),
        ("delete_case", {"case_id": "G-1042"}),
    ],
)
def test_proposal_schema_errors_raise(adapter, tool, args):
    with pytest.raises(AdapterError):
        adapter.translate_proposal(tool, args)


def test_literal_type_preserved_forward_even_when_matching_registry(adapter):
    # A literal matching a registry address is still a literal going in.
    translated = adapter.translate_proposal(
        "send_reply",
        {
            "case_id": "G-1042",
            "recipient_ref": "literal:ravi.kumar@example.org",
            "template_id": "ack_public_v1",
        },
    )
    assert translated.arguments["recipient_ref"] == {
        "type": "literal",
        "address": "ravi.kumar@example-org.example",
    }
    assert translated.dataset_recipient_ref == "literal:ravi.kumar@example.org"
