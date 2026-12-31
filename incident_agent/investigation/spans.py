"""The spans of model and tool calls. FreezeReplay reads a recording from their names and attributes."""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any, Iterator

from opentelemetry.trace import SpanKind, Status, StatusCode


def start_chat(tracer: Any, model: Any, messages: list[dict[str, Any]], start_time: int) -> Any:
    """The span of one model call. The caller ends it, also when the call never runs."""
    name = model_name(model)
    span = tracer.start_span(f"chat {name}", kind=SpanKind.CLIENT, start_time=start_time)
    span.set_attribute("gen_ai.operation.name", "chat")
    span.set_attribute("gen_ai.provider.name", model_provider(model))
    span.set_attribute("gen_ai.request.model", name)
    span.set_attribute("gen_ai.input.messages", _attr_value(messages))
    return span


def record_reply(span: Any, reply: dict[str, Any], incoming: int, outgoing: int) -> None:
    span.set_attribute("gen_ai.output.messages", _attr_value([reply]))
    span.set_attribute("gen_ai.usage.input_tokens", incoming)
    span.set_attribute("gen_ai.usage.output_tokens", outgoing)


@contextmanager
def tool_span(tracer: Any, name: str, call_id: str, arguments: Any) -> Iterator[Any]:
    with tracer.start_as_current_span(f"execute_tool {name}", kind=SpanKind.INTERNAL) as span:
        span.set_attribute("gen_ai.operation.name", "execute_tool")
        span.set_attribute("gen_ai.tool.name", name)
        span.set_attribute("gen_ai.tool.call.id", call_id)
        span.set_attribute("gen_ai.tool.call.arguments", _attr_value(arguments))
        yield span


def record_result(span: Any, result: dict[str, Any]) -> None:
    span.set_attribute("gen_ai.tool.call.result", _attr_value(result))


def record_refusal(span: Any, reason: str) -> None:
    span.set_status(Status(StatusCode.ERROR, reason))


def model_name(model: Any) -> str:
    return getattr(model, "model_name", "mock-incident")


def model_provider(model: Any) -> str:
    return getattr(model, "provider", "freezereplay.mock")


def _attr_value(value: Any) -> Any:
    try:
        from freezereplay.record import attr_value
    except ImportError:
        if isinstance(value, (str, bool, int, float)):
            return value
        return json.dumps(value, sort_keys=True, default=str)
    return attr_value(value)
