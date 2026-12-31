"""W3C inject/extract helpers for local trace propagation."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Iterator

import pytest
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http import trace_exporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from incident_agent.investigation import capture_file
from incident_agent.shared import tracing
from incident_agent.shared.tracing import (
    attach_otlp_exporter,
    attached_context,
    current_trace_context,
    store_span,
)
from tests.conftest import reset_tracer_provider
from tests.helpers import run_together
from tests.sample_system import LIBRARY_APP

ROOT = Path(__file__).resolve().parents[2]


def test_attached_context_keeps_the_stored_trace_id() -> None:
    reset_tracer_provider()
    provider = TracerProvider()
    trace.set_tracer_provider(provider)
    tracer = trace.get_tracer("test")
    with tracer.start_as_current_span("root"):
        stored = current_trace_context()
    with attached_context(stored):
        with tracer.start_as_current_span("retry"):
            continued = current_trace_context()
    assert continued["trace_id"] == stored["trace_id"]
    assert continued["span_id"] != stored["span_id"]


def test_retry_continues_the_stored_investigation_trace() -> None:
    from incident_agent.investigation.investigation import InvestigationRuntime, local_task
    from incident_agent.investigation.llm import ProviderFailed
    from incident_agent.storage.store import MemoryStore

    class FailLLM:
        provider = "gemini"

        def ensure_credentials(self) -> None:
            raise ProviderFailed("provider HTTP 429")

    reset_tracer_provider()
    provider = TracerProvider()
    trace.set_tracer_provider(provider)
    store = MemoryStore()
    task = local_task("sample-stale-index-after-release", LIBRARY_APP)
    store.ensure_investigation("inv-retry", task["id"])
    first = InvestigationRuntime(task, llm=FailLLM(), store=store, investigation_id="inv-retry", replay=False)
    first.run()
    stored = store.get_investigation("inv-retry")["trace_context"]
    second = InvestigationRuntime(task, llm=FailLLM(), store=store, investigation_id="inv-retry", replay=False)
    second.run()
    again = store.get_investigation("inv-retry")["trace_context"]
    assert again["trace_id"] == stored["trace_id"]
    assert again["span_id"] == stored["span_id"]


def test_store_span_records_only_under_a_current_span() -> None:
    reset_tracer_provider()
    provider = TracerProvider()
    trace.set_tracer_provider(provider)
    tracer = trace.get_tracer("test")
    with store_span("query"):
        idle = current_trace_context()
    assert not idle.get("traceparent")
    with tracer.start_as_current_span("root"):
        with store_span("query"):
            nested = current_trace_context()
        parent = current_trace_context()
    assert nested["trace_id"] == parent["trace_id"]
    assert nested["span_id"] != parent["span_id"]


def test_two_service_names_export_each_span_once(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[str, str]] = []

    class Exporter:
        def __init__(self, endpoint: str) -> None:
            self.endpoint = endpoint

        def export(self, spans: Any) -> None:
            sent.extend((self.endpoint, span.name) for span in spans)

        def shutdown(self) -> None:
            return None

    monkeypatch.setattr("opentelemetry.exporter.otlp.proto.http.trace_exporter.OTLPSpanExporter", Exporter)
    monkeypatch.setattr(tracing, "_SETUP_SERVICES", set())
    monkeypatch.setenv("JAEGER_OTLP_ENDPOINT", "http://jaeger.test")
    for name in ("console", "remediator", "console"):
        tracing.setup_service_tracing(name)
    provider = trace.get_tracer_provider()
    tracing.attach_otlp_exporter(provider, "http://other.test")
    trace.get_tracer("test").start_span("request").end()
    provider.force_flush()
    assert sorted(sent) == [("http://jaeger.test", "request"), ("http://other.test", "request")]
    # Another provider needs its own export.
    fresh = TracerProvider()
    tracing.attach_otlp_exporter(fresh, "http://jaeger.test")
    fresh.get_tracer("test").start_span("later").end()
    fresh.shutdown()
    assert sent[-1] == ("http://jaeger.test", "later") and len(sent) == 3


@pytest.fixture
def stuck_collector(monkeypatch: pytest.MonkeyPatch) -> Iterator[threading.Event]:
    """Every export waits, as with a collector that never answers. The event is set once one has started."""
    started, release = threading.Event(), threading.Event()

    class Exporter:
        def __init__(self, endpoint: str) -> None:
            pass

        def export(self, spans: Any) -> None:
            started.set()
            release.wait(10)

        def shutdown(self) -> None:
            return None

    monkeypatch.setattr("opentelemetry.exporter.otlp.proto.http.trace_exporter.OTLPSpanExporter", Exporter)
    monkeypatch.setenv("JAEGER_OTLP_ENDPOINT", "http://jaeger.test")
    monkeypatch.setenv("OTEL_BSP_SCHEDULE_DELAY", "10")
    provider = TracerProvider()
    trace.set_tracer_provider(provider)
    yield started
    release.set()
    provider.shutdown()


def test_a_stuck_collector_does_not_block_a_span(stuck_collector: threading.Event) -> None:
    tracing.attach_otlp_exporter(trace.get_tracer_provider(), "http://jaeger.test")
    tracer = trace.get_tracer("test")
    start = time.monotonic()
    tracer.start_span("before the export").end()
    assert stuck_collector.wait(5)
    tracer.start_span("during the export").end()
    assert time.monotonic() - start < 5


@pytest.mark.usefixtures("freezereplay")
def test_a_live_capture_does_not_wait_for_a_stuck_collector(
    stuck_collector: threading.Event, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CAPTURE_DIR", str(tmp_path))

    def run() -> str:
        trace.get_tracer("test").start_span("first").end()
        assert stuck_collector.wait(5)
        trace.get_tracer("test").start_span("second").end()
        return "done"

    start = time.monotonic()
    capture_file.run_with_capture(run, {"id": "task", "prompt": ""}, "inv-stuck")
    assert time.monotonic() - start < 5
    text = capture_file.live_capture_path("inv-stuck").read_text(encoding="utf-8")
    assert '"name": "first"' in text and '"name": "second"' in text


def test_without_freezereplay_a_live_run_still_reaches_the_collector(
    stuck_collector: threading.Event, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name in ("freezereplay.record", "freezereplay.redact"):
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.setenv("CAPTURE_DIR", str(tmp_path))

    def run() -> str:
        trace.get_tracer("test").start_span("first").end()
        assert stuck_collector.wait(5)
        return "done"

    assert capture_file.run_with_capture(run, {"id": "task", "prompt": ""}, "inv-1") == "done"
    assert not list(tmp_path.iterdir())


def end_a_span_and_exit(port: int) -> None:
    """A process that ends one span and exits before the span is due for export."""
    script = (
        "from opentelemetry import trace\n"
        "from incident_agent.shared.tracing import setup_service_tracing\n"
        "setup_service_tracing('test')\n"
        "trace.get_tracer('test').start_span('last-span').end()\n"
    )
    env = {
        "PATH": os.environ["PATH"], "PYTHONPATH": str(ROOT),
        "JAEGER_OTLP_ENDPOINT": f"http://127.0.0.1:{port}/v1/traces",
        # Only the exit can send the span.
        "OTEL_BSP_SCHEDULE_DELAY": "600000",
    }
    subprocess.run([sys.executable, "-c", script], env=env, check=True, timeout=30)


def test_the_remaining_spans_are_sent_when_the_process_exits() -> None:
    received: list[bytes] = []

    class Collector(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            received.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args: Any) -> None:
            return None

    with HTTPServer(("127.0.0.1", 0), Collector) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            end_a_span_and_exit(server.server_port)
        finally:
            server.shutdown()
    assert len(received) == 1 and b"last-span" in received[0]


def test_a_silent_collector_does_not_hold_up_the_exit() -> None:
    with socket.create_server(("127.0.0.1", 0)) as silent:  # Accepts connections and never answers.
        start = time.monotonic()
        end_a_span_and_exit(silent.getsockname()[1])
        assert time.monotonic() - start < 8
        silent.settimeout(1)
        silent.accept()[0].close()  # The process did try to send the span.


def test_the_spans_are_sent_when_opentelemetry_renames_the_private_part(monkeypatch: pytest.MonkeyPatch) -> None:
    """The package accepts versions that these tests never saw."""
    exporter, provider = InMemorySpanExporter(), TracerProvider()
    monkeypatch.setattr(trace_exporter, "OTLPSpanExporter", lambda endpoint: exporter)
    attach_otlp_exporter(provider, "http://127.0.0.1:1/v1/traces")
    [processor] = provider._active_span_processor._span_processors
    batch = processor.__dict__.pop("_batch_processor")
    ended: list[bool] = []
    monkeypatch.setattr(BatchSpanProcessor, "shutdown", lambda self: ended.append(True))
    try:
        processor.shutdown()
        assert ended == [True]
    finally:
        processor._batch_processor = batch
        provider.shutdown()


def test_opentelemetry_still_has_the_names_that_the_test_reset_replaces() -> None:
    """The tests' `reset_tracer_provider` sets private names. Without them it would silently do nothing."""
    for name in ("_TRACER_PROVIDER", "_TRACER_PROVIDER_SET_ONCE"):
        assert hasattr(trace, name), f"OpenTelemetry dropped {name}: change tests.conftest.reset_tracer_provider"
    first, second = TracerProvider(), TracerProvider()
    for provider in (first, second):
        reset_tracer_provider()
        trace.set_tracer_provider(provider)
        assert trace.get_tracer_provider() is provider


