"""Scripted models, HTTP calls, and stored rows used by several test files."""

from __future__ import annotations

import importlib
import json
import os
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

import pytest

from incident_agent.investigation.llm import RoleModels
from tests.sample_system import LIBRARY


# What a model must never be able to call.
MUTATING_TOOLS = {
    "restart_service",
    "switch_search",
    "clear_index",
    "write_database",
    "restore_version",
    "release_records",
}

# Every action of the library may run. A service and the catalog that depends on it make two services.
POLICY = {"confidence_floor": 0.7, "cooldown_seconds": 30, "blast_radius": 2, "allowlist": list(LIBRARY.actions)}


def freezereplay_or_skip() -> Any:
    """The optional FreezeReplay. CI sets REQUIRE_FREEZEREPLAY where it installs it, so a skip there is a failure."""
    if os.environ.get("REQUIRE_FREEZEREPLAY") == "1":
        return importlib.import_module("freezereplay")
    return pytest.importorskip("freezereplay", reason="FreezeReplay is not installed, see requirements-recording.txt")


def text(content: str, **extra: Any) -> dict[str, Any]:
    return {"role": "assistant", "content": content, "tool_calls": [], **extra}


def tool(name: str, **arguments: Any) -> dict[str, Any]:
    call = {"id": f"call_{name}", "name": name, "arguments": arguments}
    return {"role": "assistant", "content": None, "tool_calls": [call]}


def together(*calls: dict[str, Any]) -> dict[str, Any]:
    """One reply that requests every tool of the given replies."""
    requested = [call for reply in calls for call in reply["tool_calls"]]
    return {"role": "assistant", "content": None, "tool_calls": [{**call, "id": f"call_{n}"} for n, call in enumerate(requested)]}


def diagnosis(**changes: Any) -> dict[str, Any]:
    body = {
        "service": "catalog",
        "symptom": "p95 latency spike",
        "cause_category": "stale_index",
        "evidence": ["ev-1"],
        "diagnosis": "catalog latency spiked because the new release misses the index (ev-1).",
        **changes,
    }
    return text(json.dumps(body))


class Script:
    """Replies in order. The last reply repeats. A callable or exception reply is run or raised."""

    provider = "freezereplay.mock"
    model_name = "mock-incident"

    def __init__(self, *replies: Any, tokens: int = 10) -> None:
        self.replies = list(replies)
        self.tokens = tokens
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def chat(
        self, messages: list[dict[str, Any]], use_tools: bool = True, time_limit: Optional[float] = None
    ) -> dict[str, Any]:
        with self._lock:
            index = min(len(self.requests), len(self.replies) - 1)
            self.requests.append({"messages": json.loads(json.dumps(messages)), "use_tools": use_tools, "time_limit": time_limit})
            reply = self.replies[index]
        if callable(reply):
            reply = reply(messages)
        if isinstance(reply, Exception):
            raise reply
        return {"message": json.loads(json.dumps(reply)), "usage": {"input_tokens": self.tokens, "output_tokens": 0}}


def models(**roles: Script) -> RoleModels:
    """A full set of roles that ends in a supported diagnosis unless a role is replaced."""
    defaults = {
        "assess": Script(text("Catalog latency is far above normal.")),
        "subagent": Script(text("The recent deploy matches the start of the alert.")),
        "lead": Script(text("I have enough evidence."), diagnosis()),
        "verifier": Script(tool("get_evidence", handle="ev-1"), text("supported")),
    }
    return RoleModels({**defaults, **roles})


def answer_metrics(monkeypatch: Any) -> None:
    """Live lookups have no server in tests. This one answers, so a diagnosis can cite ev-1."""
    from incident_agent.tools.services import ServiceReader

    reply = {"source": "metrics", "records": [{"name": "catalog_p95_latency_ms", "value": 2100.0}]}
    monkeypatch.setattr(ServiceReader, "query_metrics", lambda self, **_: dict(reply))


def http(
    method: str, url: str, body: Any = None, headers: Optional[dict[str, str]] = None
) -> tuple[int, Any, dict[str, str]]:
    data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            status, raw, received = response.status, response.read(), dict(response.headers)
    except urllib.error.HTTPError as exc:
        status, raw, received = exc.code, exc.read(), dict(exc.headers)
    decoded = raw.decode("utf-8")
    try:
        return status, json.loads(decoded), received
    except json.JSONDecodeError:
        return status, decoded, received


def run_together(count: int, work: Callable[[int], Any]) -> list[Any]:
    """Run work in threads that start at the same moment. Exceptions come back as results."""
    barrier = threading.Barrier(count)
    results: list[Any] = [None] * count

    def run(index: int) -> None:
        barrier.wait()
        try:
            results[index] = work(index)
        except Exception as exc:  # noqa: BLE001 - the caller checks the outcomes
            results[index] = exc

    threads = [threading.Thread(target=run, args=(index,)) for index in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    return results


def alert(alert_id: str = "A-1", key: str = "F-1", service: str = "catalog", **extra: Any) -> dict[str, Any]:
    return {"alert_id": alert_id, "fingerprint": key, "correlation_key": key, "service": service, "payload": {}, **extra}


def supported(store: Any, fault: str = "stale-index-after-release", key: str = "F-1", **changes: Any) -> dict[str, Any]:
    """An investigation with a verified diagnosis that waits for the remediator."""
    from tests.sample_app import FAULTS

    spec = FAULTS[fault]
    row = store.accept_alerts([alert(f"A-{key}", key, spec["service"])])[0]["investigation"]
    fields = {
        "status": "remediation_pending",
        "verdict": "supported",
        "confidence": 0.9,
        "cited_handles": ["ev-1"],
        "diagnosis": f"{spec['service']} {spec['symptom']} caused by {spec['cause']}",
        "diagnosis_detail": {"service": spec["service"], "cause_category": spec["cause_category"]},
        **changes,
    }
    return store.update_investigation(row["id"], **fields)


def policy(path: Path, mode: str, **changes: Any) -> Path:
    """A policy file for the library with the given mode, and any named changes."""
    values = {**POLICY, "mode": mode, **changes}
    lines = ["# A comment and an empty line are allowed.", ""]
    for name, value in values.items():
        if isinstance(value, list):
            lines += [f"{name}:", *(f"  - {item}" for item in value)]
        else:
            lines.append(f"{name}: {value}")
    target = path / "policy.yaml"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target
