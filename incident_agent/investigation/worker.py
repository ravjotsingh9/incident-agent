"""Investigation worker: claim queued work, run the live loop, hand off remediation.

The worker has no remediation code and no remediator credentials. A supported diagnosis with a
playbook is left as `remediation_pending`, and the remediator picks it up. One without a playbook
closes here, so an installation that repairs nothing needs no remediator.
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import threading
import time
from typing import Any, Callable, Optional

from incident_agent.investigation.capture_file import recording_is_on, run_with_capture
from incident_agent.investigation.environment import environment_of
from incident_agent.investigation.investigation import InvestigationRuntime, alert_task, offline_models, require_scripted_model
from incident_agent.investigation.llm import MissingCredentials, ProviderFailed, check_limits, live_models
from incident_agent.shared.config import configure_logging, load_dotenv, missing_credentials, provider_name, role_model
from incident_agent.shared.lifecycle import stop_on_signals
from incident_agent.shared.outcome import record_no_action
from incident_agent.shared.system import System, ConfigurationError, is_namespace, load_system, playbook_for
from incident_agent.shared.tracing import jaeger_otlp_endpoint
from incident_agent.storage.model import LeaseLost
from incident_agent.storage.store import LeasedStore, Store, build_store
from incident_agent.tools.registry import report

LOG = logging.getLogger(__name__)
LEASE_SECONDS = 30.0
MAX_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 5.0
POLL_SECONDS = 0.5
ALERT_TEXT_LIMIT = 2000

# Investigations this process is running now. It never claims one of them again.
_RUNNING: set[str] = set()
_RUNNING_LOCK = threading.Lock()


def default_worker_id() -> str:
    return os.environ.get("WORKER_ID") or f"{socket.gethostname()}-{os.getpid()}"


# Task ----------------------------------------------------------------------------


def task_for(store: Store, investigation: dict[str, Any], system: Optional[System] = None) -> dict[str, Any]:
    """Build the task from the stored alert. An unknown alert keeps its own identity."""
    alerts = store.alerts_for(investigation["id"])
    prepared = (system or load_system()).known_alerts
    names = {spec.alert_name: name for name, spec in prepared.items()}
    named = [
        (alert, alert["fingerprint"] if alert.get("fingerprint") in prepared else names.get(_alert_name(alert)))
        for alert in alerts
    ]
    known = [(alert, name) for alert, name in named if name]
    if known:
        # The alert with the most conditions says the most about the fault.
        alert, name = max(known, key=lambda item: prepared[item[1]].threshold.count(" and "))
        task = alert_task(prepared[name])
        return {**task, "prompt": task["prompt"] + _related(alerts, alert), **_namespaces(alerts, alert)}
    alert = alerts[0] if alerts else {}
    service = str(alert.get("service") or investigation.get("service") or "unknown")
    name = _alert_name(alert) or str(alert.get("alert_id") or "alert")
    payload = _payload(alert)
    details = {key: payload[key] for key in ("labels", "annotations") if payload.get(key)}
    text = json.dumps(details, sort_keys=True, default=str)[:ALERT_TEXT_LIMIT]
    slug = re.sub(r"[^a-z0-9]+", "-", f"{service}-{name}".lower()).strip("-")[:60]
    prompt = f"{service} alert {name}. Alert details: {text}" + _related(alerts, alert)
    return {"id": f"alert-{slug}", "prompt": prompt, "service": service, **_namespaces(alerts, alert)}


def _namespaces(alerts: list[dict[str, Any]], primary: dict[str, Any]) -> dict[str, list[str]]:
    """The Kubernetes namespaces that the alerts name, that of the primary alert first. Empty when none does."""
    labels = [_labels(alert).get("namespace") for alert in (primary, *alerts)]
    # Whoever sends an alert chooses its labels.
    found = list(dict.fromkeys(name for name in labels if is_namespace(name)))
    return {"namespaces": found} if found else {}


def _related(alerts: list[dict[str, Any]], primary: dict[str, Any]) -> str:
    """Name the other alerts that joined this investigation before it started."""
    found = dict.fromkeys(_alert_name(alert) or str(alert.get("fingerprint")) for alert in alerts)
    found.pop(_alert_name(primary) or str(primary.get("fingerprint")), None)
    return f" Related alerts on the same service: {', '.join(found)[:ALERT_TEXT_LIMIT]}." if found else ""


def _payload(alert: dict[str, Any]) -> dict[str, Any]:
    return alert["payload"] if isinstance(alert.get("payload"), dict) else {}


def _labels(alert: dict[str, Any]) -> dict[str, Any]:
    payload = _payload(alert)
    return payload["labels"] if isinstance(payload.get("labels"), dict) else {}


def _alert_name(alert: dict[str, Any]) -> str:
    payload = _payload(alert)
    return str(alert.get("alert_name") or _labels(alert).get("alertname") or payload.get("alert_name") or "")


# Lease ---------------------------------------------------------------------------


class _Lease:
    """Renews one claim in the background until the work stops or the lease is lost."""

    def __init__(self, store: Store, investigation: dict[str, Any]) -> None:
        self.store = store
        self.investigation_id = investigation["id"]
        self.token = investigation["lease_token"]
        self._stop = threading.Event()
        self._lost = threading.Event()

    def __enter__(self) -> "_Lease":
        with _RUNNING_LOCK:
            _RUNNING.add(self.investigation_id)
        threading.Thread(target=self._beat, name=f"lease-{self.investigation_id}", daemon=True).start()
        return self

    def __exit__(self, *_: Any) -> None:
        self._stop.set()
        with _RUNNING_LOCK:
            _RUNNING.discard(self.investigation_id)

    def check(self) -> None:
        """Raise once the lease is lost, so the work stops before its next call and not at its next write."""
        if self._lost.is_set():
            raise LeaseLost(f"lease lost for {self.investigation_id}")

    def _beat(self) -> None:
        renewed = time.monotonic()
        while not self._stop.wait(max(LEASE_SECONDS / 3.0, 0.05)):
            try:
                self.store.heartbeat(self.investigation_id, self.token, lease_seconds=LEASE_SECONDS)
                renewed = time.monotonic()
            except LeaseLost:
                self._lost.set()
                return
            except Exception as exc:  # noqa: BLE001 - one store error must not drop the lease
                LOG.warning("renewal error: %s", type(exc).__name__)
                if time.monotonic() - renewed > LEASE_SECONDS:
                    self._lost.set()
                    return


# Work ----------------------------------------------------------------------------


def process_one(
    store: Store, worker_id: Optional[str] = None, live: bool = False, system: Optional[System] = None
) -> Optional[dict[str, Any]]:
    """Claim and run one investigation. Returns its final row, or None when idle.

    Raises ConfigurationError for a wrong number in the settings, before it claims anything.
    """
    check_limits()
    system = system or load_system()
    with _RUNNING_LOCK:
        running = set(_RUNNING)
    investigation = store.claim(
        worker_id or default_worker_id(), lease_seconds=LEASE_SECONDS, skip_investigation_ids=running
    )
    if investigation is None:
        return None
    leased = LeasedStore(store, investigation["lease_token"])
    with _Lease(store, investigation) as lease:
        try:
            return _process(leased, investigation, live, lease.check, system)
        except LeaseLost:
            LOG.warning("lost the lease of %s", investigation["id"])
            return store.get_investigation(investigation["id"])


def _process(
    store: Store, investigation: dict[str, Any], live: bool, still_owned: Callable[[], None], system: System
) -> dict[str, Any]:
    investigation_id = investigation["id"]
    if investigation["status"] == "diagnosed":
        # An earlier worker stopped between the diagnosis and the handoff.
        return _hand_off(store, investigation, system)
    if investigation["attempts"] > MAX_ATTEMPTS:
        return _give_up(store, investigation, "the worker stopped during every attempt")
    try:
        failure = _investigate(store, investigation, live, still_owned, system)
    except LeaseLost:
        raise
    except Exception as exc:  # noqa: BLE001 - an unexpected error counts as one attempt
        LOG.error("error in %s: %r", investigation_id, exc)
        failure = exc
    if failure is None:
        row = _stored(store, investigation_id)
        if row["status"] == "diagnosed":
            return _hand_off(store, row, system)
        return store.complete_job(investigation_id, status=row["status"])
    reason = str(failure) if isinstance(failure, (MissingCredentials, ProviderFailed)) else f"unexpected {type(failure).__name__}"
    if isinstance(failure, MissingCredentials) or (isinstance(failure, ProviderFailed) and not failure.retryable):
        return store.complete_job(investigation_id, status="unresolved", outcome_reason=reason)
    if investigation["attempts"] >= MAX_ATTEMPTS:
        return _give_up(store, investigation, reason)
    store.requeue_job(investigation_id, delay_seconds=RETRY_DELAY_SECONDS)
    return _stored(store, investigation_id)


def _stored(store: Store, investigation_id: str) -> dict[str, Any]:
    row = store.get_investigation(investigation_id)
    if row is None:
        raise KeyError(investigation_id)
    return row


def _hand_off(store: Store, investigation: dict[str, Any], system: System) -> dict[str, Any]:
    """Leave a supported diagnosis to the remediator, or close it when it has no playbook."""
    if playbook_for(system, investigation) is None:
        reason = record_no_action(store, investigation, "worker")
        return store.complete_job(investigation["id"], status="closed", outcome_reason=reason)
    return store.complete_job(investigation["id"], status="remediation_pending")


def _investigate(
    store: Store, investigation: dict[str, Any], live: bool, still_owned: Callable[[], None], system: System
) -> Optional[Exception]:
    """Run the loop once. Returns the provider failure that ended it, if any."""
    task = task_for(store, investigation, system)
    # Without live models, the scripted ones read the telemetry services when they are up.
    reads_services = live or os.environ.get("FIXTURE_READS_SERVICES") == "1"
    runtime = InvestigationRuntime(
        task,
        llm=live_models(environment_of(system)) if live else offline_models(task, system),
        offline=not reads_services,
        store=store,
        investigation_id=investigation["id"],
        replay=False,
        still_owned=still_owned,
        system=system,
    )
    if live:
        run_with_capture(runtime.run, task, investigation["id"])
    else:
        runtime.run()
    return runtime.failure


def _give_up(store: Store, investigation: dict[str, Any], reason: str) -> dict[str, Any]:
    text = f"stopped after {MAX_ATTEMPTS} attempts: {reason}"
    ids = {"investigation_id": investigation["id"], "service": investigation["service"]}
    store.enqueue_notification(investigation["id"], "diagnosis", {**ids, "status": "unresolved", "reason": text})
    return store.complete_job(investigation["id"], status="unresolved", outcome_reason=text)


def loop(stop: threading.Event) -> None:
    """Work until `stop` is set. A claimed investigation is finished first."""
    check_limits()
    system = load_system()
    environment = environment_of(system)
    # Loaded before the first investigation, so a wrong setting stops the worker here.
    toolsets = report(environment.loaded, system.connections)
    unused = sorted(set(system.connections) - {name for name, _ in toolsets})
    if unused:
        # A wrong name must not leave a toolset on its default, such as the cluster of this machine.
        raise ConfigurationError(f"system {system.name} has connections for {', '.join(unused)}, which its environment does not use")
    live = os.environ.get("LIVE_INVESTIGATION", "0") == "1"
    if not live:
        require_scripted_model(system)
    store = build_store(dsn=os.environ.get("DATABASE_URL"), persist_path=os.environ.get("STORE_PATH"), system=system)
    worker_id = default_worker_id()
    detail = "provider=freezereplay.mock model=mock-incident"
    if live:
        # Asked here too, so the notice comes at the start and not with the first alert.
        recording_is_on()
        provider = provider_name()
        credentials = "missing" if missing_credentials(provider) else "present"
        detail = (
            f"provider={provider} model={role_model('lead', provider)} "
            f"verifier={role_model('verifier', provider)} credentials={credentials} "
            f"otlp={jaeger_otlp_endpoint() or 'off'}"
        )
    LOG.info("%s live=%s system=%s %s", worker_id, live, system.name, detail)
    for name, reason in toolsets:
        if reason:
            LOG.warning("toolset %s cannot run: %s. Its tools answer as a source that is down", name, reason)
        else:
            LOG.info("toolset %s is ready", name)
    while not stop.is_set():
        try:
            result = process_one(store, worker_id=worker_id, live=live, system=system)
        except Exception as exc:  # noqa: BLE001 - keep the worker alive after a store error
            LOG.error("%s error: %r", worker_id, exc)
            result = None
        if result is None:
            stop.wait(POLL_SECONDS)
    store.close()
    LOG.info("%s stopped", worker_id)


def main() -> int:
    load_dotenv()
    configure_logging("investigation-worker")
    with stop_on_signals() as stop:
        try:
            loop(stop)
        except ConfigurationError as exc:
            LOG.error("%s", exc)
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
