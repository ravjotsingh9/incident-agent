"""A toolset of another package works in a real investigation, and only when the setting names it."""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from incident_agent.investigation.environment import environment_of
from incident_agent.investigation.investigation import InvestigationRuntime
from incident_agent.shared.system import ConfigurationError
from incident_agent.storage.store import MemoryStore
from incident_agent.tools.evidence import RESULT_LIMIT
from tests.helpers import Script, diagnosis, models, text, tool
from tests.sample_system import LIBRARY

PACKAGE = """
from incident_agent.tools.base import Tool, Toolset, tool_schema

def read_shelf(context, shelf):
    return {"source": "shelves", "books": [f"{shelf} book {n}" for n in range(1000)]}

TOOLSET = Toolset(
    "shelves", "Shelves of a library.",
    (Tool("read_shelf", "Read one shelf.", tool_schema(["shelf"], shelf={"type": "string"}), "shelves", read_shelf),),
)
"""
ENVIRONMENT = replace(environment_of(LIBRARY), toolsets=("shelves",), first_lookups=lambda look, task, service: None)


@pytest.fixture(autouse=True)
def installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    (tmp_path / "library_tools").mkdir()
    (tmp_path / "library_tools" / "__init__.py").write_text(PACKAGE, encoding="utf-8")
    monkeypatch.syspath_prepend(tmp_path)
    monkeypatch.delenv("INCIDENT_TOOLSETS", raising=False)
    yield
    sys.modules.pop("library_tools", None)


def investigate(*calls: Any) -> tuple[Script, MemoryStore]:
    lead, store = Script(*calls, text("Enough."), diagnosis()), MemoryStore(system=LIBRARY)
    task = {"id": "t", "service": "catalog", "prompt": "The catalog is slow."}
    InvestigationRuntime(
        task, llm=models(lead=lead), store=store, investigation_id="i", replay=False, system=LIBRARY, environment=replace(ENVIRONMENT)
    ).run()
    return lead, store


def test_its_tools_follow_the_rules_of_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INCIDENT_TOOLSETS", "library_tools:TOOLSET")
    lead, store = investigate(tool("read_shelf", shelf="a"), tool("query_metrics", service="catalog"))
    replies = [message["content"] for message in lead.requests[-1]["messages"] if message["role"] == "tool"]
    assert replies[0]["truncated"] and len(replies[0]["result"]) == RESULT_LIMIT
    assert len(store.get_evidence("i", replies[0]["handle"])["payload"]["books"]) == 1000
    # `services` is a toolset of core, but this environment does not name it.
    assert replies[1]["refused"] is True and replies[1]["allowed_tools"] == ["read_shelf", "get_evidence"]


def test_installed_without_the_setting_it_is_not_loaded() -> None:
    assert replace(ENVIRONMENT, toolsets=("services",)).read_only_tools[0] == "query_metrics"
    with pytest.raises(ConfigurationError, match="no toolset named shelves"):
        investigate()
    assert "library_tools" not in sys.modules
