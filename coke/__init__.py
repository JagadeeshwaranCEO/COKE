"""COKE: a local policy firewall for a dummy grievance-desk agent.

All data in this package is synthetic. Addresses use the reserved ``.example``
TLD and messages are written to a local SQLite outbox; nothing is ever sent.
"""

from .config import APPROVAL_TTL_SECONDS, MAX_TOOL_CALLS, POLICY_VERSION, TOOL_NAMES

__all__ = [
    "APPROVAL_TTL_SECONDS",
    "MAX_TOOL_CALLS",
    "POLICY_VERSION",
    "TOOL_NAMES",
]

__version__ = "0.1.0"
