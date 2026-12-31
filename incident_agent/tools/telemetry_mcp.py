"""Metrics, alerts, logs, and traces of a cluster through MCP servers.

A profile says where the servers are, what they call each lookup, and how they write a log line and
an error. The caller of the run passes it, so no server is named here.
"""

from __future__ import annotations

import importlib.util
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional

from incident_agent.tools.base import ToolContext, ToolError, Toolset, degraded, reader_tools, tool_schema
from incident_agent.tools.text import as_text, log_lines, read_time

MAX_MINUTES = 180

# (server, tool, arguments) -> the text that the server returned
Telemetry = Callable[[str, str, dict[str, Any]], str]


@dataclass(frozen=True)
class TelemetryProfile:
    base_url: str
    # Tool of this toolset -> (server, the name that the server gives to the lookup).
    lookups: Mapping[str, tuple[str, str]]
    # How a server begins the text of a failed call. A failure with "400" means that the query is wrong.
    error: "re.Pattern[str]"
    # What the lookups with a time window call their number of minutes.
    minutes_argument: str
    # Where a server answers below `base_url`. `{server}` stands for its name.
    path: str
    # How a server begins the text about a query that it refused. Empty when `error` covers that too.
    refused: str = ""
    # Matches the time, the labels, and the message of a log line. None keeps every line as it is.
    log_line: Optional["re.Pattern[str]"] = None
    seconds: float = 60.0
    # Replaces the MCP client, for example in a test.
    ask: Optional[Telemetry] = None


def mcp_client(profile: TelemetryProfile) -> Telemetry:
    """Needs the extra `telemetry-mcp`, which is loaded with the first call."""

    def ask(server: str, tool: str, arguments: dict[str, Any]) -> str:
        import asyncio

        from fastmcp import Client
        from fastmcp.client import SSETransport

        async def request() -> str:
            url = profile.base_url.rstrip("/") + profile.path.format(server=server)
            async with Client(SSETransport(url=url)) as client:
                result = await client.call_tool(tool, arguments)
            return "\n".join(getattr(block, "text", "") for block in result.content)

        async def limited() -> str:
            return await asyncio.wait_for(request(), profile.seconds)

        return asyncio.run(limited())

    return ask


_TEXT = {"type": "string"}
_MINUTES = {"type": "integer", "description": f"How many minutes to look back, at most {MAX_MINUTES}. The default is 15."}

PARAMETERS: dict[str, dict[str, Any]] = {
    "query_metrics": tool_schema(["query"], query={**_TEXT, "description": "A PromQL query."}),
    "get_firing_alerts": tool_schema([]),
    "search_logs": tool_schema(
        ["query"],
        query={**_TEXT, "description": 'A LogQL query, such as {namespace="shop"} |= "error".'},
        minutes=_MINUTES,
    ),
    "list_traced_services": tool_schema([]),
    "get_traces": tool_schema(["service"], service={**_TEXT, "description": "A name from list_traced_services."}, minutes=_MINUTES),
    "get_service_dependencies": tool_schema([], minutes=_MINUTES),
}
DESCRIPTIONS = {
    "query_metrics": "Run one PromQL query against Prometheus.",
    "get_firing_alerts": "List the Prometheus alerts that fire now.",
    "search_logs": "Search the logs of every pod with LogQL, newest first. A repeated line is shown once with its count.",
    "list_traced_services": "List the services that send traces.",
    "get_traces": "Read recent traces of one service.",
    "get_service_dependencies": "Read which service calls which, taken from traces.",
}
SOURCES = {
    "query_metrics": "metrics",
    "get_firing_alerts": "metrics",
    "search_logs": "logs",
    "list_traced_services": "traces",
    "get_traces": "traces",
    "get_service_dependencies": "traces",
}


class TelemetryReader:
    def __init__(self, context: ToolContext) -> None:
        self.profile: TelemetryProfile = context.connection
        self.ask = self.profile.ask or mcp_client(self.profile)

    def query_metrics(self, query: str) -> dict[str, Any]:
        return self._ask("query_metrics", query=str(query))

    def get_firing_alerts(self) -> dict[str, Any]:
        return self._ask("get_firing_alerts")

    def search_logs(self, query: str, minutes: Any = 15) -> dict[str, Any]:
        result = self._ask("search_logs", query=str(query), **self._window(minutes))
        if "text" not in result:
            return result
        text = log_lines(result["text"], datetime.now(timezone.utc), self.profile.log_line)
        return {**result, "text": text, "read_at": read_time()}

    def list_traced_services(self) -> dict[str, Any]:
        return self._ask("list_traced_services")

    def get_traces(self, service: str, minutes: Any = 15) -> dict[str, Any]:
        return self._ask("get_traces", service=str(service), **self._window(minutes))

    def get_service_dependencies(self, minutes: Any = 15) -> dict[str, Any]:
        return self._ask("get_service_dependencies", **self._window(minutes))

    def _window(self, minutes: Any) -> dict[str, int]:
        if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or minutes < 1:
            raise ToolError("minutes must be a number from 1")
        return {self.profile.minutes_argument: min(int(minutes), MAX_MINUTES)}

    def _ask(self, name: str, **arguments: Any) -> dict[str, Any]:
        source = SOURCES[name]
        try:
            text = self.ask(*self.profile.lookups[name], arguments)
        except Exception as exc:  # noqa: BLE001 - an outage is a result the model must see
            return degraded(source, type(exc).__name__)
        failed = self.profile.error.match(text)
        if (self.profile.refused and text.startswith(self.profile.refused)) or (failed and "400" in text):
            return {"source": source, "error": f"query rejected: {text[:500]}"}
        if failed:
            return degraded(source, text[:300])
        return {"source": source, **as_text(text)}


def _check(context: ToolContext) -> str:
    if context.connection is None:
        return "no telemetry profile is given"
    if context.connection.ask is None and importlib.util.find_spec("fastmcp") is None:
        return "fastmcp is not installed; install the extra telemetry-mcp"
    return ""


TOOLSET = Toolset(
    name="telemetry-mcp",
    description="Metrics, alerts, logs, and traces of a cluster through MCP servers.",
    tools=reader_tools(TelemetryReader, DESCRIPTIONS, PARAMETERS, SOURCES),
    check=_check,
)
