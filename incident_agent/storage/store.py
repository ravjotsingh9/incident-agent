"""Investigation store contract, the in-memory implementation, and the factory.

`Store` is the one contract. MemoryStore and PostgresStore implement it separately, and
tests compare both against it.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from copy import deepcopy
from pathlib import Path
from typing import Any, Iterable, Optional, Protocol

from incident_agent.shared.system import System, load_system
from incident_agent.storage.model import (
    ACTION_FIELDS,
    CLAIMED_ACTION_STATUSES,
    DEFAULT_LIMIT,
    DELIVERY_CLAIM_SECONDS,
    DELIVERY_MAX_ATTEMPTS,
    INVESTIGATION_FIELDS,
    LEASED_STATUSES,
    STOPPABLE_STATUSES,
    STOPPED_JOIN_SECONDS,
    STOPPED_REASON,
    TERMINAL_STATUSES,
    LeaseLost,
    budget_from_turns,
    check_fields,
    check_transition,
    clean,
    evidence_order,
    new_id,
    stopped_body,
)

LOG = logging.getLogger(__name__)


class Store(Protocol):
    """Operations shared by every store. Times are epoch seconds.

    Free text and JSON are stored with U+FFFD for each NUL and lone surrogate. Ids are never changed.
    """

    # Alerts and investigations
    def accept_alerts(self, alerts: list[dict[str, Any]], delay_seconds: float = 0.0) -> list[dict[str, Any]]: ...
    def alerts_for(self, investigation_id: str) -> list[dict[str, Any]]: ...
    def ensure_investigation(self, investigation_id: str, service: str = "unknown") -> dict[str, Any]: ...
    def get_investigation(self, investigation_id: str) -> Optional[dict[str, Any]]: ...
    def list_investigations(
        self,
        status: Optional[str] = None,
        open_only: bool = False,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> list[dict[str, Any]]: ...
    def update_investigation(
        self, investigation_id: str, lease_token: Optional[str] = None, **fields: Any
    ) -> dict[str, Any]: ...

    # Queue
    def claim(
        self,
        worker_id: str,
        lease_seconds: float = 30.0,
        skip_investigation_ids: Optional[set[str]] = None,
    ) -> Optional[dict[str, Any]]: ...
    def stop_investigation(self, investigation_id: str, actor: str) -> Optional[dict[str, Any]]: ...
    def heartbeat(self, investigation_id: str, lease_token: str, lease_seconds: float = 30.0) -> None: ...
    def complete_job(
        self, investigation_id: str, lease_token: Optional[str] = None, **fields: Any
    ) -> dict[str, Any]: ...
    def requeue_job(
        self, investigation_id: str, lease_token: Optional[str] = None, delay_seconds: float = 0.0
    ) -> None: ...

    # Evidence and model turns
    def add_evidence(
        self,
        investigation_id: str,
        tool_name: str,
        args: dict[str, Any],
        payload: Any,
        summary: str,
        handle: Optional[str] = None,
        lease_token: Optional[str] = None,
    ) -> dict[str, Any]: ...
    def get_evidence(self, investigation_id: str, handle: str) -> Optional[dict[str, Any]]: ...
    def list_evidence(self, investigation_id: str) -> list[dict[str, Any]]: ...
    def add_hypothesis(
        self,
        investigation_id: str,
        statement: str,
        status: str,
        evidence_ids: list[str],
        lease_token: Optional[str] = None,
    ) -> dict[str, Any]: ...
    def list_hypotheses(self, investigation_id: str) -> list[dict[str, Any]]: ...
    def add_llm_turn(
        self,
        investigation_id: str,
        role: str,
        provider: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cost: float,
        lease_token: Optional[str] = None,
    ) -> dict[str, Any]: ...
    def list_llm_turns(self, investigation_id: str) -> list[dict[str, Any]]: ...
    def budget(self, investigation_id: str) -> dict[str, Any]: ...

    # Service graph
    def get_dependencies(self, service: str) -> list[dict[str, Any]]: ...
    def get_dependents(self, service: str) -> list[str]: ...
    def get_notes(self, service: str) -> list[dict[str, Any]]: ...

    # Notifications
    def enqueue_notification(
        self, investigation_id: str, kind: str, body: dict[str, Any], lease_token: Optional[str] = None
    ) -> dict[str, Any]: ...
    def pending_notifications(self) -> list[dict[str, Any]]: ...
    def list_notifications(
        self, investigation_id: Optional[str] = None, limit: int = 50, before: Optional[int] = None
    ) -> list[dict[str, Any]]: ...
    def claim_deliveries(self, channels: Iterable[str], limit: int = 20) -> list[dict[str, Any]]: ...
    def finish_delivery(
        self, notification_id: str, channel: str, error: Optional[str] = None, retry_seconds: float = 0.0
    ) -> None: ...
    def list_deliveries(self, notification_id: str) -> list[dict[str, Any]]: ...

    # Audit and feedback
    def audit(
        self, actor: str, event: str, detail: dict[str, Any], investigation_id: Optional[str] = None
    ) -> dict[str, Any]: ...
    def list_audit(self, investigation_id: Optional[str] = None, limit: int = DEFAULT_LIMIT) -> list[dict[str, Any]]: ...
    def save_feedback(self, investigation_id: str, rating: str, actor: str) -> dict[str, Any]: ...
    def list_feedback(self, investigation_id: str) -> list[dict[str, Any]]: ...

    # Remediation
    def create_action(
        self, action: dict[str, Any], checks: list[dict[str, Any]], claim: Optional[tuple[str, float]] = None
    ) -> Optional[dict[str, Any]]:
        """Create the one action of an investigation, or return None when it already has one.

        A superseded action does not count. `claim` is as for `transition_action`.
        """

    def transition_action(
        self,
        action_id: str,
        expected: str,
        status: str,
        approval: Optional[dict[str, str]] = None,
        claim: Optional[tuple[str, float]] = None,
        close: Optional[tuple[str, dict[str, Any]]] = None,
        **fields: Any,
    ) -> Optional[dict[str, Any]]:
        """Move an action, or return None when it is not in the expected state.

        `claim` is an owner and a number of seconds. The same write takes or renews that owner's
        claim, and it changes nothing while another owner holds one. Without `claim`, the move
        ends any claim, so another owner can make the next decision.

        `close` is an outcome reason and the body of a `remediation_status` notification. The same write
        closes the investigation and queues that notification, so none of the three is ever stored alone.
        """

    def claim_action(self, action_id: str, owner: str, seconds: float) -> Optional[dict[str, Any]]:
        """Take or renew the claim of an unfinished action. None when another owner holds it."""

    def release_action(self, action_id: str, owner: str) -> None: ...
    def get_action(self, action_id: str) -> Optional[dict[str, Any]]: ...
    def list_actions(
        self,
        investigation_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = DEFAULT_LIMIT,
    ) -> list[dict[str, Any]]: ...
    def save_policy_checks(self, action_id: str, checks: list[dict[str, Any]], stage: str = "execution") -> None: ...
    def list_policy_checks(self, action_ids: list[str]) -> list[dict[str, Any]]: ...
    def get_approval(self, action_id: str) -> Optional[dict[str, Any]]: ...
    def list_approvals(self, action_ids: list[str]) -> list[dict[str, Any]]:
        """The latest approval of each action that has one, in action id order."""

    def last_action_at(self, service: str, exclude_action_id: Optional[str] = None) -> Optional[float]: ...

    def close(self) -> None: ...


def contract_operations() -> list[str]:
    return [name for name, value in vars(Store).items() if callable(value) and not name.startswith("_")]


class LeasedStore:
    """Adds one claim's lease token to every worker write, so a stale worker cannot write."""

    _FENCED = frozenset(
        {
            "update_investigation",
            "complete_job",
            "requeue_job",
            "add_evidence",
            "add_hypothesis",
            "add_llm_turn",
            "enqueue_notification",
        }
    )

    def __init__(self, store: Store, lease_token: str) -> None:
        self._store = store
        self.lease_token = lease_token

    def __getattr__(self, name: str) -> Any:
        operation = getattr(self._store, name)
        if name not in self._FENCED:
            return operation

        def fenced(*args: Any, **kwargs: Any) -> Any:
            kwargs.setdefault("lease_token", self.lease_token)
            return operation(*args, **kwargs)

        return fenced


