"""The outcome of a supported diagnosis without a playbook. The worker and the remediator both record it."""

from __future__ import annotations

from typing import Any

from incident_agent.storage.store import Store

NO_PLAYBOOK_REASON = "no playbook for this diagnosis"


def record_no_action(store: Store, investigation: dict[str, Any], actor: str) -> str:
    """Write the notification and the audit entry once, and return the outcome reason.

    The caller closes the investigation after this. An open one is tried again, so a process that
    stops before the close loses nothing, and the next try skips what is already written.
    """
    investigation_id = investigation["id"]
    ids = {"investigation_id": investigation_id, "service": investigation["service"]}
    sent = store.list_notifications(investigation_id)
    if not any(row["kind"] == "remediation_status" and row["body"].get("status") == "no_action" for row in sent):
        # First, because the lease of a worker fences this write and not the audit entry.
        body = {**ids, "status": "no_action", "reason": NO_PLAYBOOK_REASON}
        store.enqueue_notification(investigation_id, "remediation_status", body)
    if not any(row["event"] == "no_playbook" for row in store.list_audit(investigation_id)):
        detail = investigation.get("diagnosis_detail") or {}
        found = {"service": detail.get("service"), "cause_category": detail.get("cause_category")}
        if "namespace" in detail:
            found["namespace"] = detail["namespace"]
        store.audit(actor, "no_playbook", found, investigation_id)
    return NO_PLAYBOOK_REASON
