"""What a tool and a toolset are. A tool author writes the reading and declares the rest.

The investigation loop checks names and arguments, stores each result as evidence, pages long
results, and counts budgets. No tool does any of that itself.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Union

from incident_agent.shared.system import System
from incident_agent.storage.store import Store

Schema = dict[str, Any]


class ToolError(RuntimeError):
    """The call is wrong. The message goes back to the model."""


class MutationRejected(PermissionError):
    """The call names something that an investigation may not run."""


@dataclass
class ToolContext:
    """What the tools of one toolset may use during one run."""

    store: Optional[Store] = None
    investigation_id: Optional[str] = None
    system: System = field(default_factory=System)
    # True reads the prepared records of the system and no service.
    offline: bool = False
    # Sources that a test makes fail.
    fail_sources: frozenset[str] = frozenset()
    # What the caller of the run hands to this toolset, such as a server profile. None uses the toolset's own.
    connection: Any = None
    # The values of the variables that the toolset declares. Only these, and never from the model.
    settings: Mapping[str, str] = field(default_factory=dict)
    # Kept between the calls of one run.
    state: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    # A JSON schema, or a function that builds it from the names of the known services.
    parameters: Union[Schema, Callable[[tuple[str, ...]], Schema]]
    # Named to the operator when it does not answer. Empty for a tool that reads only the agent's own store.
    source: str
    # (context, **arguments) -> result
    run: Callable[..., dict[str, Any]]
    # The registry accepts only "read". A repair is an action of the remediator, never a tool.
    effect: str = "read"

    def schema(self, services: tuple[str, ...] = ()) -> Schema:
        return self.parameters(services) if callable(self.parameters) else self.parameters


def always_ready(_: ToolContext) -> str:
    return ""


@dataclass(frozen=True)
class Toolset:
    name: str
    description: str
    tools: tuple[Tool, ...]
    # "" when the toolset can run here, or the reason why it cannot.
    check: Callable[[ToolContext], str] = always_ready
    # Environment variables that it reads. Values of 8 characters or more under names such as KEY or TOKEN never reach a result.
    settings: tuple[str, ...] = ()


def tool_schema(required: list[str], **properties: dict[str, Any]) -> Schema:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def degraded(source: str, reason: str) -> dict[str, Any]:
    return {"degraded": True, "source": source, "error": f"{source} source unavailable: {reason}"}


def check_arguments(name: str, arguments: Any, schema: Schema) -> None:
    """Refuse a call that does not fit its schema. The message goes back to the model."""
    if not isinstance(arguments, dict):
        raise ToolError("arguments must be an object")
    unknown = sorted(set(arguments) - set(schema["properties"]))
    missing = [item for item in schema["required"] if arguments.get(item) in (None, "")]
    if unknown or missing:
        raise ToolError(f"{name} needs {schema['required']}; unknown: {unknown}; missing: {missing}")


def reader_tools(
    build: Callable[[ToolContext], Any],
    descriptions: Mapping[str, str],
    parameters: Mapping[str, Union[Schema, Callable[[tuple[str, ...]], Schema]]],
    sources: Mapping[str, str],
) -> tuple[Tool, ...]:
    """Tools that are methods of one reader. The reader is built once for each run and kept in the state."""

    def method(name: str) -> Callable[..., dict[str, Any]]:
        def run(context: ToolContext, **arguments: Any) -> dict[str, Any]:
            # Subagents call in parallel. `setdefault` gives every one of them the same reader.
            reader = context.state.get("reader") or context.state.setdefault("reader", build(context))
            return getattr(reader, name)(**arguments)

        return run

    return tuple(
        Tool(name, descriptions[name], parameters[name], sources.get(name, ""), method(name)) for name in parameters
    )
