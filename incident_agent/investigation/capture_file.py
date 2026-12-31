"""Live FreezeReplay captures, one file for each investigation. A retry appends to its file.

FreezeReplay is optional. Without it, a live run is the same but leaves no capture.
"""

from __future__ import annotations

import json
import logging
import threading
from copy import deepcopy
from functools import cache
from pathlib import Path
from typing import Any, Callable, Optional
from weakref import WeakKeyDictionary

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor, TracerProvider

from incident_agent.investigation.investigation import SERVICE_NAME
from incident_agent.shared.paths import atomic_write_json, live_capture_path
from incident_agent.shared.tracing import attach_otlp_exporter, jaeger_otlp_endpoint

LOG = logging.getLogger(__name__)
# Held for a whole live run, so the spans of two runs never mix.
_CAPTURE_LOCK = threading.Lock()


class _RunSpans(SpanProcessor):
    """Passes finished spans to the live run that collects them, if there is one."""

    collector: Any = None

    def on_end(self, span: ReadableSpan) -> None:
        if self.collector is not None:
            self.collector.export((span,))


_RUN_SPANS: WeakKeyDictionary[TracerProvider, _RunSpans] = WeakKeyDictionary()


def _process_provider() -> tuple[TracerProvider, _RunSpans]:
    """The provider that every run in this process shares, because OTel allows only one.

    Call it only while holding `_CAPTURE_LOCK`.
    """
    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider):
        provider = TracerProvider(resource=Resource.create({"service.name": SERVICE_NAME}))
        trace.set_tracer_provider(provider)
    if provider not in _RUN_SPANS:
        _RUN_SPANS[provider] = _RunSpans()
        provider.add_span_processor(_RUN_SPANS[provider])
    return provider, _RUN_SPANS[provider]


@cache
def recording_is_on() -> bool:
    """Whether FreezeReplay is installed. The answer is logged once when it is not."""
    try:
        import freezereplay.record  # noqa: F401
        import freezereplay.redact  # noqa: F401
    except ImportError as exc:
        LOG.warning("live runs are not recorded: %s. docs/operate.md says how to turn recording on", exc)
        return False
    return True


def run_with_capture(run: Callable[[], str], task: dict[str, Any], investigation_id: str) -> str:
    """Run one attempt and keep its spans, even when it raises. Recorded runs in one process take turns."""
    if not recording_is_on():
        with _CAPTURE_LOCK:
            _exporting_provider()
        return run()
    with _CAPTURE_LOCK:
        return _run_with_capture(run, task, investigation_id)


def _exporting_provider() -> _RunSpans:
    """The run spans of the process provider, which also exports to Jaeger when an endpoint is set."""
    provider, run_spans = _process_provider()
    endpoint = jaeger_otlp_endpoint()
    if endpoint:
        # Jaeger gets the same spans that FreezeReplay collects in memory.
        attach_otlp_exporter(provider, endpoint)
    return run_spans


def _run_with_capture(run: Callable[[], str], task: dict[str, Any], investigation_id: str) -> str:
    from freezereplay.record import CollectingExporter, write_run
    from freezereplay.redact import RedactionError

    run_spans = _exporting_provider()
    answer = ""
    exporter = run_spans.collector = CollectingExporter()
    try:
        answer = run()
        return answer
    finally:
        # The collector already holds every span. A flush here would only wait for Jaeger.
        run_spans.collector = None
        if exporter.spans:
            path = live_capture_path(investigation_id)
            scratch = path.with_name(path.name + ".partial")
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                write_run(exporter.spans, task, answer, scratch)
            except RedactionError as exc:
                # The capture is only a record. Losing it must not lose the diagnosis.
                print(f"investigation-worker kept no capture for this attempt: {exc}", flush=True)
            else:
                current = _load(scratch) or {}
                scratch.unlink(missing_ok=True)
                atomic_write_json(path, merge_capture(_load(path), current, investigation_id))
                print(f"investigation-worker wrote capture {path}", flush=True)


def _load(path: Path) -> Optional[dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _token_totals(roots: list[dict[str, Any]]) -> dict[str, int]:
    totals = {"input_tokens": 0, "output_tokens": 0}
    pending = list(roots)
    while pending:
        node = pending.pop()
        pending.extend(node.get("children") or [])
        attributes = node.get("attributes") or {}
        for name in totals:
            totals[name] += int(attributes.get(f"gen_ai.usage.{name}") or 0)
    return {**totals, "total_tokens": sum(totals.values())}


def merge_capture(
    prior: Optional[dict[str, Any]], current: dict[str, Any], investigation_id: str
) -> dict[str, Any]:
    """Append a new attempt's spans to the capture of the same investigation."""
    merged = {**deepcopy(current), "investigation_id": investigation_id}
    earlier = (prior or {}).get("trace") or {}
    old_roots = deepcopy(earlier.get("roots") or [])
    if not old_roots:
        return merged
    new_roots = (merged.get("trace") or {}).get("roots") or []
    if new_roots:
        root, latest = old_roots[0], new_roots[0]
        root["children"] = [*(root.get("children") or []), *(latest.get("children") or [])]
        root["end_time_unix_nano"] = latest.get("end_time_unix_nano")
        start, end = root.get("start_time_unix_nano"), root.get("end_time_unix_nano")
        if isinstance(start, int) and isinstance(end, int):
            root["duration_ms"] = round((end - start) / 1_000_000, 3)
        root.setdefault("attributes", {})["freezereplay.final_answer"] = current.get("final_answer")
    merged["trace"] = {**earlier, "roots": [*old_roots, *new_roots[1:]]}
    merged["token_totals"] = _token_totals(merged["trace"]["roots"])
    return merged
