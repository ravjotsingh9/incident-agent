"""The interface that other packages rely on: light to import, and never changed by accident."""

from __future__ import annotations

import importlib
import inspect
import json
import re
import subprocess
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional, Union, get_args, get_origin

import pytest

import incident_agent
import incident_agent.api
from incident_agent.api import investigation
from tests.helpers import models

FOLDER = Path(incident_agent.api.__file__).parent
MODULES = sorted(path.stem for path in FOLDER.glob("*.py") if path.stem != "__init__")
RECORD = Path(__file__).with_name("public_interface.json")
HEAVY = ("freezereplay", "opentelemetry.sdk", "opentelemetry.exporter", "psycopg", "psycopg_pool", "fastmcp")


@pytest.mark.parametrize("name", MODULES)
def test_importing_a_module_loads_nothing_heavy(name: str) -> None:
    command = f"import sys, incident_agent.api.{name}; print(*sorted(sys.modules))"
    done = subprocess.run([sys.executable, "-c", command], capture_output=True, text=True, check=True)
    loaded = done.stdout.split()
    assert f"incident_agent.api.{name}" in loaded
    assert [item for item in loaded if f"{item}.".startswith(tuple(f"{heavy}." for heavy in HEAVY))] == []


class Shown:
    """An annotation that a signature prints as the given text."""

    def __init__(self, text: str) -> None:
        self.text = text

    def __repr__(self) -> str:
        return self.text


def type_text(value: Any) -> str:
    """The text of a type. Python 3.14 and newer print each union as `str | None`, so this function writes the unions."""
    if value is ...:
        return "..."
    if isinstance(value, list):
        return f"[{', '.join(map(type_text, value))}]"
    members = get_args(value)
    if get_origin(value) in (Union, types.UnionType):
        others = [type_text(member) for member in members if member is not types.NoneType]
        if len(members) == 2 and len(others) == 1:
            return f"typing.Optional[{others[0]}]"
        return f"typing.Union[{', '.join(map(type_text, members))}]"
    if members:
        return f"{repr(value).partition('[')[0]}[{', '.join(map(type_text, members))}]"
    if not isinstance(value, type):
        return repr(value)
    return value.__qualname__ if value.__module__ == "builtins" else f"{value.__module__}.{value.__qualname__}"


def shown(annotation: Any) -> Any:
    """A quoted annotation prints the same on each version. Only a type such as `dict[str, Any]` keeps the prefix `typing.`."""
    if annotation is inspect.Signature.empty or isinstance(annotation, str):
        return annotation
    text = type_text(annotation)
    return Shown(text if isinstance(annotation, types.GenericAlias) else text.replace("typing.", ""))


def signature(value: Any) -> str:
    """The same on each Python version, and without the parts of a default that differ in each process: an address, or a new identifier."""
    found = inspect.signature(value)
    parameters = [item.replace(annotation=shown(item.annotation)) for item in found.parameters.values()]
    text = str(found.replace(parameters=parameters, return_annotation=shown(found.return_annotation)))
    return re.sub(r" at 0x[0-9a-f]+|(?<=-)[0-9a-f]{12}(?=')", "", text)


def describe(value: Any) -> Any:
    """What a caller can rely on: a signature, the public members of a class, or the type of a constant."""
    if not inspect.isclass(value):
        return signature(value) if callable(value) else type(value).__name__
    members = {
        name: signature(member) if inspect.isfunction(member) else "property"
        for name, member in inspect.getmembers(value)
        if not name.startswith("_") and (inspect.isfunction(member) or isinstance(member, property)) and _is_ours(member)
    }
    try:
        call = signature(value)
    except ValueError:
        call = "()"
    return {"call": call, **members}


def _is_ours(member: Any) -> bool:
    function = member.fget if isinstance(member, property) else member
    return function.__module__.startswith("incident_agent")


def current() -> dict[str, Any]:
    found = {}
    for name in MODULES:
        module = importlib.import_module(f"incident_agent.api.{name}")
        found[name] = {item: describe(getattr(module, item)) for item in sorted(module.__all__)}
    return found


def test_the_interface_equals_its_record() -> None:
    """Below 1.0 a removed or changed name needs a new minor version, and then a new record.

    To write the record: python -m tests.api.test_public_interface
    """
    recorded = json.loads(RECORD.read_text(encoding="utf-8"))
    assert recorded["version"] == minor_version(), "the minor version changed, so write the record again"
    assert recorded["names"] == current(), "the public interface changed; see the text of this test"


def test_a_removed_or_changed_name_differs_from_the_record(monkeypatch: pytest.MonkeyPatch) -> None:
    module = importlib.import_module("incident_agent.api.storage")
    recorded = json.loads(RECORD.read_text(encoding="utf-8"))["names"]
    monkeypatch.setattr(module, "build_store", lambda dsn: dsn)
    assert current() != recorded
    monkeypatch.undo()
    monkeypatch.setattr(module, "__all__", ["MemoryStore"])
    assert current() != recorded


