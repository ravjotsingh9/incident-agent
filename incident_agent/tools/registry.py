"""The table of toolsets, and the tools of one run.

A toolset of core is one line in BUILT_IN. A toolset of another package loads only when
INCIDENT_TOOLSETS names it, for example `my_package.tools:TOOLSET`. Installing a package never
widens what the agent can read.
"""

from __future__ import annotations

import os
import re
from typing import Any, Iterable, Mapping, Optional

from incident_agent.shared.system import ConfigurationError, System, load_object
from incident_agent.storage.store import Store
from incident_agent.tools import evidence, services, telemetry_mcp
from incident_agent.tools.base import (
    MutationRejected,
    Schema,
    Tool,
    ToolContext,
    ToolError,
    Toolset,
    check_arguments,
    degraded,
)
from incident_agent.tools.kubernetes import toolset as kubernetes

SETTING = "INCIDENT_TOOLSETS"
EVIDENCE = evidence.TOOLSET.name
# A new toolset of core is one line here.
BUILT_IN: tuple[Toolset, ...] = (evidence.TOOLSET, services.TOOLSET, kubernetes.TOOLSET, telemetry_mcp.TOOLSET)

_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_CREDENTIAL = re.compile(r"KEY|TOKEN|SECRET|PASSWORD")


def problems(tool: Tool) -> list[str]:
    """Why a tool cannot be offered to a model."""
    found = []
    if not _NAME.fullmatch(tool.name):
        found.append("its name is not valid")
    if tool.effect != "read":
        found.append(f"its effect is {tool.effect!r}, and an investigation only reads")
    if not tool.description.strip():
        found.append("it has no description")
    schema = tool.schema()
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if (
        not isinstance(properties, dict)
        or schema.get("type") != "object"
        or schema.get("additionalProperties") is not False
        or not set(schema.get("required") or ()) <= set(properties)
        or not all(isinstance(each, dict) and each.get("type") for each in properties.values())
    ):
        found.append("its parameters are not a closed JSON schema of an object")
    return found


def checked(toolset: Toolset) -> Toolset:
    if not _NAME.fullmatch(toolset.name):
        raise ConfigurationError(f"toolset {toolset.name!r} has no valid name")
    for tool in toolset.tools:
        found = problems(tool)
        if found:
            raise ConfigurationError(f"tool {tool.name} of toolset {toolset.name} is refused: {'; '.join(found)}")
    return toolset


def known_toolsets() -> dict[str, Toolset]:
    """Every toolset that an environment may name: those of core, and those that the setting lists."""
    found = {toolset.name: checked(toolset) for toolset in BUILT_IN}
    for name in filter(None, (item.strip() for item in (os.environ.get(SETTING) or "").split(","))):
        toolset = load_object(name, SETTING)
        if not isinstance(toolset, Toolset):
            raise ConfigurationError(f"{SETTING} names {name!r}, which is not a Toolset")
        if toolset.name in found:
            raise ConfigurationError(f"{SETTING} names {name!r}, but a toolset {toolset.name} already exists")
        found[toolset.name] = checked(toolset)
    return found


def load_toolsets(names: Iterable[str]) -> tuple[Toolset, ...]:
    """The named toolsets, then the evidence tool. Two tools with one name are refused."""
    known = known_toolsets()
    chosen = [*(name for name in dict.fromkeys(names) if name != EVIDENCE), EVIDENCE]
    unknown = [name for name in chosen if name not in known]
    if unknown:
        raise ConfigurationError(f"no toolset named {', '.join(unknown)}; known: {', '.join(known)}. {SETTING} can add one")
    owners: dict[str, str] = {}
    for name in chosen:
        for tool in known[name].tools:
            if tool.name in owners:
                raise ConfigurationError(f"the toolsets {owners[tool.name]} and {name} both have a tool {tool.name}")
            owners[tool.name] = name
    return tuple(known[name] for name in chosen)


def report(toolsets: Iterable[Toolset], connections: Optional[Mapping[str, Any]] = None) -> list[tuple[str, str]]:
    """Each toolset with the reason why it cannot run here. The reason is empty when it can."""
    tools = RunTools(toolsets, connections=connections)
    return [(toolset.name, tools.unavailable(toolset)) for toolset in tools.toolsets]


def tool_schemas(tools: Iterable[Tool], known_services: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    """The tools as a model sees them."""
    return [
        {
            "type": "function",
            "function": {"name": tool.name, "description": tool.description, "parameters": tool.schema(known_services)},
        }
        for tool in tools
    ]


class RunTools:
    """The tools of one run, with one context for each toolset."""

    def __init__(
        self,
        toolsets: Iterable[Toolset],
        store: Optional[Store] = None,
        investigation_id: Optional[str] = None,
        system: Optional[System] = None,
        known_services: tuple[str, ...] = (),
        offline: bool = False,
        fail_sources: Iterable[str] = (),
        connections: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.toolsets = tuple(toolsets)
        self._tools: dict[str, tuple[Tool, Schema, Toolset]] = {
            tool.name: (tool, tool.schema(known_services), toolset) for toolset in self.toolsets for tool in toolset.tools
        }
        self._contexts = {
            toolset.name: ToolContext(
                store=store,
                investigation_id=investigation_id,
                system=system or System(),
                offline=offline,
                fail_sources=frozenset(fail_sources),
                connection=(connections or {}).get(toolset.name),
                settings={name: os.environ[name] for name in toolset.settings if os.environ.get(name)},
            )
            for toolset in self.toolsets
        }
        self._reasons: dict[str, str] = {}

    def unavailable(self, toolset: Toolset) -> str:
        """Why a toolset cannot run here, or an empty text. It is checked once for each run."""
        if toolset.name not in self._reasons:
            try:
                self._reasons[toolset.name] = toolset.check(self._contexts[toolset.name])
            except Exception as exc:  # noqa: BLE001 - a broken check must not end the investigation
                self._reasons[toolset.name] = f"its check failed: {type(exc).__name__}"
        return self._reasons[toolset.name]

    def run(self, call: dict[str, Any]) -> Any:
        name = str(call.get("name") or "").strip()
        if name not in self._tools:
            raise MutationRejected(f"investigation identity cannot run {name}")
        tool, schema, toolset = self._tools[name]
        arguments = call.get("arguments") or {}
        check_arguments(name, arguments, schema)
        reason = self.unavailable(toolset)
        if reason:
            return degraded(tool.source or toolset.name, reason)
        context = self._contexts[toolset.name]
        try:
            result = tool.run(context, **arguments)
        except (ToolError, MutationRejected):
            raise
        except Exception as exc:  # noqa: BLE001 - an outage is a result the model must see
            if not tool.source:
                # The agent's own store failed, so the worker must retry the investigation.
                raise
            result = degraded(tool.source, type(exc).__name__)
        secrets = [value for key, value in context.settings.items() if _CREDENTIAL.search(key) and len(value) >= 8]
        return _without(result, secrets) if secrets else result


def _without(value: Any, secrets: list[str]) -> Any:
    """A source can repeat its credential in an error. No result may hold it."""
    if isinstance(value, dict):
        return {_without(key, secrets): _without(item, secrets) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_without(item, secrets) for item in value]
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, "[removed]")
    return value