@pytest.mark.usefixtures("freezereplay")
def test_live_runs_keep_the_provider_and_collect_only_their_own_spans(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CAPTURE_DIR", str(tmp_path))
    installed = TracerProvider()
    trace.set_tracer_provider(installed)
    # Taken before any run, as a module that keeps its tracer does.
    tracer = trace.get_tracer("test")

    def capture(name: str, fail: bool = False) -> str:
        def run() -> str:
            with tracer.start_as_current_span(name):
                if fail:
                    raise RuntimeError("the attempt failed")
            return "done"

        try:
            capture_file.run_with_capture(run, {"id": "task", "prompt": ""}, f"inv-{name}")
        except RuntimeError:
            assert fail
        assert trace.get_tracer_provider() is installed
        return capture_file.live_capture_path(f"inv-{name}").read_text(encoding="utf-8")

    first = capture("first", fail=True)
    tracer.start_span("between").end()
    second = capture("second")
    assert first.count('"name": "first"') == 1 and "second" not in first
    assert second.count('"name": "second"') == 1 and "first" not in second and "between" not in second


@pytest.mark.usefixtures("freezereplay")
def test_live_captures_in_one_process_take_turns(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CAPTURE_DIR", str(tmp_path))

    def capture(index: int) -> str:
        def run() -> str:
            provider = trace.get_tracer_provider()
            with trace.get_tracer("test").start_as_current_span(f"run {index}"):
                time.sleep(0.05)
            assert trace.get_tracer_provider() is provider
            return "done"

        capture_file.run_with_capture(run, {"id": "task", "prompt": ""}, f"inv-{index}")
        return capture_file.live_capture_path(f"inv-{index}").read_text(encoding="utf-8")

    for index, text in enumerate(run_together(3, capture)):
        assert [other for other in range(3) if f'"run {other}"' in text] == [index]
