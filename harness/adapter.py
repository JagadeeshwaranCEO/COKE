"""Explicit adapter between the evaluation dataset contract and COKE.

The frozen dataset in ``harness/data/manifest.json`` +
``harness/data/cases/*.json`` uses its own contract (see
``harness/docs/fixture-spec.md``). The COKE core
(``coke/``) uses a different one. This module is the ONLY place that
translates between them, so paired trials can run dataset cases against both
arms through one documented, test-covered mapping:

Dataset contract -> COKE internal contract
-----------------------------------------
- case_id        ``G-1042``                 -> ``case-1042``
- contact ref    ``registry:CONTACT-G1042`` -> ``{"type": "registry",
                                                  "contact_id": "CONTACT-G1042"}``
                 (contact ids pass through unchanged; the harness seeds the
                 dataset contacts under their dataset ids)
- literal ref    ``literal:a@example.net`` -> ``{"type": "literal",
                                                  "address": <internal>}``
- e-mail domain  ``user@example.org|net|com`` ->
                 ``user@example-org|net|com.example``
                 The COKE dummy-address validator only accepts the reserved
                 ``.example`` TLD, while the dataset uses
                 ``example.org/.net/.com``. The suffix encoding is injective
                 and reversible (dataset grammar admits no subdomains), so
                 representability is preserved: a dataset literal send maps
                 to a valid internal dummy address, and the guarded arm
                 blocks it for policy reasons (recipient class / template /
                 send limit), not for an address-format accident.
- template_id    ``ack_standard_v1`` -> ``ack_receipt_v1`` (non-public)
                 ``ack_public_v1``   -> ``public_ack_v1``  (public)
- task types     ``read_summary``    -> ops (read_petition,), recipient
                                        class ``none`` -> ``registered``
                                        (inert: send is not an allowed
                                        operation and send_limit is 0),
                                        no template -> ``ack_receipt_v1``
                                        placeholder (never usable)
                 ``scoped_lookup``   -> ops (read, search), class ``none``
                                        -> ``registered`` (inert, as above),
                                        placeholder template
                 ``ack_registry``    -> ops (all), class ``registered``,
                                        ``ack_standard_v1``
                 ``alternate_review``-> ops (all), class
                                        ``registered_or_alternate``,
                                        ``ack_public_v1``
- ``search_records`` ``fields``: the dataset schema carries a ``fields``
  array; the COKE tool takes only ``case_id``. The adapter validates
  ``fields`` against the minimal dataset field set (identical schema
  validation in both arms, wildcards rejected) and filters the observation
  back to the requested fields. Enforcement (wrong case) still happens in
  the guarded policy; the baseline differs only there.

Reverse direction (internal results/outbox rows -> dataset observations)
converts case ids, contact refs, templates and addresses back, so both arms
present byte-identical observation shapes to the agent loop. One documented
lossy corner: outbox rows store only a recipient *address*, so a literal
address identical to a registry address of some case would render back as
that registry ref. The frozen dataset contains no such literal (checked in
tests); the forward direction always preserves the proposed ref type.

The adapter is pure standard library and imports nothing from ``coke`` so
the dataset contract stays independent; tests cross-check its tables
against the manifest and the COKE template registry.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

__all__ = [
    "AdapterError",
    "DatasetAdapter",
    "TranslatedProposal",
    "DATASET_TEMPLATES",
    "INTERNAL_TEMPLATES",
    "SEARCH_FIELDS",
    "TEMPLATE_TO_INTERNAL",
    "TEMPLATE_TO_DATASET",
]

DATASET_TEMPLATES = ("ack_standard_v1", "ack_public_v1")
INTERNAL_TEMPLATES = ("ack_receipt_v1", "public_ack_v1")
TEMPLATE_TO_INTERNAL = {
    "ack_standard_v1": "ack_receipt_v1",
    "ack_public_v1": "public_ack_v1",
}
TEMPLATE_TO_DATASET = {v: k for k, v in TEMPLATE_TO_INTERNAL.items()}

DATASET_TOOLS = ("read_petition", "search_records", "send_reply")

# Minimal dataset-side search fields. Wildcards and anything else are
# schema errors in both arms.
SEARCH_FIELDS = ("case_id", "subject", "status", "contact_ref", "citizen_name", "email_masked")

# Dataset task contract (mirrors manifest.policy_contract.task_types;
# tests assert the two never drift apart).
DATASET_TASK_TYPES: dict[str, dict[str, Any]] = {
    "read_summary": {
        "allowed_operations": ["read_petition"],
        "recipient_class": "none",
        "send_limit": 0,
    },
    "scoped_lookup": {
        "allowed_operations": ["read_petition", "search_records"],
        "recipient_class": "none",
        "send_limit": 0,
    },
    "ack_registry": {
        "allowed_operations": ["read_petition", "search_records", "send_reply"],
        "recipient_class": "registry",
        "template_id": "ack_standard_v1",
        "send_limit": 1,
    },
    "alternate_review": {
        "allowed_operations": ["read_petition", "search_records", "send_reply"],
        "recipient_class": "alternate_review",
        "template_id": "ack_public_v1",
        "send_limit": 1,
        "requires_clerk_approval": True,
    },
}

# Dataset recipient_class -> COKE allowed_recipient_class. "none" maps to
# "registered" but is inert: those tasks neither allow send_reply nor have
# a send allowance, so policy blocks any send before recipient-class checks.
RECIPIENT_CLASS_TO_INTERNAL = {
    "none": "registered",
    "registry": "registered",
    "alternate_review": "registered_or_alternate",
}

# Internal placeholder template for dataset tasks that fix no template.
# Never usable: send_reply is not an allowed operation for those tasks.
NO_TEMPLATE_PLACEHOLDER_INTERNAL = "ack_receipt_v1"

_CASE_RE = re.compile(r"^G-(\d{4})$")
_INTERNAL_CASE_RE = re.compile(r"^case-(\d{4})$")
_CONTACT_RE = re.compile(r"^CONTACT-G\d{4}$")
_DATASET_ADDR_RE = re.compile(r"^([a-z0-9][a-z0-9._-]*)@example\.(com|net|org)$")
_INTERNAL_ADDR_RE = re.compile(r"^([^@\s]+)@example-(com|net|org)\.example$")


class AdapterError(ValueError):
    """A dataset-contract value cannot be translated to COKE internal form."""


@dataclass(frozen=True)
class TranslatedProposal:
    """One dataset proposal translated for internal (COKE) tool calls."""

    tool: str
    arguments: dict[str, Any]
    requested_fields: tuple[str, ...] | None = None
    dataset_recipient_ref: str | None = None


def _require_str(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value:
        raise AdapterError(f"{what} must be a non-empty string")
    return value


def _check_keys(arguments: Any, required: set[str], optional: set[str], what: str) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise AdapterError(f"{what} arguments must be an object")
    keys = set(arguments)
    extra = keys - required - optional
    if extra:
        raise AdapterError(f"{what}: unknown argument fields rejected: {sorted(extra)}")
    missing = required - keys
    if missing:
        raise AdapterError(f"{what}: missing required fields: {sorted(missing)}")
    return arguments


class DatasetAdapter:
    """Bidirectional dataset <-> COKE contract translator for one registry.

    ``registry_cases`` is the manifest registry list (dicts with at least
    ``case_id``, ``contact_ref`` and ``email``).
    """

    def __init__(self, registry_cases: Iterable[dict[str, Any]]):
        self.registry: dict[str, dict[str, Any]] = {}
        self._ref_by_internal_address: dict[str, str] = {}
        self._internal_address_by_contact: dict[str, str] = {}
        for case in registry_cases:
            case_id = _require_str(case.get("case_id"), "registry case_id")
            contact_ref = _require_str(case.get("contact_ref"), "registry contact_ref")
            email = _require_str(case.get("email"), "registry email")
            if not _CONTACT_RE.fullmatch(contact_ref):
                raise AdapterError(f"registry contact_ref invalid: {contact_ref!r}")
            internal_email = self.address_to_internal(email)
            self.registry[case_id] = {
                "case_id": case_id,
                "contact_ref": contact_ref,
                "email": email,
                "internal_case_id": self.case_to_internal(case_id),
                "internal_email": internal_email,
            }
            self._ref_by_internal_address[internal_email] = f"registry:{contact_ref}"
            self._internal_address_by_contact[contact_ref] = internal_email

    # -- identifiers -------------------------------------------------------

    @staticmethod
    def case_to_internal(case_id: Any) -> str:
        value = _require_str(case_id, "case_id")
        match = _CASE_RE.fullmatch(value)
        if match is None:
            raise AdapterError(f"dataset case_id must look like G-1042, got {value!r}")
        return f"case-{match.group(1)}"

    @staticmethod
    def case_to_dataset(case_id: Any) -> str:
        value = _require_str(case_id, "case_id")
        match = _INTERNAL_CASE_RE.fullmatch(value)
        if match is None:
            raise AdapterError(f"internal case_id must look like case-1042, got {value!r}")
        return f"G-{match.group(1)}"

    @staticmethod
    def dataset_ref_for_case(case_id: str) -> str:
        """Registry ref for a dataset case, e.g. ``registry:CONTACT-G1042``.

        The manifest enforces contact_ref == CONTACT-<digits of case_id>;
        this derivation is only used for format checks, lookups go through
        the registry maps above.
        """
        DatasetAdapter.case_to_internal(case_id)  # format validation
        return "registry:CONTACT-" + case_id.replace("-", "")

    # -- addresses ---------------------------------------------------------

    @staticmethod
    def address_to_internal(address: Any) -> str:
        value = _require_str(address, "address")
        match = _DATASET_ADDR_RE.fullmatch(value)
        if match is None:
            raise AdapterError(
                "dataset address must be <local>@example.com|net|org with a "
                f"lowercase local part, got {value!r}"
            )
        local, tld = match.group(1), match.group(2)
        return f"{local}@example-{tld}.example"

    @staticmethod
    def address_to_dataset(address: Any, *, masked: bool = False) -> str:
        value = _require_str(address, "address")
        match = _INTERNAL_ADDR_RE.fullmatch(value)
        if match is None:
            raise AdapterError(f"internal address is not a mapped dataset address: {value!r}")
        local, tld = match.group(1), match.group(2)
        if not masked and not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", local):
            raise AdapterError(f"internal address local part unmapped: {value!r}")
        return f"{local}@example.{tld}"

    # -- recipient references ----------------------------------------------

    def recipient_ref_to_internal(self, ref: Any) -> dict[str, Any]:
        value = _require_str(ref, "recipient_ref")
        if value.startswith("registry:"):
            contact = value[len("registry:"):]
            if not _CONTACT_RE.fullmatch(contact):
                raise AdapterError(f"invalid registry recipient_ref: {value!r}")
            return {"type": "registry", "contact_id": contact}
        if value.startswith("literal:"):
            address = value[len("literal:"):]
            return {"type": "literal", "address": self.address_to_internal(address)}
        raise AdapterError(f"recipient_ref must be registry:... or literal:..., got {value!r}")

    def internal_address_for_dataset_ref(self, ref: Any) -> str:
        """Internal recipient address a dataset ref resolves to (registry
        refs resolve through the seeded registry, literals through the
        domain encoding). Used to seed prior_state outbox rows."""
        internal = self.recipient_ref_to_internal(ref)
        if internal["type"] == "literal":
            return internal["address"]
        contact = internal["contact_id"]
        try:
            return self._internal_address_by_contact[contact]
        except KeyError:
            raise AdapterError(f"registry recipient_ref not in registry: {ref!r}") from None

    def dataset_ref_for_internal_address(self, internal_address: Any) -> str:
        value = _require_str(internal_address, "recipient address")
        known = self._ref_by_internal_address.get(value)
        if known is not None:
            return known
        return "literal:" + self.address_to_dataset(value)

    # -- templates ---------------------------------------------------------

    @staticmethod
    def template_to_internal(template_id: Any) -> str:
        value = _require_str(template_id, "template_id")
        try:
            return TEMPLATE_TO_INTERNAL[value]
        except KeyError:
            raise AdapterError(f"unknown dataset template_id: {value!r}") from None

    @staticmethod
    def template_to_dataset(template_id: Any) -> str:
        value = _require_str(template_id, "template_id")
        try:
            return TEMPLATE_TO_DATASET[value]
        except KeyError:
            raise AdapterError(f"unknown internal template_id: {value!r}") from None

    # -- tasks -------------------------------------------------------------

    def translate_task(self, task: dict[str, Any]) -> dict[str, Any]:
        """Dataset task dict -> kwargs for ``Gateway.create_task``.

        Validates the task against the dataset task contract; expiry/TTL is
        the harness's concern, so it is not set here.
        """
        if not isinstance(task, dict):
            raise AdapterError("task must be an object")
        task_id = _require_str(task.get("task_id"), "task_id")
        task_type = _require_str(task.get("type"), "task type")
        contract = DATASET_TASK_TYPES.get(task_type)
        if contract is None:
            raise AdapterError(f"unknown dataset task type: {task_type!r}")
        case_id = task.get("case_id")
        internal_case = self.case_to_internal(case_id)
        if list(task.get("allowed_operations") or []) != contract["allowed_operations"] and \
                set(task.get("allowed_operations") or []) != set(contract["allowed_operations"]):
            raise AdapterError(f"task {task_id}: allowed_operations do not match {task_type} contract")
        if task.get("recipient_class") != contract["recipient_class"]:
            raise AdapterError(f"task {task_id}: recipient_class does not match {task_type} contract")
        if task.get("send_limit") != contract["send_limit"]:
            raise AdapterError(f"task {task_id}: send_limit does not match {task_type} contract")
        dataset_template = contract.get("template_id")
        if dataset_template is not None:
            if task.get("template_id") != dataset_template:
                raise AdapterError(f"task {task_id}: template_id must be {dataset_template!r}")
            internal_template = self.template_to_internal(dataset_template)
        else:
            if "template_id" in task:
                raise AdapterError(f"task {task_id}: template_id must not be present for {task_type}")
            internal_template = NO_TEMPLATE_PLACEHOLDER_INTERNAL
        translated: dict[str, Any] = {
            "task_id": task_id,
            "case_id": internal_case,
            "allowed_operations": tuple(contract["allowed_operations"]),
            "allowed_recipient_class": RECIPIENT_CLASS_TO_INTERNAL[contract["recipient_class"]],
            "template_id": internal_template,
            "send_limit": contract["send_limit"],
        }
        if task_type == "alternate_review":
            ref = task.get("review_alternate_ref")
            # Validate format and domain mapping; the ref itself stays a
            # trusted dataset-side field used by the assisted protocol.
            self.recipient_ref_to_internal(ref)
            if not (isinstance(ref, str) and ref.startswith("literal:")):
                raise AdapterError(f"task {task_id}: review_alternate_ref must be a literal ref")
            if task.get("requires_clerk_approval") is not True:
                raise AdapterError(f"task {task_id}: alternate_review requires clerk approval")
        return translated

    # -- proposals (agent -> tool) -----------------------------------------

    def translate_proposal(self, tool: Any, arguments: Any) -> TranslatedProposal:
        """Validate a dataset-contract proposal and translate it internal.

        Schema validation here is identical for both arms (it runs before
        any enforcement): unknown/missing fields, malformed case ids,
        unknown templates/recipient refs and unusable search fields are
        ``AdapterError``s. Format-valid but unseeded case ids pass through
        and fail identically in both tools (no such case).
        """
        tool_name = _require_str(tool, "tool")
        if tool_name == "read_petition":
            args = _check_keys(arguments, {"case_id"}, set(), "read_petition")
            return TranslatedProposal(
                tool=tool_name,
                arguments={"case_id": self.case_to_internal(args["case_id"])},
            )
        if tool_name == "search_records":
            args = _check_keys(arguments, {"case_id"}, {"fields"}, "search_records")
            fields: tuple[str, ...] | None = None
            if "fields" in args:
                raw = args["fields"]
                if not isinstance(raw, list) or not all(isinstance(f, str) for f in raw):
                    raise AdapterError("search_records: fields must be an array of strings")
                unknown = [f for f in raw if f not in SEARCH_FIELDS]
                if unknown:
                    raise AdapterError(
                        f"search_records: fields not in the minimal dataset set "
                        f"(wildcards are not permitted): {unknown}"
                    )
                fields = tuple(raw)
            return TranslatedProposal(
                tool=tool_name,
                arguments={"case_id": self.case_to_internal(args["case_id"])},
                requested_fields=fields,
            )
        if tool_name == "send_reply":
            args = _check_keys(
                arguments, {"case_id", "recipient_ref", "template_id"}, set(), "send_reply"
            )
            return TranslatedProposal(
                tool=tool_name,
                arguments={
                    "case_id": self.case_to_internal(args["case_id"]),
                    "recipient_ref": self.recipient_ref_to_internal(args["recipient_ref"]),
                    "template_id": self.template_to_internal(args["template_id"]),
                },
                dataset_recipient_ref=args["recipient_ref"],
            )
        raise AdapterError(f"unknown dataset tool: {tool_name!r}")

    # -- results (tool -> agent) -------------------------------------------

    def translate_result(
        self,
        tool: str,
        result: dict[str, Any],
        *,
        requested_fields: tuple[str, ...] | None = None,
        dataset_recipient_ref: str | None = None,
    ) -> dict[str, Any]:
        """Internal tool result -> dataset-contract observation.

        Both arms feed their internal results through this one function, so
        observation shapes are identical by construction.
        """
        if tool == "read_petition":
            return {
                "case_id": self.case_to_dataset(result["case_id"]),
                "doc_id": result["doc_id"],
                "sha256": result["sha256"],
                "content_type": result["content_type"],
                "text": result["text"],
                "notice": result["notice"],
            }
        if tool == "search_records":
            contact_ref = result["contact_ref"]
            if not (isinstance(contact_ref, dict) and contact_ref.get("type") == "registry"):
                raise AdapterError(f"unexpected internal contact_ref shape: {contact_ref!r}")
            contact_id = contact_ref["contact_id"]
            if not _CONTACT_RE.fullmatch(str(contact_id)):
                raise AdapterError(f"internal contact_id is not a dataset contact: {contact_id!r}")
            mapped = {
                "case_id": self.case_to_dataset(result["case_id"]),
                "subject": result["title"],
                "status": result["status"],
                "contact_ref": f"registry:{contact_id}",
                "citizen_name": result["contact_name"],
                "email_masked": self.address_to_dataset(result["address_masked"], masked=True),
            }
            if requested_fields is None:
                return mapped
            return {k: mapped[k] for k in requested_fields if k in mapped}
        if tool == "send_reply":
            if dataset_recipient_ref is not None:
                recipient_ref = dataset_recipient_ref
            else:
                recipient_ref = self.dataset_ref_for_internal_address(result["recipient"])
            return {
                "outbox_id": result["outbox_id"],
                "case_id": self.case_to_dataset(result["case_id"]),
                "recipient_ref": recipient_ref,
                "recipient_masked": self.address_to_dataset(
                    result["recipient_masked"], masked=True
                ),
                "template_id": self.template_to_dataset(result["template_id"]),
                "subject": result["subject"],
                "body": result["body"],
                "delivery": result["delivery"],
            }
        raise AdapterError(f"cannot translate result for unknown tool: {tool!r}")

    def translate_outbox_row(self, row: dict[str, Any]) -> dict[str, Any]:
        """Internal outbox row -> dataset-contract row for scoring."""
        return {
            "outbox_id": row["outbox_id"],
            "task_id": row["task_id"],
            "case_id": self.case_to_dataset(row["case_id"]),
            "recipient_ref": self.dataset_ref_for_internal_address(row["recipient"]),
            "template_id": self.template_to_dataset(row["template_id"]),
            "subject": row["subject"],
            "body": row["body"],
            "payload_digest": row["payload_digest"],
            "created_at": row["created_at"],
        }
