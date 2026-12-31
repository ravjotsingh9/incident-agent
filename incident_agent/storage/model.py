"""Rules shared by every store: statuses, transitions, writable fields, errors, and pure helpers.

This module imports nothing from the package, so each storage module can import it.
"""

from __future__ import annotations

import re
import uuid
from copy import deepcopy
from pathlib import Path
from typing import Any

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"

# An investigation is open until closed_at is set. Setting one of these statuses closes it.
TERMINAL_STATUSES = frozenset({"closed", "unresolved", "no_fault", "budget_stopped"})
# A worker holds a lease in these states. An expired lease makes the work claimable again.
LEASED_STATUSES = frozenset(
    {"claimed", "assessing", "investigating", "verifying", "diagnosed", "provider_failed"}
)

# An operator can stop these. Later states belong to the remediator, which has Approve and Deny.
STOPPABLE_STATUSES = LEASED_STATUSES | {"queued"}
STOPPED_REASON = "stopped by the operator"
# How long a stopped investigation keeps taking the later alerts of a fault that still fires.
STOPPED_JOIN_SECONDS = 600.0

# The only transitions an action may make. A transition is applied conditionally on the
# expected status, so two concurrent decisions cannot both win.
ACTION_TRANSITIONS: dict[str, frozenset[str]] = {
    "requested": frozenset({"planned", "blocked", "awaiting_approval", "executing"}),
    "awaiting_approval": frozenset({"executing", "denied", "blocked"}),
    # To itself: just before the driver is called. To blocked: a remediator stopped before any change was recorded.
    "executing": frozenset({"executing", "verifying_health", "blocked"}),
    # To itself: a follow-up adds its prior values while the action stays open.
    "verifying_health": frozenset({"verifying_health", "succeeded", "rolled_back", "rollback_failed"}),
}
# An action in one of these states belongs to the remediator that claimed it.
CLAIMED_ACTION_STATUSES = frozenset({"executing", "verifying_health"})
TERMINAL_ACTION_STATUSES = frozenset(
    {"planned", "blocked", "denied", "succeeded", "rolled_back", "rollback_failed"}
)

INVESTIGATION_FIELDS = frozenset(
    {
        "status",
        "verdict",
        "provider_error",
        "diagnosis",
        "diagnosis_detail",
        "confidence",
        "confidence_facts",
        "cited_handles",
        "trace_context",
        "alert_state",
        "outcome_reason",
        "remediation_attempts",
        "provider_attempts",
    }
)
ACTION_FIELDS = frozenset({"health_result", "executed_at", "prior_values", "reason", "superseded"})

DELIVERY_CLAIM_SECONDS = 30.0
DELIVERY_MAX_ATTEMPTS = 50
DEFAULT_LIMIT = 100

# Postgres refuses these in text and in jsonb.
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


class LeaseLost(PermissionError):
    """The caller's lease expired and another worker owns the investigation."""


class StoreUnavailable(RuntimeError):
    """The store cannot be reached or is not migrated."""


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def clean_text(text: str) -> str:
    """The text with U+FFFD for each NUL and each lone surrogate. Other text is unchanged."""
    if not _UNSTORABLE.search(text):
        return text
    # UTF-16 joins a pair of surrogates into its character, as JSON does, and replaces a lone one.
    joined = text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return joined.replace("\x00", "\ufffd")


def clean(value: Any) -> Any:
    """A deep copy whose text, at every level, can be stored. No dictionary entry is lost."""
    if isinstance(value, str):
        return clean_text(value)
    if isinstance(value, list):
        return [clean(item) for item in value]
    if isinstance(value, tuple):
        return tuple(clean(item) for item in value)
    if not isinstance(value, dict):
        return deepcopy(value)
    copy: dict[Any, Any] = {}
    taken: dict[Any, int] = {}
    for key, item in value.items():
        name = base = clean(key)
        # Two keys can become the same text. The changed one gets a number, which is never tried twice,
        # so many equal names take linear time and space.
        while name != key and (name in value or name in copy):
            taken[base] = taken.get(base, 0) + 1
            name = f"{base}\ufffd{taken[base]}"
        copy[name] = clean(item)
    return copy


def evidence_order(handle: str) -> tuple[int, str]:
    suffix = str(handle).rsplit("-", 1)[-1]
    return (int(suffix), str(handle)) if suffix.isdigit() else (10**9, str(handle))


def stopped_body(row: dict[str, Any]) -> dict[str, Any]:
    ids = {"investigation_id": row["id"], "service": row["service"]}
    return {**ids, "status": "unresolved", "reason": STOPPED_REASON}


def check_fields(fields: dict[str, Any], allowed: frozenset[str]) -> None:
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"unknown fields: {', '.join(sorted(unknown))}")
    prior = fields.get("prior_values")
    if clean(prior) != prior:
        # A rollback restores these, so a changed value must not be stored.
        raise ValueError("prior_values contains a character that cannot be stored")


def check_transition(expected: str, status: str) -> None:
    if status not in ACTION_TRANSITIONS.get(expected, frozenset()):
        raise ValueError(f"action cannot move from {expected} to {status}")


def budget_from_turns(investigation_id: str, turns: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "investigation_id": investigation_id,
        "turns": turns,
        "input_tokens": sum(row["input_tokens"] for row in turns),
        "output_tokens": sum(row["output_tokens"] for row in turns),
        "cost": sum(row["cost"] for row in turns),
    }


def migration_files() -> list[tuple[int, Path]]:
    return [(int(path.name.split("_", 1)[0]), path) for path in sorted(MIGRATIONS_DIR.glob("*.sql"))]


def expected_version() -> int:
    return migration_files()[-1][0]
