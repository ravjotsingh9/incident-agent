"""Remediation executor service. Investigation credentials cannot call this API."""

from __future__ import annotations

import hmac
import logging
import os
import threading
import time
from typing import Any, Callable, Optional

from incident_agent.remediation.remediation import (
    START_ATTEMPTS,
    ActionConflict,
    RemediationExecutor,
    RemediatorStopping,
    load_policy,
    notify_status,
)
from incident_agent.shared.config import configure_logging, service_port
from incident_agent.shared.httpapi import JsonHandler, RequestError, require_str, serve, start_in_thread
from incident_agent.shared.lifecycle import STOP_WAIT_SECONDS, stop_on_signals
from incident_agent.shared.outcome import record_no_action
from incident_agent.shared.system import System, ConfigurationError, load_system, playbook_for
from incident_agent.shared.tracing import attached_context, client_span, setup_service_tracing
from incident_agent.storage.model import TERMINAL_ACTION_STATUSES
from incident_agent.storage.store import Store, build_store

LOG = logging.getLogger(__name__)
MIN_TOKEN_LENGTH = 16
# The remediator has one client, so the authenticated caller is always the console.
CALLER = "console"

POLL_SECONDS = 0.5
POLL_BACKOFF_SECONDS = 2.0
_RETRY_AT: dict[str, float] = {}
_IN_FLIGHT: set[str] = set()
_IN_FLIGHT_LOCK = threading.Lock()


# Each request and each poll gets its own executor. All of them share one pair of locks.
Executors = Callable[[], RemediationExecutor]


def _authorized(handler: JsonHandler) -> None:
    supplied = handler.headers.get("Authorization") or ""
    token = handler.server.state.get("token")
    if not token or not hmac.compare_digest(supplied.encode("utf-8"), f"Bearer {token}".encode("utf-8")):
        raise RequestError(403, "remediator credentials required")


def _health(handler: JsonHandler) -> None:
    handler.send_json(200, {"ok": True, "service": "remediation-executor"})


def _decide(handler: JsonHandler, decide: Callable[[str], dict[str, Any]]) -> None:
    _authorized(handler)
    action_id = require_str(handler.read_json(), "action_id")
    try:
        result = decide(action_id)
    except KeyError:
        raise RequestError(404, "unknown action") from None
    except ActionConflict as exc:
        raise RequestError(409, str(exc)) from None
    # 202 means the action was accepted and its outcome will appear on the action.
    handler.send_json(202 if result["action"]["status"] == "executing" else 200, result)


def start_approval(executor: RemediationExecutor, action_id: str, actor: str) -> dict[str, Any]:
    """Accept an approval now and execute it in the background."""
    with _IN_FLIGHT_LOCK:
        mine = action_id not in _IN_FLIGHT
        _IN_FLIGHT.add(action_id)
    started = False
    try:
        result = executor.approve(action_id, actor=actor)
        action = result["action"]
        if action["status"] == "executing":
            threading.Thread(
                target=_run_action, args=(executor, executor.execute, action), name=action_id, daemon=True
            ).start()
            started = True
        return result
    finally:
        if mine and not started:
            _finish_flight(action_id)


def _finish_flight(action_id: str) -> None:
    with _IN_FLIGHT_LOCK:
        _IN_FLIGHT.discard(action_id)


def _run_action(
    executor: RemediationExecutor, run: Callable[[dict[str, Any]], dict[str, Any]], action: dict[str, Any]
) -> None:
    investigation = executor.store.get_investigation(action["investigation_id"]) or {}
    try:
        with attached_context(investigation.get("trace_context")):
            with client_span("execute remediation", **{"freezereplay.investigation.id": action["investigation_id"]}):
                run(action)
    except RemediatorStopping as exc:
        LOG.info("action %s waits: %s", action["id"], exc)
    except Exception as exc:  # noqa: BLE001 - the poll loop resumes unfinished actions
        LOG.error("action %s interrupted: %r", action["id"], exc)
    finally:
        _finish_flight(action["id"])


