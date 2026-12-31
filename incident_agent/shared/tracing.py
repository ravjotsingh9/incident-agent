"""Trace context between the services, and the export of traces to a collector."""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from typing import Any, Iterator, Mapping, Optional
from weakref import WeakKeyDictionary

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.trace import SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

_PROPAGATOR = TraceContextTextMapPropagator()
_SETUP_SERVICES: set[str] = set()
# Provider -> the endpoints it already exports to.
_EXPORTS: WeakKeyDictionary[Any, set[str]] = WeakKeyDictionary()
_EXPORTS_LOCK = threading.Lock()
# Well under the 10 seconds that Docker gives a container to stop.
EXIT_FLUSH_MILLIS = 3_000


def inject_headers(headers: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """Copy headers and add traceparent/tracestate when a span is current."""
    carrier = {str(key): str(value) for key, value in dict(headers or {}).items()}
    _PROPAGATOR.inject(carrier)
    return carrier


def extract_context(headers: Optional[Mapping[str, str]] = None) -> Any:
    carrier: dict[str, str] = {}
    if headers is not None:
        items = headers.items() if hasattr(headers, "items") else []
        for key, value in items:
            carrier[str(key).lower()] = str(value)
    return _PROPAGATOR.extract(carrier)


def current_trace_context() -> dict[str, str]:
    carrier: dict[str, str] = {}
    _PROPAGATOR.inject(carrier)
    stored = {}
    if carrier.get("traceparent"):
        stored["traceparent"] = carrier["traceparent"]
    if carrier.get("tracestate"):
        stored["tracestate"] = carrier["tracestate"]
    span = trace.get_current_span()
    context = span.get_span_context() if span is not None else None
    if context is not None and context.is_valid:
        stored["trace_id"] = format(context.trace_id, "032x")
        stored["span_id"] = format(context.span_id, "016x")
    return stored


def context_from_stored(stored: Optional[Mapping[str, Any]]) -> Any:
    if not stored:
        return None
    carrier = {}
    if stored.get("traceparent"):
        carrier["traceparent"] = str(stored["traceparent"])
    if stored.get("tracestate"):
        carrier["tracestate"] = str(stored["tracestate"])
    if not carrier:
        return None
    return _PROPAGATOR.extract(carrier)


@contextmanager
def attached_context(stored: Optional[Mapping[str, Any]]) -> Iterator[None]:
    extracted = context_from_stored(stored)
    if extracted is None:
        yield
        return
    token = otel_context.attach(extracted)
    try:
        yield
    finally:
        otel_context.detach(token)


def jaeger_otlp_endpoint() -> str:
    return (os.environ.get("JAEGER_OTLP_ENDPOINT") or "").strip()


def attach_otlp_exporter(provider: Any, endpoint: str) -> None:
    """Export the provider's spans to the endpoint. A repeated call adds no second export.

    A background thread sends them, so a collector that is down does not block the work.
    At a normal exit the provider sends the remaining spans, for up to `EXIT_FLUSH_MILLIS`.
    """
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    class ExitBoundProcessor(BatchSpanProcessor):
        def shutdown(self) -> None:
            # The public shutdown takes no timeout and waits up to 30 seconds for a dead collector.
            batch = getattr(self, "_batch_processor", None)
            if batch is None:  # A later OpenTelemetry renamed it. A slow exit is better than lost spans.
                super().shutdown()
            else:
                batch.shutdown(timeout_millis=EXIT_FLUSH_MILLIS)

    with _EXPORTS_LOCK:
        endpoints = _EXPORTS.setdefault(provider, set())
        if endpoint in endpoints:
            return
        provider.add_span_processor(ExitBoundProcessor(OTLPSpanExporter(endpoint=endpoint)))
        endpoints.add(endpoint)


def setup_service_tracing(service_name: str) -> None:
    """Install a process tracer that exports to Jaeger when an OTLP URL is set."""
    if service_name in _SETUP_SERVICES:
        return
    endpoint = jaeger_otlp_endpoint()
    if not endpoint:
        _SETUP_SERVICES.add(service_name)
        return
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider

    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider):
        provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
        trace.set_tracer_provider(provider)
    attach_otlp_exporter(provider, endpoint)
    _SETUP_SERVICES.add(service_name)


def start_server_span(service_name: str, method: str, path: str, headers: Any) -> Any:
    setup_service_tracing(service_name)
    extracted = extract_context(headers)
    token = otel_context.attach(extracted)
    tracer = trace.get_tracer(service_name)
    span = tracer.start_span(f"{method} {path}", kind=SpanKind.SERVER, context=extracted)
    span.set_attribute("http.request.method", method)
    span.set_attribute("url.path", path)
    span_token = otel_context.attach(trace.set_span_in_context(span, extracted))
    return span, token, span_token


def finish_server_span(span: Any, token: Any, span_token: Any, status: int) -> None:
    span.set_attribute("http.response.status_code", status)
    if status >= 500:
        span.set_status(Status(StatusCode.ERROR))
    span.end()
    otel_context.detach(span_token)
    otel_context.detach(token)


@contextmanager
def client_span(name: str, **attributes: Any) -> Iterator[Any]:
    tracer = trace.get_tracer(os.environ.get("SERVICE_ROLE") or "incident-investigation-agent")
    with tracer.start_as_current_span(name, kind=SpanKind.CLIENT) as span:
        for key, value in attributes.items():
            if value is not None:
                span.set_attribute(key, value)
        yield span


@contextmanager
def store_span(operation: str = "query") -> Iterator[None]:
    """Record live Postgres access when an investigation or remediator span is current."""
    current = trace.get_current_span()
    context = current.get_span_context() if current is not None else None
    if context is None or not context.is_valid or not current.is_recording():
        yield
        return
    tracer = trace.get_tracer("incident.investigation.store")
    with tracer.start_as_current_span(f"postgres {operation}", kind=SpanKind.CLIENT) as span:
        span.set_attribute("db.system", "postgresql")
        yield
