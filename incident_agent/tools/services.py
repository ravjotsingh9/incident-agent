"""Metrics, logs, exceptions, changes, and dependencies of named services over HTTP.

A live run reads only the telemetry services. A source that does not answer is reported as
degraded. An offline run reads the records that its system names instead.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Optional

from incident_agent.shared.config import endpoints
from incident_agent.shared.system import load_object
from incident_agent.shared.tracing import inject_headers
from incident_agent.tools.base import Schema, ToolContext, Toolset, degraded, reader_tools, tool_schema

METRIC_NAMES = ("p95_ms", "error_ratio", "healthy")

# The source each tool reads, as named to the operator when it does not answer.
TOOL_SOURCES = {
    "query_metrics": "metrics",
    "search_logs": "logs",
    "get_exceptions": "exceptions",
    "get_recent_changes": "changes",
    "get_commit_diff": "git",
}

TOOL_DESCRIPTIONS = {
    "query_metrics": "Read current metrics for one service: p95 latency, error ratio, and health.",
    "search_logs": "Read recent log records for one service, optionally only those containing some text.",
    "get_exceptions": "Read recent exceptions for one service.",
    "get_recent_changes": "List recent deploys and config changes for one service, with commit shas.",
    "get_commit_diff": "Read the diff of one commit listed by get_recent_changes.",
    "get_dependencies": "List what a service depends on, and notes from past incidents.",
}


def _service(services: tuple[str, ...]) -> Schema:
    """Known services are listed for the model."""
    listed = f"One of: {', '.join(services)}." if services else "The name of the service, as the alert gives it."
    return {"type": "string", "description": listed}


def _only_service(services: tuple[str, ...]) -> Schema:
    return tool_schema(["service"], service=_service(services))


def _with_query(description: str) -> Callable[[tuple[str, ...]], Schema]:
    return lambda services: tool_schema(
        ["service"], service=_service(services), query={"type": "string", "description": description}
    )


TOOL_PARAMETERS: dict[str, Any] = {
    "query_metrics": _with_query("Optional PromQL. Empty reads the service's own metrics."),
    "search_logs": _with_query("Optional text that each record must contain."),
    "get_exceptions": _only_service,
    "get_recent_changes": _only_service,
    "get_commit_diff": tool_schema(
        ["sha"], sha={"type": "string", "description": "Commit sha from get_recent_changes."}
    ),
    "get_dependencies": _only_service,
}


class _NotFound(Exception):
    pass


class _QueryRejected(Exception):
    pass


def _get(url: str, timeout: float = 2.0) -> Any:
    request = urllib.request.Request(url, headers=inject_headers(), method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read(2000).decode("utf-8", errors="replace")
        if exc.code == 404:
            raise _NotFound(detail) from exc
        if exc.code in {400, 422}:
            raise _QueryRejected(detail[:500]) from exc
        raise


class ServiceReader:
    """The sources of one run. A source that failed twice is not asked again."""

    def __init__(self, context: ToolContext) -> None:
        self.store = context.store
        self.system = context.system
        self.fail_sources = context.fail_sources
        self.offline = context.offline
        self.failures: dict[str, int] = {}

    def query_metrics(self, service: str, query: str = "") -> dict[str, Any]:
        return self._source("metrics", service, lambda: self._metrics(service, query))

    def search_logs(self, service: str, query: str = "") -> dict[str, Any]:
        return self._source("logs", service, lambda: self._logs(service, query))

    def get_exceptions(self, service: str) -> dict[str, Any]:
        return self._source("exceptions", service, lambda: self._exceptions(service))

    def get_recent_changes(self, service: str) -> dict[str, Any]:
        return self._source("changes", service, lambda: self._changes(service))

    def get_commit_diff(self, sha: str) -> dict[str, Any]:
        return self._source("git", None, lambda: self._diff(sha))

    def get_dependencies(self, service: str) -> dict[str, Any]:
        if not self._known(service):
            return self._unknown_service(service)
        if self.store is not None:
            edges = self.store.get_dependencies(service)
            notes = self.store.get_notes(service)
        else:
            edges = [
                {"service": source, "depends_on": target, "kind": kind}
                for source, target, kind in self.system.dependencies
                if source == service
            ]
            notes = []
        # A past cause is a label, not evidence for this incident.
        notes = [{key: value for key, value in row.items() if key != "cause"} for row in notes]
        return {"service": service, "dependencies": edges, "past_notes": notes}

    def _source(self, name: str, service: Optional[str], read: Callable[[], Any]) -> Any:
        if service is not None and not self._known(service):
            return self._unknown_service(service)
        if name in self.fail_sources or self.failures.get(name, 0) >= 2:
            return degraded(name, "did not answer")
        try:
            result = read()
        except _NotFound:
            return {"not_found": True, "source": name, "error": "no such record"}
        except _QueryRejected as exc:
            return {"source": name, "error": f"query rejected: {exc}"}
        except Exception as exc:  # noqa: BLE001 - an outage is a result the model must see
            self.failures[name] = self.failures.get(name, 0) + 1
            return degraded(name, type(exc).__name__)
        self.failures.pop(name, None)
        return result

    def _known(self, service: str) -> bool:
        """A system that lists no services accepts any name. The sources then say what they know."""
        return not self.system.services or service in self.system.services

    def _unknown_service(self, service: str) -> dict[str, Any]:
        listed = list(self.system.services)
        return {"not_found": True, "service": service, "error": f"no service named {service}", "services": listed}

    def _state(self) -> dict[str, Any]:
        """The offline records. Without any, the source is reported as degraded, as in an outage."""
        return load_object(self.system.offline_records, "offline_records")()

    def _records(self, key: str, service: str, url: str, query: str = "") -> list[Any]:
        rows = self._state().get(key) or [] if self.offline else _get(url).get("records")
        if not isinstance(rows, list):
            raise ValueError("source returned no record list")
        needle = query.strip().lower()
        return [
            row for row in rows if row.get("service") == service and (not needle or needle in str(row).lower())
        ]

    def _metrics(self, service: str, query: str) -> dict[str, Any]:
        if self.offline:
            target = self._state().get(service) or {}
            samples = [
                {"metric": f"{service}_{name}", "value": target[name]} for name in METRIC_NAMES if name in target
            ]
        else:
            selector = query or '{__name__=~"%s_(%s)"}' % (service, "|".join(METRIC_NAMES))
            url = f"{endpoints()['prometheus']}/api/v1/query?" + urllib.parse.urlencode({"query": selector})
            payload = _get(url)
            samples = [_sample(item) for item in payload["data"]["result"]]
        if not samples and not query:
            return {"not_found": True, "source": "metrics", "error": f"no metrics are recorded for {service}"}
        result = {"source": "metrics", "service": service, "samples": samples}
        return {**result, "query": query} if query else result

    def _logs(self, service: str, query: str) -> dict[str, Any]:
        urls = endpoints()
        base = urls["loki"] if urls["telemetry_profile"] == "full-telemetry" else urls["logs"]
        url = f"{base}/logs?" + urllib.parse.urlencode({"service": service, "query": query})
        return {"source": "logs", "service": service, "records": self._records("logs", service, url, query)}

    def _exceptions(self, service: str) -> dict[str, Any]:
        urls = endpoints()
        base = urls["glitchtip"] if urls["telemetry_profile"] == "full-telemetry" else urls["sentry"]
        url = f"{base}/exceptions?" + urllib.parse.urlencode({"service": service})
        return {"source": "exceptions", "service": service, "records": self._records("exceptions", service, url)}

    def _changes(self, service: str) -> dict[str, Any]:
        url = f"{endpoints()['changes']}/changes?" + urllib.parse.urlencode({"service": service})
        return {"source": "changes", "service": service, "records": self._records("changes", service, url)}

    def _diff(self, sha: str) -> dict[str, Any]:
        if self.offline:
            commit = (self._state().get("commits") or {}).get(sha)
            if commit is None:
                raise _NotFound(sha)
        else:
            commit = _get(f"{endpoints()['git']}/diff?" + urllib.parse.urlencode({"sha": sha}))
        return {"source": "git", "sha": sha, "diff": commit}


def _sample(item: dict[str, Any]) -> dict[str, Any]:
    if "metric" not in item:
        return {"value": item}
    labels = {key: value for key, value in item["metric"].items() if key not in {"__name__", "instance", "job"}}
    sample = {"metric": item["metric"].get("__name__") or "result", "value": (item.get("value") or [None, None])[1]}
    return {**sample, "labels": labels} if labels else sample


TOOLSET = Toolset(
    name="services",
    description="Metrics, logs, exceptions, changes, commits, and dependencies of named services over HTTP.",
    tools=reader_tools(ServiceReader, TOOL_DESCRIPTIONS, TOOL_PARAMETERS, TOOL_SOURCES),
)
