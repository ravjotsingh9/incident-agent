"""Reads that the investigation API and the console share."""

from __future__ import annotations

from typing import Any, Optional

from incident_agent.shared.config import cost_cap_state
from incident_agent.storage.store import Store

PRIVATE_FIELDS = frozenset({"lease_token", "trace_context"})


def public_investigation(row: dict[str, Any]) -> dict[str, Any]:
    """A copy without the fields that only the services use."""
    return {key: value for key, value in row.items() if key not in PRIVATE_FIELDS}


def investigation_detail(store: Store, investigation_id: str) -> Optional[dict[str, Any]]:
    """Everything an operator can read about one investigation."""
    investigation = store.get_investigation(investigation_id)
    if investigation is None:
        return None
    actions = store.list_actions(investigation_id)
    return {
        "investigation": public_investigation(investigation),
        "alerts": store.alerts_for(investigation_id),
        "evidence": store.list_evidence(investigation_id),
        "turns": store.list_llm_turns(investigation_id),
        "hypotheses": store.list_hypotheses(investigation_id),
        "budget": {**store.budget(investigation_id), **cost_cap_state()},
        "actions": actions,
        "policy_checks": store.list_policy_checks([action["id"] for action in actions]),
        "notifications": store.list_notifications(investigation_id),
        "audit": store.list_audit(investigation_id),
        "feedback": store.list_feedback(investigation_id),
    }