class MemoryStore:
    """In-process store for tests, trials, and a service without DATABASE_URL."""

    def __init__(self, persist_path: Optional[Path] = None, system: Optional[System] = None) -> None:
        self.persist_path = Path(persist_path) if persist_path else None
        self._lock = threading.RLock()
        self.data: dict[str, Any] = self._seeded(system or load_system())
        if self.persist_path and self.persist_path.exists():
            self.data.update(json.loads(self.persist_path.read_text(encoding="utf-8")))

    @staticmethod
    def _seeded(system: System) -> dict[str, Any]:
        return {
            "alerts": {},
            "investigations": {},
            "queue_jobs": {},
            "evidence": {},
            "hypotheses": [],
            "llm_turns": [],
            "service_dependencies": [
                {"service": service, "depends_on": depends_on, "kind": kind}
                for service, depends_on, kind in system.dependencies
            ],
            "incident_notes": [dict(note) for note in system.notes],
            "remediation_actions": {},
            "action_claims": {},
            "policy_checks": [],
            "approvals": [],
            "diagnosis_feedback": [],
            "audit_log": [],
            "notification_outbox": {},
            "notification_deliveries": {},
            "sequence": 0,
        }

    def close(self) -> None:
        return None

    def _save(self) -> None:
        if self.persist_path is None:
            return
        self.persist_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.persist_path.with_name(self.persist_path.name + ".tmp")
        tmp.write_text(json.dumps(self.data, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.persist_path)

    def _investigation(self, investigation_id: str, lease_token: Optional[str] = None) -> dict[str, Any]:
        row = self.data["investigations"][investigation_id]
        if lease_token is not None and row.get("lease_token") != lease_token:
            raise LeaseLost(f"lease lost for {investigation_id}")
        return row

    @staticmethod
    def _new_investigation(investigation_id: str, correlation_key: str, service: str) -> dict[str, Any]:
        return {
            "id": investigation_id,
            "status": "queued",
            "correlation_key": correlation_key,
            "service": service,
            "opened_at": time.time(),
            "closed_at": None,
            "claimed_by": None,
            "lease_token": None,
            "lease_expires_at": None,
            "attempts": 0,
            "remediation_attempts": 0,
            "provider_attempts": 0,
            "token_used": 0,
            "cost_used": 0.0,
            "verdict": None,
            "provider_error": None,
            "diagnosis": None,
            "diagnosis_detail": None,
            "confidence": None,
            "confidence_facts": None,
            "cited_handles": [],
            "trace_context": None,
            "alert_state": "firing",
            "outcome_reason": None,
        }

    def accept_alerts(self, alerts: list[dict[str, Any]], delay_seconds: float = 0.0) -> list[dict[str, Any]]:
        with self._lock:
            json.dumps(alerts)  # Refuse a payload that cannot be stored, before any change.
            before = deepcopy(self.data)
            try:
                results = [self._accept(alert, delay_seconds) for alert in alerts]
                self._save()
                return results
            except Exception:
                self.data = before
                raise

    def _resolve(self, alert: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Mark one alert. Its investigation is resolved when none of its alerts still fires."""
        rows = [
            row
            for row in self.data["alerts"].values()
            if row["alert_id"] == alert["alert_id"] or row["fingerprint"] == alert.get("fingerprint")
        ]
        for row in rows:
            row["resolved_at"] = row.get("resolved_at") or time.time()
        opened = [self.data["investigations"][row["investigation_id"]] for row in rows]
        current = next((item for item in opened if item["closed_at"] is None), None)
        if current is None:
            return None
        if all(item.get("resolved_at") for item in self.alerts_for(current["id"])):
            current["alert_state"] = "resolved"
        self.audit("alertmanager", "alert_resolved", {"alert_id": alert["alert_id"]}, current["id"])
        return deepcopy(current)

    def _stopped_for(self, key: str) -> Optional[dict[str, Any]]:
        """A recently stopped investigation whose fault still fires. Its later alerts join it."""
        for row in self.data["investigations"].values():
            if row["correlation_key"] != key or row["outcome_reason"] != STOPPED_REASON or row["closed_at"] is None:
                continue
            recent = time.time() - row["closed_at"] < STOPPED_JOIN_SECONDS
            if recent and any(not item.get("resolved_at") for item in self.alerts_for(row["id"])):
                return row
        return None

    def _accept(self, alert: dict[str, Any], delay_seconds: float) -> dict[str, Any]:
        key = alert["correlation_key"]
        if alert.get("resolved"):
            return {"duplicate": False, "resolved": True, "investigation": self._resolve(alert)}
        current = next(
            (
                row
                for row in self.data["investigations"].values()
                if row["correlation_key"] == key and row["closed_at"] is None
            ),
            None,
        )
        existing = self.data["alerts"].get(alert["alert_id"])
        if existing:
            investigation = self.data["investigations"][existing["investigation_id"]]
            return {"duplicate": True, "resolved": False, "investigation": deepcopy(investigation)}
        current = current or self._stopped_for(key)
        if current is None:
            current = self._new_investigation(new_id("inv"), key, alert["service"])
            self.data["investigations"][current["id"]] = current
            self.data["queue_jobs"][current["id"]] = {
                "investigation_id": current["id"],
                "available_at": time.time() + delay_seconds,
                "locked_at": None,
                "locked_by": None,
            }
        current["alert_state"] = "firing"
        self.data["alerts"][alert["alert_id"]] = {
            "alert_id": alert["alert_id"],
            "fingerprint": alert.get("fingerprint"),
            "service": alert["service"],
            "alert_name": alert.get("alert_name"),
            "payload": clean(alert.get("payload") or {}),
            "investigation_id": current["id"],
            "received_at": time.time(),
            "resolved_at": None,
        }
        return {"duplicate": False, "resolved": False, "investigation": deepcopy(current)}

    def alerts_for(self, investigation_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [
                deepcopy(row)
                for row in self.data["alerts"].values()
                if row["investigation_id"] == investigation_id
            ]

    def ensure_investigation(self, investigation_id: str, service: str = "unknown") -> dict[str, Any]:
        with self._lock:
            if investigation_id not in self.data["investigations"]:
                row = self._new_investigation(investigation_id, investigation_id, service)
                self.data["investigations"][investigation_id] = row
                self._save()
            return deepcopy(self.data["investigations"][investigation_id])

    def get_investigation(self, investigation_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            return deepcopy(self.data["investigations"].get(investigation_id))

    def list_investigations(
        self,
        status: Optional[str] = None,
        open_only: bool = False,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = [
                row
                for row in self.data["investigations"].values()
                if (status is None or row["status"] == status) and not (open_only and row["closed_at"])
            ]
            rows.sort(key=lambda row: row["opened_at"], reverse=True)
            return deepcopy(rows[offset : offset + limit])

    def _apply_fields(self, row: dict[str, Any], fields: dict[str, Any]) -> None:
        check_fields(fields, INVESTIGATION_FIELDS)
        row.update(clean(fields))
        if fields.get("status") in TERMINAL_STATUSES:
            row["closed_at"] = row["closed_at"] or time.time()

    def update_investigation(
        self, investigation_id: str, lease_token: Optional[str] = None, **fields: Any
    ) -> dict[str, Any]:
        with self._lock:
            row = self._investigation(investigation_id, lease_token)
            self._apply_fields(row, fields)
            self._save()
            return deepcopy(row)

    def claim(
        self,
        worker_id: str,
        lease_seconds: float = 30.0,
        skip_investigation_ids: Optional[set[str]] = None,
    ) -> Optional[dict[str, Any]]:
        skipped = skip_investigation_ids or set()
        with self._lock:
            now = time.time()
            for job in sorted(self.data["queue_jobs"].values(), key=lambda item: item["available_at"]):
                row = self.data["investigations"][job["investigation_id"]]
                if row["id"] in skipped or row["closed_at"] is not None:
                    continue
                waiting = row["status"] == "queued" and job["locked_at"] is None and job["available_at"] <= now
                expired = (
                    row["status"] in LEASED_STATUSES
                    and row["lease_expires_at"] is not None
                    and row["lease_expires_at"] < now
                )
                if not waiting and not expired:
                    continue
                job.update(locked_at=now, locked_by=worker_id)
                if row["status"] != "diagnosed":
                    # A stored diagnosis resumes at the handoff and is not a new attempt.
                    row["status"] = "claimed"
                    row["attempts"] += 1
                row.update(claimed_by=worker_id, lease_token=uuid.uuid4().hex, lease_expires_at=now + lease_seconds)
                self._save()
                return deepcopy(row)
            return None

    def stop_investigation(self, investigation_id: str, actor: str) -> Optional[dict[str, Any]]:
        """End open work and release its lease, so its worker can write nothing more."""
        with self._lock:
            row = self._investigation(investigation_id, None)
            if row["closed_at"] is not None or row["status"] not in STOPPABLE_STATUSES:
                return None
            self.audit(actor, "investigation_stopped", {"status": row["status"]}, investigation_id)
            self.enqueue_notification(investigation_id, "diagnosis", stopped_body(row))
            return self.complete_job(investigation_id, status="unresolved", outcome_reason=STOPPED_REASON)

    def heartbeat(self, investigation_id: str, lease_token: str, lease_seconds: float = 30.0) -> None:
        with self._lock:
            row = self._investigation(investigation_id, lease_token)
            row["lease_expires_at"] = time.time() + lease_seconds
            self._save()

    @staticmethod
    def _release(row: dict[str, Any]) -> None:
        row.update(claimed_by=None, lease_token=None, lease_expires_at=None)

    def complete_job(
        self, investigation_id: str, lease_token: Optional[str] = None, **fields: Any
    ) -> dict[str, Any]:
        with self._lock:
            row = self._investigation(investigation_id, lease_token)
            self._apply_fields(row, fields)
            self._release(row)
            job = self.data["queue_jobs"].get(investigation_id)
            if job:
                job["locked_at"] = job["locked_at"] or time.time()
            self._save()
            return deepcopy(row)

    def requeue_job(
        self, investigation_id: str, lease_token: Optional[str] = None, delay_seconds: float = 0.0
    ) -> None:
        with self._lock:
            row = self._investigation(investigation_id, lease_token)
            row["status"] = "queued"
            self._release(row)
            job = self.data["queue_jobs"].get(investigation_id)
            if job:
                job.update(locked_at=None, locked_by=None, available_at=time.time() + delay_seconds)
            self._save()

    def add_evidence(
        self,
        investigation_id: str,
        tool_name: str,
        args: dict[str, Any],
        payload: Any,
        summary: str,
        handle: Optional[str] = None,
        lease_token: Optional[str] = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._investigation(investigation_id, lease_token)
            if not handle:
                taken = [evidence_order(row["id"])[0] for row in self.list_evidence(investigation_id)]
                handle = f"ev-{max([0, *(number for number in taken if number < 10**9)]) + 1}"
            row = {
                "id": handle,
                "investigation_id": investigation_id,
                "tool_name": tool_name,
                "args": clean(args),
                "payload": clean(payload),
                "summary": clean(summary),
                "observed_at": time.time(),
            }
            self.data["evidence"][f"{investigation_id}:{handle}"] = row
            self._save()
            return deepcopy(row)

    def get_evidence(self, investigation_id: str, handle: str) -> Optional[dict[str, Any]]:
        with self._lock:
            return deepcopy(self.data["evidence"].get(f"{investigation_id}:{handle}"))

    def list_evidence(self, investigation_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = [row for row in self.data["evidence"].values() if row["investigation_id"] == investigation_id]
            return deepcopy(sorted(rows, key=lambda row: evidence_order(row["id"])))

    def add_hypothesis(
        self,
        investigation_id: str,
        statement: str,
        status: str,
        evidence_ids: list[str],
        lease_token: Optional[str] = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._investigation(investigation_id, lease_token)
            row = {
                "id": new_id("hyp"),
                "investigation_id": investigation_id,
                "statement": clean(statement),
                "status": status,
                "evidence_ids": list(evidence_ids),
            }
            self.data["hypotheses"].append(row)
            self._save()
            return deepcopy(row)

    def list_hypotheses(self, investigation_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return deepcopy([row for row in self.data["hypotheses"] if row["investigation_id"] == investigation_id])

    def add_llm_turn(
        self,
        investigation_id: str,
        role: str,
        provider: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cost: float,
        lease_token: Optional[str] = None,
    ) -> dict[str, Any]:
        with self._lock:
            investigation = self._investigation(investigation_id, lease_token)
            row = {
                "id": new_id("turn"),
                "investigation_id": investigation_id,
                "role": role,
                "provider": provider,
                "model": model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cost": cost,
                "started_at": time.time(),
            }
            self.data["llm_turns"].append(row)
            investigation["token_used"] += input_tokens + output_tokens
            investigation["cost_used"] += cost
            self._save()
            return deepcopy(row)

    def list_llm_turns(self, investigation_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return deepcopy([row for row in self.data["llm_turns"] if row["investigation_id"] == investigation_id])

    def budget(self, investigation_id: str) -> dict[str, Any]:
        return budget_from_turns(investigation_id, self.list_llm_turns(investigation_id))

    def get_dependencies(self, service: str) -> list[dict[str, Any]]:
        with self._lock:
            return deepcopy([row for row in self.data["service_dependencies"] if row["service"] == service])

    def get_dependents(self, service: str) -> list[str]:
        with self._lock:
            return sorted(row["service"] for row in self.data["service_dependencies"] if row["depends_on"] == service)

    def get_notes(self, service: str) -> list[dict[str, Any]]:
        with self._lock:
            return deepcopy([row for row in self.data["incident_notes"] if row["service"] == service])

    def _next_sequence(self) -> int:
        self.data["sequence"] += 1
        return self.data["sequence"]

    def _queue_notification(self, investigation_id: str, kind: str, body: dict[str, Any]) -> dict[str, Any]:
        """Add the row. The caller holds the lock and saves."""
        row = {
            "id": new_id("ntf"),
            "seq": self._next_sequence(),
            "investigation_id": investigation_id,
            "kind": kind,
            "body": clean(body),
            "created_at": time.time(),
            "delivered_at": None,
        }
        self.data["notification_outbox"][row["id"]] = row
        return row

    def enqueue_notification(
        self, investigation_id: str, kind: str, body: dict[str, Any], lease_token: Optional[str] = None
    ) -> dict[str, Any]:
        with self._lock:
            if lease_token is not None:
                self._investigation(investigation_id, lease_token)
            row = self._queue_notification(investigation_id, kind, body)
            self._save()
            return deepcopy(row)

    def pending_notifications(self) -> list[dict[str, Any]]:
        with self._lock:
            return deepcopy([row for row in self.data["notification_outbox"].values() if row["delivered_at"] is None])

    def list_notifications(
        self, investigation_id: Optional[str] = None, limit: int = 50, before: Optional[int] = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = [
                row
                for row in self.data["notification_outbox"].values()
                if (investigation_id is None or row["investigation_id"] == investigation_id)
                and (before is None or row["seq"] < before)
            ]
            rows.sort(key=lambda row: row["seq"], reverse=True)
            return deepcopy(rows[:limit])

    def claim_deliveries(self, channels: Iterable[str], limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            now = time.time()
            claimed: list[dict[str, Any]] = []
            for note in sorted(self.data["notification_outbox"].values(), key=lambda row: row["seq"]):
                if note["delivered_at"] is not None:
                    continue
                for channel in channels:
                    if len(claimed) >= limit:
                        break
                    row = self.data["notification_deliveries"].setdefault(
                        f"{note['id']}:{channel}",
                        {
                            "notification_id": note["id"],
                            "channel": channel,
                            "status": "pending",
                            "attempts": 0,
                            "next_attempt_at": 0.0,
                            "last_error": None,
                        },
                    )
                    if row["status"] != "pending" or row["next_attempt_at"] > now:
                        continue
                    row["attempts"] += 1
                    # The claim expires, so a deliverer that dies does not lose the row.
                    row["next_attempt_at"] = now + DELIVERY_CLAIM_SECONDS
                    claimed.append({**deepcopy(note), "channel": channel, "attempts": row["attempts"]})
            self._save()
            return claimed

    def finish_delivery(
        self, notification_id: str, channel: str, error: Optional[str] = None, retry_seconds: float = 0.0
    ) -> None:
        with self._lock:
            row = self.data["notification_deliveries"][f"{notification_id}:{channel}"]
            row["last_error"] = error
            if error is None:
                row["status"] = "delivered"
            elif row["attempts"] >= DELIVERY_MAX_ATTEMPTS:
                row["status"] = "failed"
            else:
                row["next_attempt_at"] = time.time() + retry_seconds
            siblings = self.list_deliveries(notification_id)
            if all(item["status"] != "pending" for item in siblings):
                self.data["notification_outbox"][notification_id]["delivered_at"] = time.time()
            self._save()

    def list_deliveries(self, notification_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return deepcopy(
                [
                    row
                    for row in self.data["notification_deliveries"].values()
                    if row["notification_id"] == notification_id
                ]
            )

    def audit(
        self, actor: str, event: str, detail: dict[str, Any], investigation_id: Optional[str] = None
    ) -> dict[str, Any]:
        with self._lock:
            row = {
                "id": new_id("aud"),
                "at": time.time(),
                "actor": actor,
                "investigation_id": investigation_id,
                "event": event,
                "detail": clean(detail),
            }
            self.data["audit_log"].append(row)
            self._save()
            return deepcopy(row)

    def list_audit(self, investigation_id: Optional[str] = None, limit: int = DEFAULT_LIMIT) -> list[dict[str, Any]]:
        with self._lock:
            rows = [
                row
                for row in self.data["audit_log"]
                if investigation_id is None or row["investigation_id"] == investigation_id
            ]
            return deepcopy(rows[-limit:])

    def save_feedback(self, investigation_id: str, rating: str, actor: str) -> dict[str, Any]:
        with self._lock:
            self._investigation(investigation_id)
            row = {
                "id": new_id("fb"),
                "investigation_id": investigation_id,
                "rating": rating,
                "actor": actor,
                "created_at": time.time(),
            }
            self.data["diagnosis_feedback"].append(row)
            self._save()
            return deepcopy(row)

    def list_feedback(self, investigation_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return deepcopy(
                [row for row in self.data["diagnosis_feedback"] if row["investigation_id"] == investigation_id]
            )

    def create_action(
        self, action: dict[str, Any], checks: list[dict[str, Any]], claim: Optional[tuple[str, float]] = None
    ) -> Optional[dict[str, Any]]:
        with self._lock:
            if any(
                row["investigation_id"] == action["investigation_id"] and not row.get("superseded")
                for row in self.data["remediation_actions"].values()
            ):
                return None
            row = {
                "id": action["id"],
                "investigation_id": action["investigation_id"],
                "mode": action["mode"],
                "action": action["action"],
                "service": action["service"],
                "status": "requested",
                "reason": None,
                "health_result": None,
                "prior_values": None,
                "requested_at": time.time(),
                "executed_at": None,
                "superseded": False,
            }
            self.data["remediation_actions"][row["id"]] = row
            if claim:
                self._take_claim(row["id"], *claim)
            self.save_policy_checks(row["id"], checks, stage="request")
            return deepcopy(row)

    def transition_action(
        self,
        action_id: str,
        expected: str,
        status: str,
        approval: Optional[dict[str, str]] = None,
        claim: Optional[tuple[str, float]] = None,
        close: Optional[tuple[str, dict[str, Any]]] = None,
        **fields: Any,
    ) -> Optional[dict[str, Any]]:
        check_transition(expected, status)
        check_fields(fields, ACTION_FIELDS)
        if close:
            json.dumps(close[1])  # Refuse a body that cannot be stored, before any change.
        with self._lock:
            row = self.data["remediation_actions"].get(action_id)
            if row is None or row["status"] != expected:
                return None
            if claim and not self._take_claim(action_id, *claim):
                return None
            if not claim:
                self.data["action_claims"].pop(action_id, None)
            row["status"] = status
            row.update(clean(fields))
            if approval:
                self.data["approvals"].append(
                    {
                        "id": new_id("apr"),
                        "action_id": action_id,
                        "actor": approval["actor"],
                        "decision": approval["decision"],
                        "decided_at": time.time(),
                    }
                )
            if close:
                reason, body = close
                self._apply_fields(
                    self._investigation(row["investigation_id"]), {"status": "closed", "outcome_reason": reason}
                )
                self._queue_notification(row["investigation_id"], "remediation_status", body)
            self._save()
            return deepcopy(row)

    def _take_claim(self, action_id: str, owner: str, seconds: float) -> bool:
        claims, now = self.data["action_claims"], time.time()
        held = claims.get(action_id)
        if held and held["owner"] != owner and held["expires_at"] >= now:
            return False
        claims[action_id] = {"owner": owner, "expires_at": now + seconds}
        return True

    def claim_action(self, action_id: str, owner: str, seconds: float) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self.data["remediation_actions"].get(action_id)
            if row is None or row["status"] not in CLAIMED_ACTION_STATUSES:
                return None
            if not self._take_claim(action_id, owner, seconds):
                return None
            self._save()
            return deepcopy(row)

    def release_action(self, action_id: str, owner: str) -> None:
        with self._lock:
            held = self.data["action_claims"].get(action_id)
            if held and held["owner"] == owner:
                del self.data["action_claims"][action_id]
                self._save()

    def get_action(self, action_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            return deepcopy(self.data["remediation_actions"].get(action_id))

    def list_actions(
        self,
        investigation_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = DEFAULT_LIMIT,
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = [
                row
                for row in self.data["remediation_actions"].values()
                if (investigation_id is None or row["investigation_id"] == investigation_id)
                and (status is None or row["status"] == status)
            ]
            rows.sort(key=lambda row: row["requested_at"], reverse=True)
            return deepcopy(rows[:limit])

    def save_policy_checks(self, action_id: str, checks: list[dict[str, Any]], stage: str = "execution") -> None:
        with self._lock:
            for position, check in enumerate(checks):
                self.data["policy_checks"].append(
                    {
                        "id": new_id("chk"),
                        "action_id": action_id,
                        "stage": stage,
                        "position": position,
                        "check_name": check["check_name"],
                        "passed": check.get("passed"),
                        "reason": check["reason"],
                    }
                )
            self._save()

    def list_policy_checks(self, action_ids: list[str]) -> list[dict[str, Any]]:
        with self._lock:
            return deepcopy([row for row in self.data["policy_checks"] if row["action_id"] in set(action_ids)])

    def get_approval(self, action_id: str) -> Optional[dict[str, Any]]:
        rows = self.list_approvals([action_id])
        return rows[0] if rows else None

    def list_approvals(self, action_ids: list[str]) -> list[dict[str, Any]]:
        with self._lock:
            latest = {row["action_id"]: row for row in self.data["approvals"] if row["action_id"] in set(action_ids)}
            return deepcopy([latest[action_id] for action_id in sorted(latest)])

    def last_action_at(self, service: str, exclude_action_id: Optional[str] = None) -> Optional[float]:
        with self._lock:
            stamps = [
                row["executed_at"]
                for row in self.data["remediation_actions"].values()
                if row["service"] == service and row["executed_at"] and row["id"] != exclude_action_id
            ]
            return max(stamps) if stamps else None


def build_store(
    dsn: Optional[str] = None, persist_path: Optional[str | Path] = None, system: Optional[System] = None
) -> Store:
    """Postgres with `dsn`, where `migrate` seeds the service graph. Otherwise memory, which `system` seeds.

    The memory store is logged as a warning, because other processes do not see its data.
    """
    if dsn:
        from incident_agent.storage.postgres_store import PostgresStore

        return PostgresStore(dsn)
    store = MemoryStore(persist_path=Path(persist_path) if persist_path else None, system=system)
    file = f" A process reads {persist_path} only when it starts, and each write replaces the whole file." if persist_path else ""
    LOG.warning(
        "the store is in the memory of this process, so no other running process sees its data.%s "
        "To let services work together, set DATABASE_URL of each one to the same Postgres database", file,
    )
    return store