# The annotations of the first two functions are types, and those of the last one are text.
@pytest.mark.parametrize(("module", "name", "parameter", "change"), [
    ("local", "process_one", "worker_id", {"name": "renamed"}),
    ("local", "process_one", "worker_id", {"default": "other"}),
    ("local", "process_one", "worker_id", {"default": inspect.Parameter.empty}),
    ("local", "process_one", "worker_id", {"annotation": str}),
    ("local", "process_one", "worker_id", {"annotation": Optional[int]}),
    ("local", "process_one", "worker_id", {"annotation": inspect.Parameter.empty}),
    ("local", "process_one", None, {"return_annotation": dict[str, Any]}),
    ("local", "process_one", None, {"return_annotation": Optional[dict[str, int]]}),
    ("investigation", "run_with_capture", "investigation_id", {"annotation": int}),
    ("investigation", "run_with_capture", "investigation_id", {"annotation": Optional[str]}),
    ("investigation", "run_with_capture", "run", {"annotation": Callable[[], int]}),
    ("investigation", "run_with_capture", None, {"return_annotation": int}),
    ("investigation", "missing_credentials", "provider", {"name": "renamed"}),
    ("investigation", "missing_credentials", "provider", {"default": "other"}),
    ("investigation", "missing_credentials", "provider", {"annotation": "str"}),
    ("investigation", "missing_credentials", "provider", {"annotation": "Optional[int]"}),
    ("investigation", "missing_credentials", None, {"return_annotation": "str"}),
])
def test_each_changed_part_of_a_signature_differs_from_the_record(
    monkeypatch: pytest.MonkeyPatch, module: str, name: str, parameter: Optional[str], change: dict[str, Any],
) -> None:
    recorded = json.loads(RECORD.read_text(encoding="utf-8"))["names"]
    offered = importlib.import_module(f"incident_agent.api.{module}")
    old = inspect.signature(getattr(offered, name))

    def replacement() -> None: ...

    monkeypatch.setattr(offered, name, replacement)
    monkeypatch.setattr(replacement, "__signature__", old, raising=False)
    assert current() == recorded, "a copy with no change must equal the record"
    if parameter is None:
        new = old.replace(**change)
    else:
        assert parameter in old.parameters
        parts = [item.replace(**change) if item.name == parameter else item for item in old.parameters.values()]
        new = old.replace(parameters=parts)
    monkeypatch.setattr(replacement, "__signature__", new)
    assert current() != recorded


@pytest.mark.parametrize(("annotation", "text"), [
    (Optional[str], "Optional[str]"),
    (str | None, "Optional[str]"),
    (Union[int, str], "Union[int, str]"),
    (int | str | None, "Union[int, str, NoneType]"),
    (dict[str, Any], "dict[str, typing.Any]"),
    (dict[str, Optional[int]], "dict[str, typing.Optional[int]]"),
    (Optional[dict[str, Any]], "Optional[dict[str, Any]]"),
    (Callable[[int | None], str], "collections.abc.Callable[[typing.Optional[int]], str]"),
    (tuple[int, ...], "tuple[int, ...]"),
    (int, "int"),
    (None, "None"),
    ("Optional[str]", "Optional[str]"),
])
def test_a_type_has_the_same_text_on_each_python_version(annotation: Any, text: str) -> None:
    assert str(shown(annotation)) == text


def test_a_caller_can_read_the_failure_and_the_latest_diagnosis_of_a_runtime() -> None:
    """The record holds no attribute that a constructor sets, so these two are named here."""
    runtime = investigation.InvestigationRuntime({"id": "t", "service": "s", "prompt": "p"}, llm=object(), environment=investigation.KUBERNETES)
    assert runtime.failure is None and runtime.proposed is None


def minor_version() -> str:
    return incident_agent.__version__.rpartition(".")[0]


if __name__ == "__main__":
    RECORD.write_text(json.dumps({"version": minor_version(), "names": current()}, indent=1) + "\n", encoding="utf-8")


@pytest.mark.usefixtures("freezereplay")
def test_a_run_can_be_captured_through_the_public_interface(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAPTURE_DIR", str(tmp_path))
    task = {"id": "t", "service": "catalog", "prompt": "The catalog is slow."}
    runtime = investigation.InvestigationRuntime(task, llm=models(), replay=False, offline=True)
    answer = investigation.run_with_capture(runtime.run, task, "inv-1")
    capture = json.loads(investigation.live_capture_path("inv-1").read_text(encoding="utf-8"))
    assert (capture["task"]["id"], capture["final_answer"]) == ("t", answer) and "catalog" in answer
