"""The library as something that can break: its state, its faults, its records, and a model that knows them.

The state is in this process only. `sample_services.py` can repair it. The worker never loads that file.
"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from copy import deepcopy
from typing import Any, Iterator, Optional

from incident_agent.investigation.llm import RoleModels, count_tokens
from incident_agent.shared.system import UNKNOWN_CAUSE
from tests.sample_system import LIBRARY

# What each fault is. The alert of a fault never tells its cause.
FAULTS: dict[str, dict[str, Any]] = {
    name: {"task_id": alert.task_id, "service": alert.service, "alert_name": alert.alert_name, **labels}
    for (name, alert), labels in zip(
        LIBRARY.known_alerts.items(),
        (
            {"symptom": "p95 latency spike", "cause": "stale index after a release", "cause_category": "stale_index"},
            {"symptom": "timeout errors", "cause": "loans timeout set too low", "cause_category": "short_timeout"},
            {"symptom": "records cannot be read", "cause": "records held by one import", "cause_category": "held_records"},
            {"symptom": "elevated error rate", "cause": "bad loans release", "cause_category": "bad_release"},
        ),
        strict=True,
    )
}
FAULT_NAMES = tuple(FAULTS)

HEALTHY_STATE: dict[str, Any] = {
    "fault": None,
    "catalog": {
        "version": "catalog:v1", "previous_version": "catalog:v1", "timeout_ms": 500, "previous_timeout_ms": 500,
        "index_fresh": True, "copies": 1, "restarts": 0,
    },
    "loans": {"version": "loans:v1", "previous_version": "loans:v1", "copies": 1, "restarts": 0},
    "records": {"limit": 10, "held": 0},
    "index": {"entries": 8},
    "switches": {"new_search": True},
    "logs": [], "exceptions": [], "changes": [], "commits": {}, "alerts": [],
}
_LOCK = threading.RLock()
_STATE: dict[str, Any] = deepcopy(HEALTHY_STATE)


# State ------------------------------------------------------------------------------------


@contextmanager
def updating() -> Iterator[dict[str, Any]]:
    """An error in the block changes nothing."""
    with _LOCK:
        state = deepcopy(_STATE)
        yield state
        _STATE.clear()
        _STATE.update(state)


def load_state() -> dict[str, Any]:
    with _LOCK:
        return deepcopy(_STATE)


def reset_state() -> None:
    with updating() as state:
        state.clear()
        state.update(deepcopy(HEALTHY_STATE))


def _apply_symptoms(state: dict[str, Any]) -> dict[str, Any]:
    """The symptoms follow from the state, whatever fault was named."""
    catalog, loans, records = state["catalog"], state["loans"], state["records"]
    catalog.update(healthy=True, p95_ms=40, error_ratio=0.0)
    loans.update(healthy=True, error_ratio=0.0)
    records["healthy"] = True
    shown: list[tuple[dict[str, Any], dict[str, float]]] = []
    if catalog["version"] == "catalog:v2":
        shown.append((catalog, {"p95_ms": 420}))
    elif not catalog["index_fresh"]:
        shown.append((catalog, {"p95_ms": 220}))
    if catalog["timeout_ms"] < 100:
        shown.append((catalog, {"p95_ms": 180, "error_ratio": 0.35}))
    if records["held"] >= records["limit"]:
        shown += [(catalog, {"p95_ms": 260, "error_ratio": 0.4}), (records, {})]
    if loans["version"] == "loans:bad":
        shown += [(loans, {"error_ratio": 0.8}), (catalog, {"error_ratio": 0.5})]
    for target, symptoms in shown:
        target["healthy"] = False
        for field, value in symptoms.items():
            target[field] = max(target[field], value)
    if not shown:
        state.update(fault=None, alerts=[])
    return state


def inject_fault(name: str) -> None:
    fault = FAULTS[name]
    with updating() as state:
        state.clear()
        state.update(deepcopy(HEALTHY_STATE))
        catalog, loans = state["catalog"], state["loans"]
        service, sha, change, log, exception = "catalog", None, "", "", ""
        if name == "stale-index-after-release":
            catalog.update(previous_version=catalog["version"], version="catalog:v2", index_fresh=False)
            state["index"]["entries"] = 0
            sha, diff = "a1b2c3d4e5f6", "the index key prefix changed"
            change, log = "Released catalog:v2 and emptied the index", "index miss storm after release"
            exception = "catalog index miss after release"
        elif name == "short-loans-timeout":
            catalog.update(previous_timeout_ms=catalog["timeout_ms"], timeout_ms=20)
            sha, diff = "b2c3d4e5f6a1", "timeout_ms: 500 -> 20"
            change, log, exception = "Set the loans timeout to 20ms", "loans timeout after 20ms", "timeout talking to loans"
        elif name == "held-records":
            state["records"]["held"] = 10
            change, log, exception = "An import holds 10 records", "no record can be read", "could not read a record"
        else:
            loans.update(previous_version=loans["version"], version="loans:bad")
            service, sha, diff = "loans", "c3d4e5f6a1b2", "the loans handler returns 500"
            change, log, exception = "Released loans:bad", "handler returned 500", "loans:bad returns 500"
        if sha:
            state["commits"][sha] = {"sha": sha, "message": change, "diff": diff}
        changed = "records" if name == "held-records" else service
        state["changes"].append({"id": "chg-1", "service": changed, "kind": "release", "commit_sha": sha, "detail": change, "occurred_at": 1.0})
        state["logs"].append({"service": service, "level": "error", "message": log, "ts": 1.0})
        state["exceptions"].append({"service": service, "message": exception, "ts": 1.0})
        state["fault"] = name
        _apply_symptoms(state)
        state["alerts"] = [{"service": fault["service"], "alert_name": fault["alert_name"], "status": "firing"}]


def service_health() -> dict[str, Any]:
    state = _apply_symptoms(load_state())
    return {name: state[name] for name in ("fault", *LIBRARY.services, "alerts")}


def offline_records() -> dict[str, Any]:
    return _apply_symptoms(load_state())


# A model that follows the roles of a live one ------------------------------------------------------


class ScriptedModel:
    provider = "freezereplay.mock"
    model_name = "mock-library"

    def __init__(self, role: str, task: dict[str, Any]) -> None:
        self.role = role
        self.service = str(task["service"])
        self.fault = next((fault for fault in FAULTS.values() if fault["task_id"] == task["id"]), None)

    def chat(self, messages: list[dict[str, Any]], use_tools: bool = True, time_limit: Optional[float] = None) -> dict[str, Any]:
        message = getattr(self, f"_{self.role}")(messages, use_tools)
        usage = {"input_tokens": count_tokens(messages), "output_tokens": count_tokens([message])}
        return {"message": message, "usage": usage}

    def _assess(self, *_: Any) -> dict[str, Any]:
        return _text(f"Assessment: {self.service} is alerting. Metrics are in ev-1.")

    def _subagent(self, *_: Any) -> dict[str, Any]:
        return _text(f"Finding: the dependencies of {self.service} are recorded in the evidence.")

    def _lead(self, messages: list[dict[str, Any]], use_tools: bool) -> dict[str, Any]:
        if use_tools:
            return _text("Evidence collection is complete.")
        rows = [json.loads(line) for line in messages[1]["content"].splitlines() if line.startswith('{"')]
        handles = [row["handle"] for row in rows if row["arguments"].get("service") == self.service and '"not_found"' not in json.dumps(row["result"])]
        fault = self.fault or {"service": self.service, "symptom": "alert firing", "cause": "a cause that is not known", "cause_category": UNKNOWN_CAUSE}
        detail = {name: fault[name] for name in ("service", "symptom", "cause_category")}
        detail["evidence"] = handles
        detail["diagnosis"] = f"{fault['service']} {fault['symptom']} caused by {fault['cause']}. Evidence: {', '.join(handles)}."
        return _text(json.dumps(detail))

    def _verifier(self, messages: list[dict[str, Any]], _: bool) -> dict[str, Any]:
        if any(message.get("role") == "tool" for message in messages):
            return _text("supported")
        cited = json.loads(messages[1]["content"])["diagnosis"]["evidence"]
        calls = [{"id": f"call_{number}", "name": "get_evidence", "arguments": {"handle": handle}} for number, handle in enumerate(cited)]
        return {"role": "assistant", "content": None, "tool_calls": calls}


def _text(content: str) -> dict[str, Any]:
    return {"role": "assistant", "content": content, "tool_calls": []}


def scripted_models(task: dict[str, Any]) -> RoleModels:
    return RoleModels({role: ScriptedModel(role, task) for role in ("assess", "subagent", "lead", "verifier")})
