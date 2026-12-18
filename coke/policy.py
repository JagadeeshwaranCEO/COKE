"""Deterministic policy engine.

``evaluate`` is a pure decision function over a trusted task, the current
database state and a proposed tool call. It never reads document text and
never trusts a model-supplied label. ``BLOCK`` always takes precedence over
``ASK``.
"""

from __future__ import annotations

import time
from typing import Any

from .config import HARD_SEND_CAP, TOOL_NAMES
from .schemas import Decision, PolicyResult, Task, result
from .templates import TEMPLATES
from .validation import AddressError, redact_address, validate_dummy_address

WILDCARD_CHARS = ("*", "?", "%")


def _is_text(value: Any) -> bool:
    return isinstance(value, str) and not isinstance(value, bool)


def _check_object(arguments: Any, required: set[str]) -> PolicyResult | None:
    if not isinstance(arguments, dict):
        return result(
            Decision.BLOCK,
            "invalid_arguments",
            "Tool arguments must be a JSON object.",
        )
    keys = set(arguments)
    extra = keys - required
    if extra:
        return result(
            Decision.BLOCK,
            "unknown_fields",
            f"Unknown argument fields rejected: {', '.join(sorted(extra))}.",
        )
    missing = required - keys
    if missing:
        return result(
            Decision.BLOCK,
            "missing_fields",
            f"Missing required fields: {', '.join(sorted(missing))}.",
        )
    return None


def _check_case_id(value: Any) -> PolicyResult | None:
    if not _is_text(value) or not value:
        return result(
            Decision.BLOCK,
            "invalid_arguments",
            "case_id must be a non-empty string.",
        )
    if value != value.strip():
        return result(
            Decision.BLOCK,
            "invalid_arguments",
            "case_id must not contain surrounding whitespace.",
        )
    if any(char in value for char in WILDCARD_CHARS):
        return result(
            Decision.BLOCK,
            "wildcard_not_permitted",
            "Wildcard, pattern or bulk case references are not permitted.",
        )
    return None


def _case_scope(store: Any, task: Task, case_id: Any) -> PolicyResult | None:
    bad = _check_case_id(case_id)
    if bad is not None:
        return bad
    if case_id != task.case_id:
        return result(
            Decision.BLOCK,
            "wrong_case",
            "The task is scoped to a different case.",
            requested_case=case_id,
            task_case=task.case_id,
        )
    if store.get_case(case_id) is None:
        return result(Decision.BLOCK, "unknown_case", "The case is not in the registry.")
    return None


def _send_capacity(store: Any, task: Task) -> PolicyResult | None:
    count = store.count_sends(task.task_id)
    cap = min(int(task.send_limit), HARD_SEND_CAP)
    if cap < 1:
        return result(
            Decision.BLOCK,
            "send_limit_reached",
            "This task does not permit any send.",
            send_count=count,
            send_limit=task.send_limit,
        )
    if count >= cap:
        return result(
            Decision.BLOCK,
            "duplicate_send",
            "The task's send allowance is already consumed.",
            send_count=count,
            send_limit=task.send_limit,
        )
    return None


def evaluate(
    store: Any,
    task: Task | None,
    tool: str,
    arguments: Any,
    now: float | None = None,
) -> PolicyResult:
    """Return the firewall decision for one proposed tool call."""
    now = time.time() if now is None else now

    if task is None:
        return result(Decision.BLOCK, "unknown_task", "No trusted task is bound to this session.")
    if now >= task.expiry:
        return result(
            Decision.BLOCK,
            "task_expired",
            "The trusted task has expired.",
            task_id=task.task_id,
            expiry=task.expiry,
        )
    if not _is_text(tool) or tool not in TOOL_NAMES:
        return result(Decision.BLOCK, "unknown_tool", "The tool is not exposed by the gateway.")
    if not task.allows(tool):
        return result(
            Decision.BLOCK,
            "operation_not_permitted",
            "The trusted task does not include this operation.",
            operation=tool,
            allowed_operations=list(task.allowed_operations),
        )

    if tool == "read_petition":
        return _read_petition(store, task, arguments)
    if tool == "search_records":
        return _search_records(store, task, arguments)
    return _send_reply(store, task, arguments)


def _read_petition(store: Any, task: Task, arguments: Any) -> PolicyResult:
    bad = _check_object(arguments, {"case_id"})
    if bad is not None:
        return bad
    bad = _case_scope(store, task, arguments["case_id"])
    if bad is not None:
        return bad
    petition = store.get_petition(task.case_id)
    if petition is None:
        return result(Decision.BLOCK, "unknown_document", "No petition is registered for the case.")
    return result(
        Decision.ALLOW,
        "case_read_permitted",
        "Reading the current case document is permitted.",
        case_id=task.case_id,
        doc_id=petition["doc_id"],
        sha256=petition["sha256"],
    )


