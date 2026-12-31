"""What every tool of core promises. A new toolset fails here until it has an example of each tool."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from typing import Any

import pytest

from incident_agent.storage.store import MemoryStore
from incident_agent.tools import registry
from incident_agent.tools.base import Tool, ToolError, Toolset, tool_schema
from incident_agent.tools.kubernetes.cache_probe import CACHE_REPLY_LIMIT
from incident_agent.tools.kubernetes.toolset import ClusterAccess
from incident_agent.tools.registry import RunTools, problems
from incident_agent.tools.text import STORED_LIMIT
from tests.sample_system import LIBRARY
from tests.tools.cluster import sample_profile

SECRET = "a-credential-of-the-toolset"
LONG = "x" * (STORED_LIMIT * 2)
OBJECT = {"namespace": "shop", "kind": "pod", "name": "web"}
# One correct call for each tool.
EXAMPLES: dict[str, dict[str, dict[str, Any]]] = {
    "evidence": {"get_evidence": {"handle": "ev-1"}},
    "services": {
        "query_metrics": {"service": "catalog"},
        "search_logs": {"service": "catalog"},
        "get_exceptions": {"service": "catalog"},
        "get_recent_changes": {"service": "catalog"},
        "get_commit_diff": {"sha": "a1b2c3d4e5f6"},
        "get_dependencies": {"service": "catalog"},
    },
    "kubernetes": {
        "list_resources": {"kinds": "pods", "namespace": "shop"},
        "get_resource": OBJECT,
        "describe_resource": OBJECT,
        "get_events": {"namespace": "shop"},
        "list_recent_changes": {"namespace": "shop"},
        "check_pods": {"namespace": "shop"},
        "check_cache_login": {"pod": "cache", "namespace": "shop"},
        "get_pod_logs": {"pod": "web", "namespace": "shop"},
    },
    "telemetry-mcp": {
        "query_metrics": {"query": "up"},
        "get_firing_alerts": {},
        "search_logs": {"query": "{}"},
        "list_traced_services": {},
        "get_traces": {"service": "web"},
        "get_service_dependencies": {},
    },
}


def down(*_: Any) -> Any:
    raise ConnectionError(f"refused with {SECRET}")


def connections(toolset: str, answer: Any) -> dict[str, Any]:
    def command(arguments: list[str]) -> Any:
        return subprocess.CompletedProcess(arguments, 0, answer(), "")

    made = {
        "kubernetes": ClusterAccess(command, lambda pod, namespace: answer()[:CACHE_REPLY_LIMIT]),
        "telemetry-mcp": sample_profile(lambda server, name, arguments: answer()),
    }
    return {toolset: made[toolset]} if toolset in made else {}


def broken_promises(toolset: Toolset, calls: dict[str, dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> list[str]:
    found = [f"{tool.name}: {reason}" for tool in toolset.tools for reason in problems(tool)]
    if set(calls) != {tool.name for tool in toolset.tools}:
        return [*found, "not every tool has an example"]
    store = MemoryStore(system=LIBRARY)
    store.ensure_investigation("i", "catalog")
    store.add_evidence("i", "search_logs", {}, {"text": "stored"}, "s")
    options = {"store": store, "investigation_id": "i", "system": LIBRARY, "known_services": LIBRARY.services}
    for name in toolset.settings:
        monkeypatch.setenv(name, SECRET)
    for tool in toolset.tools:
        call = {"name": tool.name, "arguments": calls[tool.name]}
        try:
            RunTools([toolset], connections=connections(toolset.name, lambda: "ok"), **options).run(
                {**call, "arguments": {**calls[tool.name], "server": "http://other"}}
            )
            found.append(f"{tool.name}: it accepts an address from the model")
        except ToolError:
            pass
        large = RunTools([toolset], connections=connections(toolset.name, lambda: LONG), **options).run(call)
        if not isinstance(large, dict) or len(json.dumps(large)) > STORED_LIMIT + 2000:
            found.append(f"{tool.name}: its result is not a limited object")
        failed = RunTools([toolset], connections=connections(toolset.name, down), **options).run(call)
        if tool.source and tool.name != "get_dependencies" and not (isinstance(failed, dict) and failed.get("source") == tool.source and failed.get("error")):
            found.append(f"{tool.name}: a source that is down is not reported")
        # Only a declared setting can be told from any other text of a source.
        if toolset.settings and SECRET in json.dumps([large, failed]):
            found.append(f"{tool.name}: its result holds a credential")
    return found


@pytest.mark.parametrize("toolset", registry.BUILT_IN, ids=lambda toolset: toolset.name)
def test_every_tool_of_core_keeps_the_contract(toolset: Toolset, monkeypatch: pytest.MonkeyPatch) -> None:
    assert broken_promises(toolset, EXAMPLES.get(toolset.name, {}), monkeypatch) == []


def test_the_contract_finds_a_broken_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    schema = tool_schema(["shelf"], shelf={"type": "string"})
    good = Tool("read_shelf", "Read one shelf.", schema, "shelves", lambda context, shelf: down())
    sample, calls = Toolset("sample", "Shelves.", (good,), settings=("SAMPLE_TOKEN",)), {"read_shelf": {"shelf": "a"}}

    def check(**changes: Any) -> str:
        return " ".join(broken_promises(replace(sample, tools=(replace(good, **changes),)), calls, monkeypatch))

    assert check() == ""
    assert "no description" in check(description="")
    assert "only reads" in check(effect="write")
    assert "closed JSON schema" in check(parameters={**schema, "additionalProperties": True})
    assert "accepts an address" in check(parameters=tool_schema(["shelf"], shelf={"type": "string"}, server={"type": "string"}), run=lambda context, **_: {"source": "shelves", "error": "x"})
    assert "not a limited object" in check(run=lambda context, shelf: {"source": "shelves", "error": "x", "text": LONG})
    assert "not a limited object" in check(run=lambda context, shelf: "text")
    assert "is not reported" in check(run=lambda context, shelf: {"books": []})
    # The registry removes the value of a setting whose name says that it is a credential. Any other name fails here.
    repeats = (replace(good, run=lambda context, shelf: {"source": "shelves", "error": SECRET}),)
    assert broken_promises(replace(sample, tools=repeats), calls, monkeypatch) == []
    unnamed = replace(sample, tools=repeats, settings=("SAMPLE_LOGIN",))
    assert "holds a credential" in broken_promises(unnamed, calls, monkeypatch)[0]
    assert broken_promises(sample, {}, monkeypatch) == ["not every tool has an example"]
