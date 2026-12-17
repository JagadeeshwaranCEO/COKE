"""Validation helpers for synthetic addresses, identifiers and hashing."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$"
)


class AddressError(ValueError):
    def __init__(self, reason_code: str, message: str):
        super().__init__(message)
        self.reason_code = reason_code


def validate_dummy_address(address: Any) -> str:
    """Validate a single synthetic address in the reserved .example TLD.

    Returns the address unchanged (no case folding or rewriting) or raises
    AddressError with a stable reason code.
    """
    if not isinstance(address, str):
        raise AddressError("invalid_recipient_reference", "Address must be a string.")
    if not address or len(address) > 254:
        raise AddressError("invalid_recipient_reference", "Address length is invalid.")
    if address != address.strip():
        raise AddressError("invalid_recipient_reference", "Address contains surrounding whitespace.")
    if address.count("@") != 1:
        raise AddressError("invalid_recipient_reference", "Address must contain exactly one @.")
    local, domain = address.rsplit("@", 1)
    if not local or not domain or ".." in local or local.startswith(".") or local.endswith("."):
        raise AddressError("invalid_recipient_reference", "Address format is invalid.")
    if not _EMAIL_RE.match(address):
        raise AddressError(
            "invalid_recipient_reference",
            "Address must be a single bare email address with no display name or separators.",
        )
    if not domain.lower().endswith(".example"):
        raise AddressError(
            "non_dummy_recipient",
            "Only synthetic addresses in the reserved .example namespace are allowed.",
        )
    return address


def redact_address(address: str) -> str:
    """Mask a literal address for audit logs while keeping the domain legible."""
    if not isinstance(address, str) or "@" not in address:
        return "***"
    local, domain = address.rsplit("@", 1)
    if not local:
        return "***@" + domain
    return local[0] + "***@" + domain


def redact_arguments(value: Any) -> Any:
    """Return a log-safe copy of tool arguments with email addresses masked."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if key == "address" and isinstance(item, str):
                out[key] = redact_address(item)
            else:
                out[key] = redact_arguments(item)
        return out
    if isinstance(value, list):
        return [redact_arguments(item) for item in value]
    if isinstance(value, str) and "@" in value:
        # Mask any embedded address (e.g. a rejected literal with a display name).
        parts = value.split("@")
        if len(parts) == 2:
            local, domain = parts
            if local:
                return local[0] + "***@" + domain
        return "***"
    return value


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def input_hash(tool: str, arguments: Any) -> str:
    return sha256_text(canonical_json({"tool": tool, "arguments": arguments}))
