"""A false alarm: "no fault found" needs a cleared alert, sources that answered, and a verifier that read them."""

from __future__ import annotations

import json
from typing import Any

import pytest

from incident_agent.investigation import worker
from incident_agent.investigation.diagnosis import claims_no_fault, unread_checks
from incident_agent.investigation.investigation import NO_FAULT_OFFER, InvestigationRuntime
from incident_agent.tools.kubernetes.environment import KUBERNETES
from incident_agent.storage.store import MemoryStore
from tests.helpers import Script, alert, diagnosis, models, text, together, tool

NOTHING_WRONG = {
    "service": "none",
    "symptom": "none, the alert cleared",
    "cause_category": "unknown",
    "diagnosis": "Nothing is wrong. Metrics, logs, and recent changes are normal (ev-1, ev-2, ev-3).",
}
READ_ALL = together(*(tool("get_evidence", handle=f"ev-{n}") for n in (1, 2, 3)))


def resolved(**extra: Any) -> dict[str, Any]:
    return {**alert(**extra), "resolved": True}


def investigate(store: Any, monkeypatch: pytest.MonkeyPatch, **roles: Any) -> tuple[dict[str, Any], Script]:
    lead = Script(text("I have enough evidence."), diagnosis(**NOTHING_WRONG))
    roles = {"lead": lead, "verifier": Script(READ_ALL, text("supported")), **roles}
    monkeypatch.setattr(worker, "offline_models", lambda task, system: models(**roles))
    row = worker.process_one(store)
    assert row is not None
    return row, roles["lead"]


def test_a_false_alarm_ends_as_no_fault_and_never_reaches_remediation(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    store.accept_alerts([alert()])
    store.accept_alerts([resolved()])
    row, lead = investigate(store, monkeypatch)
    assert (row["status"], row["verdict"], row["outcome_reason"]) == ("no_fault", "supported", None)
    assert row["closed_at"] and store.list_investigations(status="remediation_pending") == []
    assert store.list_notifications(row["id"])[0]["body"]["status"] == "no_fault"
    assert NO_FAULT_OFFER in json.dumps(lead.requests[-1]["messages"], ensure_ascii=False).replace('\\"', '"')
    # The next alert is a new incident.
    again = store.accept_alerts([alert("A-2")])[0]["investigation"]
    assert again["id"] != row["id"]


def test_an_alert_that_still_fires_is_not_a_false_alarm(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    store.accept_alerts([alert()])
    row, lead = investigate(store, monkeypatch)
    assert row["status"] == "unresolved" and "still fires" in row["outcome_reason"]
    assert "The alert has cleared" not in json.dumps(lead.requests)


def test_an_alert_that_fires_again_during_the_investigation(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    store.accept_alerts([alert()])
    store.accept_alerts([resolved()])

    def fires_again(_: Any) -> dict[str, Any]:
        store.accept_alerts([alert("A-2")])
        return text("supported")

    row, _ = investigate(store, monkeypatch, verifier=Script(READ_ALL, fires_again))
    assert row["status"] == "unresolved" and "still fires" in row["outcome_reason"]


@pytest.mark.parametrize("verdict", ["contradicted", "unresolved"])
def test_a_fault_that_only_looks_healthy(store: Any, monkeypatch: pytest.MonkeyPatch, verdict: str) -> None:
    store.accept_alerts([alert()])
    store.accept_alerts([resolved()])
    verifier = Script(READ_ALL, text(verdict), READ_ALL, text(verdict))
    row, _ = investigate(store, monkeypatch, verifier=verifier)
    assert (row["status"], row["verdict"]) == ("unresolved", verdict)
    assert "claims that nothing is wrong" in verifier.requests[0]["messages"][0]["content"]


def test_every_check_must_be_read_by_the_verifier(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    store.accept_alerts([alert()])
    store.accept_alerts([resolved()])
    lead = Script(text("Enough."), diagnosis(**{**NOTHING_WRONG, "diagnosis": "Nothing is wrong. Metrics are normal (ev-1)."}))
    row, _ = investigate(store, monkeypatch, lead=lead, verifier=Script(tool("get_evidence", handle="ev-1"), text("supported")))
    assert row["status"] == "unresolved" and "did not confirm search_logs, get_recent_changes" in row["outcome_reason"]


def test_a_source_that_is_down_rules_out_the_answer() -> None:
    store = MemoryStore()
    opened = store.accept_alerts([alert()])[0]["investigation"]
    store.accept_alerts([resolved()])
    lead = Script(text("I have enough evidence."), diagnosis(**NOTHING_WRONG))
    runtime = InvestigationRuntime(
        worker.task_for(store, opened), llm=models(lead=lead, verifier=Script(READ_ALL, text("supported"))), store=store,
        investigation_id=opened["id"], replay=False, offline=True, fail_sources={"exceptions"},
    )
    runtime.run()
    row = store.get_investigation(opened["id"])
    assert row["status"] == "unresolved" and "exceptions" in row["outcome_reason"]
    assert "The alert has cleared" not in json.dumps(lead.requests)


@pytest.mark.parametrize(
    "row",
    [
        {"args": {"service": "records"}, "payload": {}},
        {"args": {"service": "catalog", "query": "x"}, "payload": {}},
        {"args": {"service": "catalog"}, "payload": {"degraded": True}},
        {"args": {"service": "catalog"}, "payload": {"error": "query rejected"}},
    ],
)
def test_an_incomplete_lookup_is_no_proof(row: dict[str, Any]) -> None:
    evidence = [{"id": "ev-1", "tool_name": "search_logs", **row}]
    assert unread_checks(["search_logs"], {"ev-1"}, evidence, "catalog") == ["search_logs"]
    evidence[0].update(args={"service": "catalog"}, payload={"records": []})
    assert unread_checks(["search_logs"], {"ev-1"}, evidence, "catalog") == []


def test_an_unknown_object_is_not_a_claim_that_nothing_is_wrong() -> None:
    assert claims_no_fault({"service": "none"}) and claims_no_fault({"service": "service/none"})
    assert not any(claims_no_fault({"service": name}) for name in ("unknown", "n/a", "deployment/unknown", "catalog"))


def test_the_kubernetes_environment_does_not_claim_a_fault() -> None:
    assert not KUBERNETES.fault_is_given and "There is a fault" not in KUBERNETES.lead_system
    assert set(KUBERNETES.no_fault_checks) <= set(KUBERNETES.read_only_tools)