def _executor(handler: JsonHandler) -> RemediationExecutor:
    executors = handler.server.state.get("executors")
    if executors is None:
        raise RequestError(503, "remediation executor unavailable")
    return executors()


def _approve(handler: JsonHandler) -> None:
    _decide(handler, lambda action_id: start_approval(_executor(handler), action_id, CALLER))


def _deny(handler: JsonHandler) -> None:
    _decide(handler, lambda action_id: _executor(handler).deny(action_id, actor=CALLER))


class RemediatorHandler(JsonHandler):
    trace_service = "remediation-executor"
    routes = {
        ("GET", "/health"): _health,
        ("POST", "/approve"): _approve,
        ("POST", "/deny"): _deny,
    }


def resume_interrupted(store: Store, executors: Executors) -> None:
    """Finish actions that a stopped or failed remediator left between states."""
    for status in ("executing", "verifying_health"):
        for action in store.list_actions(status=status):
            with _IN_FLIGHT_LOCK:
                if action["id"] in _IN_FLIGHT:
                    continue
                _IN_FLIGHT.add(action["id"])
            mine = False
            try:
                executor = executors()
                # Another remediator may work on it. If that one stopped, its claim expires.
                mine = not executor.stopping.is_set() and executor.can_resume(action["id"])
            finally:
                if not mine:
                    _finish_flight(action["id"])
            if mine:
                _run_action(executor, executor.resume, action)


def poll_pending(store: Optional[Store], executors: Executors, now: Optional[float] = None) -> None:
    if store is None:
        return
    current = time.monotonic() if now is None else now
    for investigation in store.list_investigations(status="remediation_pending"):
        if current < _RETRY_AT.get(investigation["id"], 0.0):
            continue
        try:
            _remediate(store, executors, investigation)
            _RETRY_AT.pop(investigation["id"], None)
        except RemediatorStopping as exc:
            # The action is stored, and the next start goes on with it, so this is no failed attempt. No other repair starts now.
            LOG.info("left %s: %s", investigation["id"], exc)
            return
        except Exception as exc:  # noqa: BLE001 - one failure must not stop the poll
            _record_failure(store, investigation, exc, current)


def _remediate(store: Store, executors: Executors, investigation: dict[str, Any]) -> None:
    investigation_id = investigation["id"]
    for action in store.list_actions(investigation_id):
        if action.get("superseded"):
            continue
        # An earlier attempt already got past the request. Never request a second action.
        if action["status"] == "awaiting_approval":
            store.update_investigation(investigation_id, status="awaiting_approval")
            return
        if action["status"] in TERMINAL_ACTION_STATUSES:
            store.update_investigation(
                investigation_id, status="closed", outcome_reason=f"remediation {action['status']}"
            )
            return
        if action["status"] != "requested":
            return
        if not executors().supersede(action):
            return
    executor = executors()
    planned = playbook_for(executor.system, investigation) if investigation.get("verdict") == "supported" else None
    if planned is None:
        _close_without_action(store, investigation)
        return
    with attached_context(investigation.get("trace_context")):
        with client_span("remediate investigation", **{"freezereplay.investigation.id": investigation_id}):
            try:
                executor.request(investigation, planned.action, planned.service)
            except ActionConflict as exc:
                # Another remediator has this investigation, and it reports the outcome.
                LOG.info("left %s to another remediator: %s", investigation_id, exc)


def _close_without_action(store: Store, investigation: dict[str, Any]) -> None:
    reason = record_no_action(store, investigation, "remediator")
    store.update_investigation(investigation["id"], status="closed", outcome_reason=reason)


