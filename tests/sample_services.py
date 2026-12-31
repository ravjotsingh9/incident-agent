"""The library's repairs and services: a driver, a health probe, telemetry, and all of core on free ports.

`python -m tests.sample_services` runs the library's remediator.
"""

from __future__ import annotations

import os
import secrets
from typing import Any, Callable, Optional

from incident_agent.api.local import start_core_services
from incident_agent.remediation.remediation import RemediationExecutor, RemediationLocks
from incident_agent.remediation.remediator_service import serve_remediator
from incident_agent.shared.httpapi import JsonHandler, RequestError, serve, server_url, start_in_thread
from incident_agent.storage.store import MemoryStore
from tests.sample_app import load_state, reset_state, service_health, updating
from tests.sample_system import LIBRARY, LIBRARY_APP

# A catalog slower than this has not recovered, even when nothing fires.
HEALTHY_P95_MS = 80


# Repairs ------------------------------------------------------------------------------------


class LibraryDriver:
    def apply(
        self, action: str, service: str, before: Optional[Callable[[list[list[Any]]], None]] = None
    ) -> list[list[Any]]:
        with updating() as state:
            changes = _changes(state, action, service)
            prior = [[section, field, state[section].get(field)] for section, field, _ in changes]
            if before:
                before(prior)
            for section, field, value in changes:
                state[section][field] = value
            return prior

    def restore(self, prior: list[list[Any]]) -> None:
        with updating() as state:
            for section, field, value in reversed(prior):
                state[section][field] = value


def _changes(state: dict[str, Any], action: str, service: str) -> list[tuple[str, str, Any]]:
    if action in {"restore_version", "restart_service", "add_copy"} and service not in {"catalog", "loans"}:
        raise ValueError(f"{action} cannot target {service}")
    known = {
        "restore_version": lambda: [(service, "version", state[service]["previous_version"])],
        "restore_timeout": lambda: [("catalog", "timeout_ms", state["catalog"]["previous_timeout_ms"])],
        "restart_service": lambda: [(service, "restarts", state[service]["restarts"] + 1)],
        "add_copy": lambda: [(service, "copies", state[service]["copies"] + 1)],
        "switch_search": lambda: [("switches", "new_search", not state["switches"]["new_search"])],
        "clear_index": lambda: [("index", "entries", 0), ("catalog", "index_fresh", False)],
        "rebuild_index": lambda: [("index", "entries", 8), ("catalog", "index_fresh", True)],
        "release_records": lambda: [("records", "held", 0)],
    }
    return known[action]()


class LibraryProbe:
    def check(self) -> dict[str, Any]:
        health = service_health()
        if health["catalog"]["p95_ms"] > HEALTHY_P95_MS:
            health["catalog"]["healthy"] = False
        return health


def library_executors(store: Any) -> Callable[[], RemediationExecutor]:
    """Builds the executors of one service. They share one pair of locks."""
    locks = RemediationLocks()
    return lambda: RemediationExecutor(store, LibraryDriver(), LibraryProbe(), locks=locks, system=LIBRARY_APP)


# Telemetry and services ------------------------------------------------------------------------


def _records(handler: JsonHandler, key: str) -> None:
    service, query = handler.query.get("service"), (handler.query.get("query") or "").lower()
    if service and service not in LIBRARY.services:
        raise RequestError(404, f"no service named {service}")
    rows = [row for row in load_state()[key] if service in (None, row["service"]) and query in str(row).lower()]
    handler.send_json(200, {"records": rows})


def _diff(handler: JsonHandler) -> None:
    commit = load_state()["commits"].get(handler.query.get("sha") or "")
    if commit is None:
        raise RequestError(404, "unknown commit")
    handler.send_json(200, commit)


class TelemetryHandler(JsonHandler):
    trace_service = "library-telemetry"
    routes = {
        ("GET", "/logs"): lambda handler: _records(handler, "logs"),
        ("GET", "/exceptions"): lambda handler: _records(handler, "exceptions"),
        ("GET", "/changes"): lambda handler: _records(handler, "changes"),
        ("GET", "/diff"): _diff,
    }


ENDPOINTS = {
    "LOGS_URL": "telemetry", "SENTRY_URL": "telemetry", "CHANGE_HISTORY_URL": "telemetry", "GIT_LOCAL_URL": "telemetry",
    "CONTROL_PLANE_URL": "investigation-api", "REMEDIATOR_URL": "remediation-executor", "CONSOLE_URL": "console",
}


def start_stack(store: Optional[Any] = None) -> dict[str, Any]:
    """The API, the remediator, the console, and the telemetry of the library on free ports."""
    reset_state()
    store = store or MemoryStore()
    token = secrets.token_hex(16)
    saved = {name: os.environ.get(name) for name in [*ENDPOINTS, "REMEDIATOR_TOKEN", "TELEMETRY_PROFILE"]}
    servers = start_core_services(store, token, library_executors(store))
    servers["telemetry"] = serve(TelemetryHandler, "127.0.0.1", 0)
    start_in_thread(servers["telemetry"])
    urls = {role: server_url(server) for role, server in servers.items()}
    os.environ.update({variable: urls[role] for variable, role in ENDPOINTS.items()})
    os.environ.update(REMEDIATOR_TOKEN=token, TELEMETRY_PROFILE="basic")
    return {"servers": servers, "store": store, "urls": urls, "token": token, "saved": saved}


def stop_stack(stack: dict[str, Any]) -> None:
    for server in stack["servers"].values():
        server.shutdown()
        server.server_close()
    for name, value in stack["saved"].items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


if __name__ == "__main__":
    raise SystemExit(serve_remediator(library_executors))
