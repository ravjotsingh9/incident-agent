"""Services stop on SIGTERM or SIGINT without a hard kill."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

import pytest

from incident_agent.investigation import worker
from incident_agent.notifications import notifier_service
from incident_agent.remediation import remediator_service
from incident_agent.shared.lifecycle import StopEvent, stop_on_signals
from incident_agent.storage.store import MemoryStore, build_store

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_sets_the_event_and_the_old_handler_returns(number: signal.Signals) -> None:
    before = signal.getsignal(number)
    with stop_on_signals() as stop:
        os.kill(os.getpid(), number)
        assert stop.wait(2)
        assert signal.getsignal(number) == before
    assert signal.getsignal(number) == before


def test_each_loop_ends_when_the_event_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    stop = threading.Event()
    ran: list[str] = []

    def once(name: str) -> Any:
        def run(*_: Any, **__: Any) -> None:
            ran.append(name)
            stop.set()

        return run

    class Notifier:
        deliver_pending = staticmethod(once("notifier"))

    monkeypatch.setattr(worker, "process_one", once("worker"))
    monkeypatch.setattr(remediator_service, "resume_interrupted", lambda *_: None)
    monkeypatch.setattr(remediator_service, "poll_pending", once("remediator"))
    for start in (
        lambda: worker.loop(stop),
        lambda: notifier_service.loop(Notifier(), stop),
        lambda: remediator_service.loop(None, {}, stop),
    ):
        stop.clear()
        thread = threading.Thread(target=start, daemon=True)
        thread.start()
        thread.join(5)
        assert not thread.is_alive()
    assert ran == ["worker", "notifier", "remediator"]


WORKER = ("incident_agent.investigation.worker", "live=False")
NOTIFIER = ("incident_agent.notifications.notifier_service", "running channels=")
REMEDIATOR = ("tests.sample_services", "listening on")
INTAKE = ("incident_agent.intake.api", "listening on")
CONSOLE = ("incident_agent.console.console_app", "listening on")


@contextmanager
def service_process(module: str, tmp_path: Path, **settings: str) -> Iterator[subprocess.Popen[str]]:
    """A service in its own process, which is killed at the end or after 30 seconds."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {
        "PATH": os.environ["PATH"], "PYTHONPATH": str(ROOT), "PORT": str(port),
        "REMEDIATOR_TOKEN": "a-token-for-this-test",
        "INCIDENT_SYSTEM": os.environ["INCIDENT_SYSTEM"],
        # A developer's .env could name a real database or turn on live runs.
        "INCIDENT_ENV_FILE": str(tmp_path / "no.env"),
        **settings,
    }
    process = subprocess.Popen(
        [sys.executable, "-m", module], cwd=tmp_path, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    timer = threading.Timer(30, process.kill)
    timer.start()
    try:
        yield process
    finally:
        timer.cancel()
        process.kill()
        process.wait()


@pytest.mark.parametrize(("module", "ready"), [WORKER, NOTIFIER, REMEDIATOR, INTAKE, CONSOLE])
def test_a_service_process_exits_cleanly_on_sigterm(module: str, ready: str, tmp_path: Path) -> None:
    with service_process(module, tmp_path, STORE_PATH=str(tmp_path / "store.json")) as process:
        assert process.stdout is not None
        assert any(ready in line for line in process.stdout)
        time.sleep(0.3)  # The ready line can come just before the signal handlers.
        process.send_signal(signal.SIGTERM)
        signalled = time.monotonic()
        rest = process.communicate()[0]
        took = time.monotonic() - signalled
    assert process.returncode == 0 and "stopped" in rest
    assert took < 2


@pytest.mark.parametrize(("service", "request_line"), [(INTAKE, "POST /webhooks/alerts"), (CONSOLE, "POST /api/feedback")])
def test_a_running_request_gets_its_answer_after_sigterm(service: tuple[str, str], request_line: str, tmp_path: Path) -> None:
    """Half of the body is sent before the signal, and the rest after the service takes no new connection."""
    module, ready = service
    with service_process(module, tmp_path) as process:
        assert process.stdout is not None
        line = next(line for line in process.stdout if ready in line)
        address = ("127.0.0.1", int(line.rsplit(":", 1)[1]))
        with socket.create_connection(address, timeout=10) as client, socket.create_connection(address, timeout=10):
            host = f"127.0.0.1:{address[1]}"
            headers = [f"Host: {host}", "Content-Type: application/json", "Content-Length: 2"]
            if service == CONSOLE:
                headers.append(f"Origin: http://{host}")
            client.sendall("\r\n".join([f"{request_line} HTTP/1.1", *headers, "", "{"]).encode())
            time.sleep(0.3)
            process.send_signal(signal.SIGTERM)
            wait_until_refused(address)
            client.sendall(b"}")
            answer = b"".join(iter(lambda: client.recv(4096), b""))
        rest = process.communicate()[0]
    assert b" 400 " in answer.splitlines()[0], answer
    assert process.returncode == 0 and "stopped" in rest


def wait_until_refused(address: tuple[str, int]) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            socket.create_connection(address, timeout=1).close()
        except OSError:
            return
        time.sleep(0.02)
    raise AssertionError("the service still takes connections")


@pytest.mark.parametrize(
    ("module", "name", "value"),
    [
        *((service[0], name, value) for service in (INTAKE, WORKER) for name, value in (
            ("INVESTIGATION_TOKEN_CAP", "60k"), ("ALERT_GROUP_SECONDS", "nan"), ("INVESTIGATION_COMPACTION_CHARS", "-1")
        )),
        (WORKER[0], "LLM_REQUESTS_PER_MINUTE", "0"),
        (CONSOLE[0], "INVESTIGATION_COST_CAP", "nan"),
        *((service[0], "PORT", "80k") for service in (INTAKE, CONSOLE, REMEDIATOR)),
    ],
)
def test_a_service_process_stops_at_a_wrong_number(module: str, name: str, value: str, tmp_path: Path) -> None:
    with service_process(module, tmp_path, **{name: value}) as process:
        log = process.communicate()[0]
    assert process.returncode == 2 and " ERROR " in log and f"{name} must be a" in log and "Traceback" not in log, log


@pytest.mark.parametrize("database", ["none", "postgres"])
@pytest.mark.parametrize(("module", "ready"), [INTAKE, WORKER, NOTIFIER, CONSOLE, REMEDIATOR])
def test_a_service_process_warns_once_without_a_database(
    module: str, ready: str, database: str, tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    settings: dict[str, str] = {}
    if database == "postgres":
        request.getfixturevalue("postgres_store")  # Empty tables, so this process finds no work of another test.
        settings = {"DATABASE_URL": request.getfixturevalue("postgres_dsn")}
    log: list[str] = []
    with service_process(module, tmp_path, **settings) as process:
        assert process.stdout is not None
        for line in process.stdout:
            log.append(line)
            if ready in line:
                break
        assert log and ready in log[-1], log
        time.sleep(0.3)
        process.terminate()
        log += process.communicate()[0].splitlines()
    warnings = [line for line in log if "DATABASE_URL" in line]
    assert len(warnings) == (0 if database == "postgres" else 1), log
    assert all(" WARNING " in line and "no other running process sees its data" in line for line in warnings)


@pytest.mark.parametrize("name", [None, "store.json"])
def test_only_a_built_memory_store_warns(name: Optional[str], tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / name if name else None
    MemoryStore(persist_path=path)
    assert not caplog.records
    build_store(dsn="", persist_path=path)
    (record,) = caplog.records
    assert record.levelname == "WARNING" and "DATABASE_URL" in record.getMessage()
    assert (f"reads {path} only when it starts" in record.getMessage()) == bool(name)


def test_a_store_file_does_not_connect_two_stores(tmp_path: Path) -> None:
    """The warning and docs/operate.md say this about STORE_PATH."""
    path = tmp_path / "store.json"
    first, second = build_store(persist_path=path), build_store(persist_path=path)
    first.ensure_investigation("inv-first")
    assert second.list_investigations() == []
    second.ensure_investigation("inv-second")
    assert [row["id"] for row in MemoryStore(persist_path=path).list_investigations()] == ["inv-second"]


def test_running_actions_share_the_time_limit_of_the_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    """The wait counts from the signal, so a slow poll before it does not make the stop longer."""
    monkeypatch.setattr(remediator_service, "STOP_WAIT_SECONDS", 0.6)
    monkeypatch.setattr(remediator_service, "_IN_FLIGHT", {"act-1"})
    stop = StopEvent()
    stop.set()
    first = stop.set_at
    time.sleep(0.4)
    stop.set()
    assert stop.set_at == first
    started = time.monotonic()
    remediator_service._finish_running_actions(stop.set_at)
    assert time.monotonic() - started < 0.5
