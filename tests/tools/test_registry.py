"""The table of toolsets: what it refuses, what a setting adds, and what one run may call."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from incident_agent.shared.system import ConfigurationError
from incident_agent.tools import registry
from incident_agent.tools.base import MutationRejected, Tool, ToolContext, ToolError, Toolset, tool_schema
from incident_agent.tools.registry import RunTools, load_toolsets


def read_shelf(context: ToolContext, shelf: str) -> dict[str, Any]:
    if shelf == "broken":
        raise ConnectionError("refused")
    return {"source": "shelves", "shelf": shelf, "address": context.settings.get("SAMPLE_TOKEN", "none")}


SHELF = Tool("read_shelf", "Read one shelf.", tool_schema(["shelf"], shelf={"type": "string"}), "shelves", read_shelf)
SAMPLE = Toolset("sample", "Shelves of a library.", (SHELF,), settings=("SAMPLE_TOKEN",))
OWN = Toolset("evidence", "Stored results.", (Tool("get_evidence", "Read again.", tool_schema([]), "", lambda context: {}),))
NAME = "tests.tools.test_registry:SAMPLE"


@pytest.fixture(autouse=True)
def table(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("INCIDENT_TOOLSETS", raising=False)
    monkeypatch.setattr(registry, "BUILT_IN", (OWN,))


def test_a_toolset_of_another_package_needs_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ConfigurationError, match="no toolset named sample.*INCIDENT_TOOLSETS"):
        load_toolsets(["sample"])
    monkeypatch.setenv("INCIDENT_TOOLSETS", f" {NAME} ,")
    assert load_toolsets(["sample"]) == (SAMPLE, OWN)
    # Naming it in the setting offers it. Only the environment gives it to a run.
    assert load_toolsets([]) == (OWN,)


@pytest.mark.parametrize("name", ["no_such_module:TOOLSET", "tests.tools.test_registry:NOTHING", "tests.tools.test_registry:SHELF", "sample"])
def test_a_setting_that_names_no_toolset_stops_with_its_name(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv("INCIDENT_TOOLSETS", name)
    with pytest.raises(ConfigurationError, match="INCIDENT_TOOLSETS"):
        load_toolsets([])


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"effect": "write"}, "only reads"),
        ({"effect": ""}, "only reads"),
        ({"description": " "}, "no description"),
        ({"name": "Read Shelf"}, "name is not valid"),
        ({"parameters": {}}, "closed JSON schema"),
        ({"parameters": {**SHELF.schema(), "additionalProperties": True}}, "closed JSON schema"),
        ({"parameters": tool_schema(["other"], shelf={"type": "string"})}, "closed JSON schema"),
    ],
)
def test_a_tool_that_breaks_the_rules_is_refused_by_name(monkeypatch: pytest.MonkeyPatch, change: dict[str, Any], reason: str) -> None:
    tool = replace(SHELF, **change)
    monkeypatch.setattr(registry, "BUILT_IN", (OWN, replace(SAMPLE, tools=(tool,))))
    with pytest.raises(ConfigurationError, match=reason) as caught:
        load_toolsets(["sample"])
    assert tool.name in str(caught.value) and "sample" in str(caught.value)


def test_a_repeated_name_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry, "BUILT_IN", (OWN, SAMPLE, replace(SAMPLE, name="other")))
    with pytest.raises(ConfigurationError, match="sample and other both have a tool read_shelf"):
        load_toolsets(["sample", "other"])
    assert load_toolsets(["sample", "sample"]) == (SAMPLE, OWN)
    monkeypatch.setenv("INCIDENT_TOOLSETS", NAME)
    with pytest.raises(ConfigurationError, match="a toolset sample already exists"):
        load_toolsets([])


def test_a_run_calls_only_its_own_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    tools = RunTools([SAMPLE])
    assert tools.run({"name": "read_shelf", "arguments": {"shelf": "a"}}) == {"source": "shelves", "shelf": "a", "address": "none"}
    for name in ("get_evidence", "restore_version", ""):
        with pytest.raises(MutationRejected):
            tools.run({"name": name})
    for arguments in ({}, {"shelf": ""}, {"shelf": "a", "address": "http://other"}, ["a"]):
        with pytest.raises(ToolError):
            tools.run({"name": "read_shelf", "arguments": arguments})


def test_a_tool_that_fails_or_cannot_run_is_degraded() -> None:
    call = {"name": "read_shelf", "arguments": {"shelf": "broken"}}
    assert RunTools([SAMPLE]).run(call) == {"degraded": True, "source": "shelves", "error": "shelves source unavailable: ConnectionError"}
    missing = replace(SAMPLE, check=lambda context: "the program is not installed")
    result = RunTools([missing]).run(call)
    assert result["degraded"] and result["source"] == "shelves" and "not installed" in result["error"]
    broken = replace(SAMPLE, check=lambda context: 1 / 0)
    assert RunTools([broken]).run(call)["degraded"] is True


def test_a_result_never_holds_a_credential_of_the_toolset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAMPLE_TOKEN", "a-secret-value")
    assert RunTools([SAMPLE]).run({"name": "read_shelf", "arguments": {"shelf": "a"}})["address"] == "[removed]"
