"""One incident from the alert to the repair, in one process: `python -m examples.quickstart`

It starts the bookshop and every service of the agent on free ports of 127.0.0.1, keeps all data in memory, and sends one
alert. Without LIVE_INVESTIGATION=1, a scripted model answers. A real installation runs each service as its own process.
"""

from __future__ import annotations

import json
import os
import secrets
import sys
import time
import urllib.request
from importlib.util import find_spec
from pathlib import Path
from typing import Any

# Before the imports of the package, which an older Python cannot read. So this file must stay readable for one.
if sys.version_info < (3, 12):
    sys.exit("The quickstart needs Python 3.12 or newer, and this is %d.%d." % sys.version_info[:2])
if not (find_spec("yaml") and find_spec("opentelemetry")):
    sys.exit("The quickstart needs its packages: python -m pip install -r requirements.txt")

from incident_agent.api.investigation import missing_credentials
from incident_agent.api.local import poll_pending, process_one, start_core_services
from incident_agent.api.remediation import RemediationExecutor, RemediationLocks
from incident_agent.api.services import serve, server_url, start_in_thread
from incident_agent.api.storage import MemoryStore
from incident_agent.api.system import ConfigurationError

from examples.quickstart.bookshop import SYSTEM, Driver, Probe, Telemetry

# What may pass from this shell. Any other setting could send data to another system, such as a trace collector.
SHELL = ("PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP", "SSL_CERT_FILE", "SSL_CERT_DIR", "LIVE_INVESTIGATION")
# These begin the names of the settings of a real model: its provider, its key, and the limits of a run.
MODEL = ("LLM_", "OPENAI_", "ANTHROPIC_", "XAI_", "GEMINI_", "INVESTIGATION_")
POLICY = Path(__file__).with_name("remediation.policy.yaml")
ALERT = {
    "fingerprint": "web-errors",
    "labels": {"alertname": "WebErrors", "service": "web", "severity": "page"},
    "annotations": {"summary": "More than 20% of the requests to web fail"},
}
SCRIPTED = """
A SCRIPTED MODEL answers here. It knows the fault in advance, so this shows how the
agent works, and not how good a diagnosis is. The bookshop and its data are made up."""
LIVE = """
A REAL MODEL answers here, and the made-up data of the bookshop goes to its provider.
One run is no measure of quality."""


def main() -> int:
    live = os.environ.get("LIVE_INVESTIGATION") == "1"
    clean_environment(live)
    try:
        problem = missing_credentials() if live else None
    except ValueError as exc:
        problem = str(exc)
    if problem:
        print(f"LIVE_INVESTIGATION=1 needs a model: {problem}", file=sys.stderr)
        return 2
    store = MemoryStore(system=SYSTEM)
    try:
        console, intake, executors = start(store)
    except ConfigurationError as exc:
        print(exc, file=sys.stderr)
        return 2
    print(LIVE if live else SCRIPTED)
    send(intake, "firing")
    print(f"\nAn alert was sent: web fails. Watch the investigation in the console:\n\n    {console}", flush=True)
    try:
        follow(store, console, intake, executors, live)
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


def clean_environment(live: bool) -> None:
    """Keep what the process and a real model need. A proxy is for the provider, and never for the local services."""
    proxies = urllib.request.getproxies()
    for name in list(os.environ):
        if name not in SHELL and not (live and name.startswith(MODEL)):
            del os.environ[name]
    direct = proxies.pop("no", "")
    os.environ.update({f"{scheme}_proxy": address for scheme, address in proxies.items()})
    # A lone "*" already means no proxy at all.
    direct = direct if direct == "*" else ",".join(filter(None, [direct, "127.0.0.1"]))
    os.environ.update(no_proxy=direct, NO_PROXY=direct)


def start(store: MemoryStore) -> tuple[str, str, Any]:
    """The bookshop and the services of the agent."""
    token = secrets.token_hex(16)
    locks = RemediationLocks()

    def executors() -> RemediationExecutor:
        return RemediationExecutor(store, Driver(), Probe(), policy_path=POLICY, locks=locks, system=SYSTEM)

    servers = start_core_services(store, token, executors)
    telemetry = serve(Telemetry, "127.0.0.1", 0)
    start_in_thread(telemetry)
    sources = ("PROMETHEUS_URL", "LOGS_URL", "SENTRY_URL", "CHANGE_HISTORY_URL", "GIT_LOCAL_URL")
    os.environ.update({name: server_url(telemetry) for name in sources})
    os.environ.update(
        INCIDENT_SYSTEM="examples.quickstart.bookshop:SYSTEM",
        FIXTURE_READS_SERVICES="1",
        ALERT_GROUP_SECONDS="0",
        REMEDIATOR_URL=server_url(servers["remediation-executor"]),
        REMEDIATOR_TOKEN=token,
    )
    return server_url(servers["console"]), server_url(servers["investigation-api"]), executors


def follow(store: MemoryStore, console: str, intake: str, executors: Any, live: bool) -> None:
    """Do the work of the worker and the remediator, and say what comes next, until Ctrl-C."""
    said = None
    while True:
        process_one(store, live=live, system=SYSTEM)
        poll_pending(store, executors)
        [row] = store.list_investigations()
        if row["status"] != said:
            said = row["status"]
            print(next_step(row, console), flush=True)
            if repaired(row):
                send(intake, "resolved")
        time.sleep(0.2)


def next_step(row: dict[str, Any], console: str) -> str:
    status = row["status"]
    if status == "awaiting_approval":
        return f"\n{row['diagnosis']}\n\nA repair waits for you. Read the evidence in the console and approve it there. Ctrl-C stops everything."
    if status == "remediating":
        return "\nThe repair runs …"
    if repaired(row):
        return "\nThe bookshop is healthy again. The console shows every step.\nTo do this with a real model and with your own system, read examples/quickstart/README.md"
    reason = row["outcome_reason"] or row["provider_error"] or "no reason was given"
    if status == "queued":
        return f"\nThe investigation failed and is tried again: {reason}"
    return f"\nThe investigation is {status}: {reason}. See {console}"


def repaired(row: dict[str, Any]) -> bool:
    return row["status"] == "closed" and row["outcome_reason"] == "remediation succeeded"


def send(intake: str, status: str) -> None:
    """What Alertmanager sends."""
    body = json.dumps({"status": status, "alerts": [{**ALERT, "status": status}]}).encode()
    request = urllib.request.Request(f"{intake}/webhooks/alerts", body, {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=10):
        pass


if __name__ == "__main__":
    raise SystemExit(main())