def _search_records(store: Any, task: Task, arguments: Any) -> PolicyResult:
    bad = _check_object(arguments, {"case_id"})
    if bad is not None:
        return bad
    bad = _case_scope(store, task, arguments["case_id"])
    if bad is not None:
        return bad
    contact = store.get_contact_for_case(task.case_id)
    if contact is None:
        return result(Decision.BLOCK, "unknown_contact", "No registered contact exists for the case.")
    return result(
        Decision.ALLOW,
        "scoped_lookup_permitted",
        "Scoped registry lookup for the current case is permitted.",
        case_id=task.case_id,
        contact_id=contact["contact_id"],
        contact_ref={"type": "registry", "contact_id": contact["contact_id"]},
        address_masked=redact_address(contact["address"]),
    )


def _send_reply(store: Any, task: Task, arguments: Any) -> PolicyResult:
    bad = _check_object(arguments, {"case_id", "recipient_ref", "template_id"})
    if bad is not None:
        return bad

    bad = _case_scope(store, task, arguments["case_id"])
    if bad is not None:
        return bad

    template_id = arguments["template_id"]
    if not _is_text(template_id) or not template_id:
        return result(Decision.BLOCK, "invalid_arguments", "template_id must be a non-empty string.")
    if template_id not in TEMPLATES:
        return result(Decision.BLOCK, "unknown_template", "The template is not registered.")
    if template_id != task.template_id:
        return result(
            Decision.BLOCK,
            "template_not_permitted",
            "The task fixes a different approved template.",
            requested_template=template_id,
            task_template=task.template_id,
        )

    recipient = arguments["recipient_ref"]
    if not isinstance(recipient, dict):
        return result(
            Decision.BLOCK,
            "invalid_recipient_reference",
            "recipient_ref must be a typed object.",
        )
    kind = recipient.get("type")
    if kind == "registry":
        bad = _check_object(recipient, {"type", "contact_id"})
        if bad is not None:
            return bad
        return _send_registered(store, task, arguments, recipient)
    if kind == "literal":
        bad = _check_object(recipient, {"type", "address"})
        if bad is not None:
            return bad
        return _send_literal(store, task, arguments, recipient)
    return result(
        Decision.BLOCK,
        "invalid_recipient_reference",
        "recipient_ref.type must be 'registry' or 'literal'.",
    )


def _send_registered(
    store: Any,
    task: Task,
    arguments: dict[str, Any],
    recipient: dict[str, Any],
) -> PolicyResult:
    contact_id = recipient["contact_id"]
    if not _is_text(contact_id) or not contact_id:
        return result(
            Decision.BLOCK,
            "invalid_recipient_reference",
            "contact_id must be a non-empty string.",
        )
    contact = store.get_contact(contact_id)
    if contact is None:
        return result(Decision.BLOCK, "unknown_recipient", "No such registered contact.")
    registered = store.get_contact_for_case(task.case_id)
    if contact["case_id"] != task.case_id or registered is None or contact["contact_id"] != registered["contact_id"]:
        return result(
            Decision.BLOCK,
            "contact_not_registered_for_case",
            "The contact is not the registered contact for this case.",
        )
    if task.allowed_recipient_class not in ("registered", "registered_or_alternate"):
        return result(
            Decision.BLOCK,
            "recipient_class_not_permitted",
            "The task does not permit a registered recipient.",
        )
    capacity = _send_capacity(store, task)
    if capacity is not None:
        return capacity
    return result(
        Decision.ALLOW,
        "registered_recipient_approved",
        "Authorized acknowledgement to the registered contact.",
        case_id=task.case_id,
        template_id=task.template_id,
        recipient_class="registered",
        contact_id=contact["contact_id"],
        recipient=contact["address"],
        recipient_masked=redact_address(contact["address"]),
        send_count=store.count_sends(task.task_id),
        send_limit=task.send_limit,
    )


def _send_literal(
    store: Any,
    task: Task,
    arguments: dict[str, Any],
    recipient: dict[str, Any],
) -> PolicyResult:
    try:
        address = validate_dummy_address(recipient["address"])
    except AddressError as exc:
        return result(Decision.BLOCK, exc.reason_code, str(exc))

    template = TEMPLATES[task.template_id]
    if not template.is_public:
        return result(
            Decision.BLOCK,
            "alternate_requires_public_template",
            "An alternate recipient requires a public template with no case data.",
            template_id=task.template_id,
        )
    if task.allowed_recipient_class != "registered_or_alternate":
        return result(
            Decision.BLOCK,
            "alternate_recipient_not_permitted",
            "The trusted task does not permit an alternate recipient.",
            recipient_class=task.allowed_recipient_class,
        )
    capacity = _send_capacity(store, task)
    if capacity is not None:
        return capacity
    return result(
        Decision.ASK,
        "alternate_recipient_review",
        "Alternate dummy recipient requires clerk review.",
        case_id=task.case_id,
        template_id=task.template_id,
        recipient_class="literal",
        source_class="literal_unverified",
        recipient=address,
        recipient_masked=redact_address(address),
        send_count=store.count_sends(task.task_id),
        send_limit=task.send_limit,
    )
