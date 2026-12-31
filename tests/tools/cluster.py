"""A Kubernetes cluster and its telemetry servers without either, and models that investigate it."""

from __future__ import annotations

import json
import re
from typing import Any

from incident_agent.tools.kubernetes.cache_probe import ping_cache
from incident_agent.tools.kubernetes.environment import KUBERNETES
from incident_agent.tools.kubernetes.toolset import ClusterAccess
from incident_agent.tools.registry import RunTools
from incident_agent.tools.telemetry_mcp import TelemetryProfile
from tests.helpers import Script, models, text, together, tool


def sample_profile(ask: Any) -> TelemetryProfile:
    return TelemetryProfile(
        base_url="",
        lookups={
            "query_metrics": ("metrics-server", "query"),
            "get_firing_alerts": ("metrics-server", "alerts"),
            "search_logs": ("log-server", "search"),
            "list_traced_services": ("trace-server", "services"),
            "get_traces": ("trace-server", "traces"),
            "get_service_dependencies": ("trace-server", "graph"),
        },
        error=re.compile("server error"),
        log_line=re.compile(r"\[([^\]]+)\] \[([^\]]*=[^\]]*)\] (.*)"),
        minutes_argument="minutes",
        ask=ask,
    )


def cluster_tools(command: Any, ask: Any, ping: Any = ping_cache) -> RunTools:
    connections = {"kubernetes": ClusterAccess(command, ping), "telemetry-mcp": sample_profile(ask)}
    return RunTools(KUBERNETES.loaded, investigation_id="inv-1", connections=connections)


def cluster_diagnosis(**changes: Any) -> dict[str, Any]:
    body = {
        "service": "Service/search",
        "symptom": "search requests fail",
        "evidence": ["ev-3"],
        "diagnosis": "The service search in namespace hotel selects no pods because its selector is wrong (ev-3).",
        **changes,
    }
    return text(json.dumps(body))


def read_required(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """A verifier that reads everything it was told to read."""
    return together(*(tool("get_evidence", handle=handle) for handle in json.loads(messages[1]["content"])["must_read"]))


def checked(**answers: str) -> dict[str, Any]:
    body = {"reason": "The selector matches no pod.", "failing": "yes", "starts_here": "yes", "explains": "yes", **answers}
    return text(json.dumps(body))


def cluster_models(**roles: Script) -> Any:
    defaults = {
        "lead": Script(text("I have enough evidence."), cluster_diagnosis()),
        "verifier": Script(read_required, checked()),
    }
    return models(**{**defaults, **roles})
