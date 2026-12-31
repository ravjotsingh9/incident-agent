"""The whole incident loop over HTTP on the library: alert, diagnosis, approval, repair, and the next alert."""

from __future__ import annotations

import time
from typing import Any, Iterator

import pytest

from incident_agent.investigation import worker
from incident_agent.remediation import remediation, remediator_service
from tests.helpers import http
from tests.sample_app import FAULT_NAMES, FAULTS, inject_fault, load_state, service_health
from tests.sample_services import start_stack, stop_stack
from tests.sample_system import LIBRARY


@pytest.fixture
def stack(store: Any) -> Iterator[dict[str, Any]]:
    running = start_stack(store)
    yield running
    stop_stack(running)


def fire(stack: dict[str, Any], fault: str, starts_at: str, status: str = "firing") -> dict[str, Any]:
    labels = {"alertname": FAULTS[fault]["alert_name"], "service": FAULTS[fault]["service"]}
    alert = {"status": status, "fingerprint": f"fp-{fault}", "startsAt": starts_at, "labels": labels}
    code, reply, _ = http("POST", stack["urls"]["investigation-api"] + "/webhooks/alerts", {"status": status, "alerts": [alert]})
    assert code == 202
    return reply


def console(stack: dict[str, Any], method: str, path: str, body: Any = None) -> tuple[int, Any]:
    base = stack["urls"]["console"]
    return http(method, base + path, body, {"Content-Type": "application/json", "Origin": base} if body is not None else {})[:2]


def diagnosed(stack: dict[str, Any], fault: str) -> tuple[str, dict[str, Any]]:
    """The investigation of a new fault, and the approval that waits in the console."""
    inject_fault(fault)
    opened = fire(stack, fault, "2026-01-01T10:00:00Z")["investigation_id"]
    row = worker.process_one(stack["store"])
    assert (row["status"], row["verdict"]) == ("remediation_pending", "supported"), row
    remediator_service.poll_pending(stack["store"], stack["servers"]["remediation-executor"].state["executors"])
    [approval] = console(stack, "GET", "/api/overview")[1]["approvals"]
    return opened, approval


@pytest.mark.parametrize("fault", FAULT_NAMES)
def test_an_alert_leads_to_an_approved_repair(fault: str, stack: dict[str, Any]) -> None:
    assert remediation.load_policy()["mode"] == "human-approval"
    opened, approval = diagnosed(stack, fault)
    action = approval["action"]
    playbook = LIBRARY.playbooks[(FAULTS[fault]["service"], FAULTS[fault]["cause_category"])]
    assert (action["action"], action["service"]) == (playbook.action, playbook.service)
    assert approval["evidence"] and approval["investigation"]["diagnosis"] and action["effect"]
    assert service_health()["alerts"]

    code, reply = console(stack, "POST", "/api/approve", {"action_id": action["id"]})
    assert (code, reply["action"]["status"]) == (202, "executing")
    deadline = time.monotonic() + 10
    detail: dict[str, Any] = {}
    while time.monotonic() < deadline and not (detail and detail["investigation"]["closed_at"]):
        time.sleep(0.02)
        detail = console(stack, "GET", f"/api/investigations/{opened}")[1]
    assert (detail["investigation"]["status"], detail["actions"][0]["status"]) == ("closed", "succeeded")
    assert detail["actions"][0]["approval"]["actor"] == "console"
    assert {row["stage"] for row in detail["policy_checks"]} == {"request", "execution"}
    assert service_health()["alerts"] == []
    assert console(stack, "POST", "/api/approve", {"action_id": action["id"]})[0] == 409

    fire(stack, fault, "2026-01-01T10:00:00Z", status="resolved")
    assert stack["store"].list_investigations(open_only=True) == []
    assert fire(stack, fault, "2026-01-01T11:00:00Z")["investigation_id"] != opened


def test_a_denied_repair_changes_nothing(stack: dict[str, Any]) -> None:
    opened, approval = diagnosed(stack, FAULT_NAMES[0])
    before = load_state()
    code, reply = console(stack, "POST", "/api/deny", {"action_id": approval["action"]["id"]})
    assert (code, reply["action"]["status"]) == (200, "denied")
    assert load_state() == before
    assert stack["store"].get_investigation(opened)["status"] == "closed"
