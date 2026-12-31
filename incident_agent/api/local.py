"""Core's services in one process. Only a test or a trial loads this, because it holds the remediator."""

from typing import Any, Callable, Iterable, Optional

from incident_agent.console.console_app import console_handler
from incident_agent.console.extension import ConsoleExtension
from incident_agent.intake.control_plane import ControlPlaneHandler
from incident_agent.remediation.remediation import RemediationExecutor
from incident_agent.remediation.remediator_service import RemediatorHandler, poll_pending
from incident_agent.shared.httpapi import JsonHandler, serve, start_in_thread
from incident_agent.shared.system import System
from incident_agent.storage.store import Store

__all__ = ["poll_pending", "process_one", "start_core_services"]


def start_core_services(
    store: Store, token: str, executors: Callable[[], RemediationExecutor], extensions: Iterable[ConsoleExtension] = ()
) -> dict[str, Any]:
    """The API, remediator, and console in this process on free loopback ports, for tests and trials.

    Returns the server of each. The console finds the remediator through REMEDIATOR_URL and REMEDIATOR_TOKEN.
    The remediator only answers requests here. `serve_remediator` also polls for diagnosed investigations.
    Raises ConfigurationError for a wrong number in the settings, before anything starts.
    """
    from incident_agent.investigation.llm import check_limits

    check_limits()
    services: dict[str, tuple[type[JsonHandler], dict[str, Any]]] = {
        "investigation-api": (ControlPlaneHandler, {"store": store}),
        "remediation-executor": (RemediatorHandler, {"store": store, "token": token, "executors": executors}),
        "console": (console_handler(extensions), {"store": store}),
    }
    servers = {name: serve(handler, "127.0.0.1", 0, state) for name, (handler, state) in services.items()}
    for server in servers.values():
        start_in_thread(server)
    return servers


def process_one(
    store: Store, worker_id: Optional[str] = None, live: bool = False, system: Optional[System] = None
) -> Optional[dict[str, Any]]:
    """Claim and run one investigation as the worker does. Returns its final row, or None when idle.

    Raises ConfigurationError for a wrong number in the settings, before it claims anything.
    """
    from incident_agent.investigation import worker

    return worker.process_one(store, worker_id, live, system)