def _record_failure(store: Store, investigation: dict[str, Any], exc: Exception, now: float) -> None:
    investigation_id = investigation["id"]
    attempts = int(investigation.get("remediation_attempts") or 0) + 1
    _RETRY_AT[investigation_id] = now + POLL_BACKOFF_SECONDS * attempts
    LOG.error("poll failed for %s: %r", investigation_id, exc)
    store.audit("remediator", "remediator_poll_failed", {"error": str(exc), "attempt": attempts}, investigation_id)
    if attempts < START_ATTEMPTS:
        store.update_investigation(investigation_id, remediation_attempts=attempts)
        return
    _RETRY_AT.pop(investigation_id, None)
    reason = f"remediation could not start after {attempts} attempts"
    store.update_investigation(
        investigation_id, status="closed", remediation_attempts=attempts, outcome_reason=reason
    )
    notify_status(store, investigation_id, investigation["service"], "failed", reason=reason)


def loop(store: Store, executors: Executors, stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            resume_interrupted(store, executors)
            poll_pending(store, executors)
        except Exception as exc:  # noqa: BLE001
            LOG.error("poll loop failed: %r", exc)
        stop.wait(POLL_SECONDS)


def _stopped_by(stop: threading.Event, executors: Executors) -> Executors:
    """Executors whose wait for healthy services ends with the process, and not minutes later."""

    def build() -> RemediationExecutor:
        executor = executors()
        executor.stopping = stop
        return executor

    return build


def _finish_running_actions(stopped_at: Optional[float] = None) -> None:
    """Give running actions a moment to stop at a safe point, counted from the signal. The next start goes on with them."""
    deadline = (time.monotonic() if stopped_at is None else stopped_at) + STOP_WAIT_SECONDS
    while _IN_FLIGHT and time.monotonic() < deadline:
        time.sleep(0.05)


def missing_dependencies(store: Store, system: System) -> list[str]:
    """Dependencies of the system that the store lacks. Blast radius would count too few services without them."""
    return [
        f"{service} -> {needed}"
        for service, needed, _ in system.dependencies
        if needed not in {row["depends_on"] for row in store.get_dependencies(service)}
    ]


def serve_remediator(executors_for: Callable[[Any], Executors]) -> int:
    """Serve approvals and poll. The caller supplies the system that actions change."""
    configure_logging("remediation-executor")
    token = os.environ.get("REMEDIATOR_TOKEN") or ""
    if len(token) < MIN_TOKEN_LENGTH:
        LOG.error("REMEDIATOR_TOKEN of at least %d characters is required", MIN_TOKEN_LENGTH)
        return 2
    try:
        system = load_system()
        port = service_port(8082)
    except ConfigurationError as exc:
        LOG.error("%s", exc)
        return 2
    store = build_store(dsn=os.environ.get("DATABASE_URL"), persist_path=os.environ.get("STORE_PATH"))
    missing = missing_dependencies(store, system)
    if missing:
        LOG.error("the stored service graph lacks %s; migrate with the same INCIDENT_SYSTEM first", ", ".join(missing))
        store.close()
        return 2
    executors = executors_for(store)
    try:
        # Reads the policy where the executors read it, so a wrong file is found before the first repair.
        executor = executors()
        load_policy(executor.policy_path, executor.system)
    except ConfigurationError as exc:
        LOG.error("%s", exc)
        store.close()
        return 2
    except Exception as exc:  # noqa: BLE001 - each decision tries again, so this can be repaired while it runs
        LOG.warning("no repair can run yet: %r", exc)
    setup_service_tracing("remediation-executor")
    host = os.environ.get("HOST") or "127.0.0.1"
    with stop_on_signals() as stop:
        executors = _stopped_by(stop, executors)
        server = serve(RemediatorHandler, host, port, {"store": store, "token": token, "executors": executors})
        start_in_thread(server)
        LOG.info("listening on %s:%s", host, port)
        loop(store, executors, stop)
        server.shutdown()
        _finish_running_actions(stop.set_at)
    store.close()
    LOG.info("stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit("remediation-executor needs a driver for its system; call `serve_remediator` with one")
