"""A small bookshop that breaks and can be repaired. It lives in the memory of this process.

It has the parts that you write for your own system: a `System`, telemetry, a driver, and a health probe.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Optional

from incident_agent.api.services import JsonHandler, RequestError
from incident_agent.api.system import UNKNOWN_CAUSE, Action, Playbook, System

SYSTEM = System(
    name="bookshop",
    services=("web", "orders", "stock"),
    dependencies=(("web", "orders", "http"), ("orders", "stock", "http")),
    notes=({"id": "note-1", "service": "web", "cause": "traffic", "notes": "Web was slow during a sale. More copies helped."},),
    cause_categories=("bad_setting", "bad_release", "traffic", UNKNOWN_CAUSE),
    actions={"restore_setting": Action("Set the database connections of {service} back to the previous number.", settle_seconds=30)},
    playbooks={("orders", "bad_setting"): Playbook("restore_setting", "orders")},
    health_services=("web", "orders", "stock"),
    scripted_model="examples.quickstart.scripted_model:models",
)

# The fault: someone lowered the number of database connections of `orders`.
_LOCK = threading.Lock()
_CONNECTIONS = {"now": 2, "before": 20}
_CHANGES = [
    {"service": "web", "minutes": 95, "commit_sha": "1f0c2ab", "detail": "Release web v31", "diff": "-  title: Books\n+  title: Books and maps"},
    {"service": "orders", "minutes": 6, "commit_sha": "9d4e77c", "detail": "Change the settings of orders", "diff": "-  database_connections: 20\n+  database_connections: 2"},
]


def health() -> dict[str, dict[str, Any]]:
    """What each service measures now. Every symptom follows from the number of connections."""
    with _LOCK:
        broken = _CONNECTIONS["now"] < 10
    return {
        "web": {"p95_ms": 2900 if broken else 85, "error_ratio": 0.31 if broken else 0.0, "healthy": not broken},
        "orders": {"p95_ms": 2800 if broken else 60, "error_ratio": 0.42 if broken else 0.0, "healthy": not broken},
        "stock": {"p95_ms": 20, "error_ratio": 0.0, "healthy": True},
    }


# Telemetry ----------------------------------------------------------------------------------------
# docs/tools.md describes these addresses. `query_metrics` asks as it asks Prometheus.


def _metrics(handler: JsonHandler) -> None:
    query = handler.query.get("query") or ""
    found = [
        {"metric": {"__name__": f"{service}_{name}"}, "value": [time.time(), str(float(value))]}
        for service, values in health().items()
        for name, value in values.items()
        if service in query and (name in query or service + "_" not in query)
    ]
    handler.send_json(200, {"status": "success", "data": {"resultType": "vector", "result": found}})


def _logs(handler: JsonHandler) -> None:
    lines = {"web": "GET /cart failed: orders answered 503", "orders": "no free database connection after 2000 ms (2 of 2 in use)"}
    _records(handler, [{"service": name, "level": "error", "message": text} for name, text in lines.items() if not health()[name]["healthy"]])


def _exceptions(handler: JsonHandler) -> None:
    broken = not health()["orders"]["healthy"]
    _records(handler, [{"service": "orders", "message": "PoolTimeout: no free connection", "count": 412}] if broken else [])


def _changes(handler: JsonHandler) -> None:
    rows = [{**row, "minutes_ago": row["minutes"], "kind": "deploy"} for row in _CHANGES]
    _records(handler, [{key: value for key, value in row.items() if key not in ("diff", "minutes")} for row in rows])


def _records(handler: JsonHandler, rows: list[dict[str, Any]]) -> None:
    service, text = handler.query.get("service"), (handler.query.get("query") or "").lower()
    handler.send_json(200, {"records": [row for row in rows if row["service"] == service and text in str(row).lower()]})


def _diff(handler: JsonHandler) -> None:
    found = next((row for row in _CHANGES if row["commit_sha"] == handler.query.get("sha")), None)
    if found is None:
        raise RequestError(404, "unknown commit")
    handler.send_json(200, {"sha": found["commit_sha"], "message": found["detail"], "diff": found["diff"]})


class Telemetry(JsonHandler):
    trace_service = "bookshop-telemetry"
    routes = {
        ("GET", "/api/v1/query"): _metrics,
        ("GET", "/logs"): _logs,
        ("GET", "/exceptions"): _exceptions,
        ("GET", "/changes"): _changes,
        ("GET", "/diff"): _diff,
    }


# Repair ------------------------------------------------------------------------------------------


class Driver:
    """The only code that changes the bookshop."""

    def apply(self, action: str, service: str, before: Optional[Callable[[list[Any]], None]] = None) -> list[Any]:
        if (action, service) != ("restore_setting", "orders"):
            raise ValueError(f"{action} on {service} is not known")
        with _LOCK:
            prior = [["orders", _CONNECTIONS["now"]]]
            if before:
                before(prior)
            _CONNECTIONS["now"] = _CONNECTIONS["before"]
        return prior

    def restore(self, prior: list[Any]) -> None:
        with _LOCK:
            for _, connections in prior:
                _CONNECTIONS["now"] = connections


class Probe:
    def check(self) -> dict[str, Any]:
        return {**health(), "alerts": []}
