"""Contract tests for every read-only tool, live over HTTP and offline."""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterator
from urllib.parse import parse_qs, urlparse

import pytest

from incident_agent.investigation.environment import environment_of
from incident_agent.shared.system import System, load_system
from incident_agent.storage.store import MemoryStore
from incident_agent.tools import services
from incident_agent.tools.base import MutationRejected, ToolError
from incident_agent.tools.evidence import RESULT_LIMIT, page
from incident_agent.tools.registry import RunTools
from tests.helpers import MUTATING_TOOLS
from tests.sample_app import inject_fault
from tests.sample_services import start_stack, stop_stack
from tests.sample_system import LIBRARY


def service_tools(system: System | None = None, **options: Any) -> RunTools:
    system = system or load_system()
    environment = environment_of(system)
    return RunTools(environment.loaded, system=system, known_services=environment.services, **options)


def call(tools: RunTools, name: str, **arguments: Any) -> Any:
    return tools.run({"name": name, "arguments": arguments})


@pytest.fixture
def prometheus(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Answers like Prometheus for the two scraped services."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            query = parse_qs(urlparse(self.path).query)["query"][0]
            self.server.queries.append(query)
            code, body = 200, {"status": "success", "data": {"resultType": "vector", "result": []}}
            if query == "rate(":
                code, body = 400, {"status": "error", "error": "unclosed left parenthesis"}
            for service in ("catalog", "loans"):
                if service in query:
                    body["data"]["result"] = [{"metric": {"__name__": f"{service}_p95_ms", "job": service}, "value": [1, "420"]}]
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_: Any) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.queries = []
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    monkeypatch.setenv("PROMETHEUS_URL", f"http://127.0.0.1:{server.server_address[1]}")
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def stack(prometheus: Any) -> Iterator[Any]:
    running = start_stack()
    yield running
    stop_stack(running)


@pytest.mark.parametrize("offline", [True, False])
def test_every_source_returns_the_requested_service(stack: Any, offline: bool) -> None:
    inject_fault("stale-index-after-release")
    tools = service_tools(offline=offline)
    metrics = call(tools, "query_metrics", service="catalog")
    assert {row["metric"] for row in metrics["samples"]} >= {"catalog_p95_ms"}
    assert any(float(row["value"]) == 420 for row in metrics["samples"])
    logs = call(tools, "search_logs", service="catalog")["records"]
    assert "index miss storm" in logs[0]["message"]
    assert call(tools, "search_logs", service="catalog", query="MISS")["records"] == logs
    assert call(tools, "search_logs", service="catalog", query="absent")["records"] == []
    assert call(tools, "search_logs", service="loans")["records"] == []
    assert call(tools, "get_exceptions", service="catalog")["records"]
    [change] = call(tools, "get_recent_changes", service="catalog")["records"]
    assert "key prefix" in call(tools, "get_commit_diff", sha=change["commit_sha"])["diff"]["diff"]


@pytest.mark.parametrize("offline", [True, False])
def test_unknown_service_and_commit_are_not_found(stack: Any, offline: bool) -> None:
    inject_fault("stale-index-after-release")
    tools = service_tools(offline=offline)
    for name in ("query_metrics", "search_logs", "get_exceptions", "get_recent_changes", "get_dependencies"):
        result = call(tools, name, service="inventory")
        assert result["not_found"] is True
        assert "420" not in json.dumps(result)
    result = call(tools, "get_commit_diff", sha="deadbeef")
    assert result["not_found"] is True and "key prefix" not in json.dumps(result)


@pytest.mark.parametrize(("profile", "port"), [(None, 1), ("basic", 1), ("laptop", 1), ("full-telemetry", 2)])
def test_the_profile_chooses_the_source_of_logs_and_exceptions(monkeypatch: pytest.MonkeyPatch, profile: str | None, port: int) -> None:
    monkeypatch.delenv("TELEMETRY_PROFILE", raising=False)
    if profile:
        monkeypatch.setenv("TELEMETRY_PROFILE", profile)
    for number, names in enumerate((("LOGS_URL", "SENTRY_URL"), ("LOKI_URL", "GLITCHTIP_URL")), 1):
        for name in names:
            monkeypatch.setenv(name, f"http://127.0.0.1:{number}")
    asked: list[str] = []
    monkeypatch.setattr(services, "_get", lambda url: asked.append(url) or {"records": []})
    for name in ("search_logs", "get_exceptions"):
        call(service_tools(), name, service="catalog")
    assert len(asked) == 2 and all(url.startswith(f"http://127.0.0.1:{port}/") for url in asked)


def test_metrics_query_names_the_requested_service(stack: Any, prometheus: Any) -> None:
    result = call(service_tools(), "query_metrics", service="loans")
    assert prometheus.queries == ['{__name__=~"loans_(p95_ms|error_ratio|healthy)"}']
    assert {row["metric"] for row in result["samples"]} == {"loans_p95_ms"}
    assert call(service_tools(), "query_metrics", service="records")["not_found"] is True


def test_rejected_query_returns_the_query_error(stack: Any) -> None:
    inject_fault("stale-index-after-release")
    result = call(service_tools(), "query_metrics", service="catalog", query="rate(")
    assert "unclosed left parenthesis" in result["error"]
    assert "degraded" not in result and "samples" not in result


def test_source_outage_is_degraded_and_never_simulated() -> None:
    inject_fault("stale-index-after-release")
    tools = service_tools()
    for name, arguments in (
        ("query_metrics", {"service": "catalog"}),
        ("search_logs", {"service": "catalog"}),
        ("get_exceptions", {"service": "catalog"}),
        ("get_recent_changes", {"service": "catalog"}),
        ("get_commit_diff", {"sha": "a1b2c3d4e5f6"}),
    ):
        for _ in range(3):
            result = call(tools, name, **arguments)
            assert result["degraded"] is True and set(result) == {"degraded", "source", "error"}


def test_dependencies_do_not_reveal_past_causes() -> None:
    result = call(service_tools(store=MemoryStore()), "get_dependencies", service="catalog")
    assert {row["depends_on"] for row in result["dependencies"]} == {"loans", "index", "records"}
    assert result["past_notes"] and all("cause" not in row for row in result["past_notes"])


def test_long_result_is_marked_and_can_be_read_to_the_end() -> None:
    store = MemoryStore()
    store.ensure_investigation("inv-1", "catalog")
    short = {"text": "a" * 900}
    long = {"text": "".join(chr(97 + n % 26) for n in range(11_000))}
    store.add_evidence("inv-1", "search_logs", {}, short, "s")
    store.add_evidence("inv-1", "search_logs", {}, long, "l")
    tools = service_tools(store=store, investigation_id="inv-1")
    assert call(tools, "get_evidence", handle="ev-1")["result"] == short
    first = page(long)
    assert first["truncated"] and "Truncated" in first["note"] and len(first["result"]) == RESULT_LIMIT >= 4000
    collected, offset = first["result"], first["next_offset"]
    while offset is not None:
        part = call(tools, "get_evidence", handle="ev-2", offset=offset)
        collected += part["result"]
        offset = part.get("next_offset")
    assert json.loads(collected) == long
    assert len(store.list_evidence("inv-1")) == 2


@pytest.mark.parametrize(
    ("name", "arguments"),
    [("get_evidence", {}), ("get_evidence", {"handle": "ev-9"}), ("get_evidence", {"handle": "ev-1", "offset": -1}),
     ("search_logs", {}), ("search_logs", {"service": "catalog", "limit": 5}), ("get_commit_diff", {"sha": ""})],
)
def test_invalid_calls_return_an_error_to_the_model(name: str, arguments: Any) -> None:
    store = MemoryStore()
    store.ensure_investigation("inv-1", "catalog")
    store.add_evidence("inv-1", "search_logs", {}, {}, "s")
    with pytest.raises(ToolError):
        call(service_tools(store=store, investigation_id="inv-1"), name, **arguments)


def test_mutating_tools_are_refused_and_never_advertised() -> None:
    for name in MUTATING_TOOLS | {"", "delete_cluster"}:
        with pytest.raises(MutationRejected):
            call(service_tools(), name)
        assert name not in environment_of(LIBRARY).read_only_tools


def test_evidence_schema_requires_a_handle() -> None:
    schemas = {row["function"]["name"]: row["function"]["parameters"] for row in environment_of(LIBRARY).schemas()}
    assert schemas["get_evidence"]["required"] == ["handle"]
    assert set(schemas["get_evidence"]["properties"]) == {"handle", "offset"}
    assert schemas["get_commit_diff"]["required"] == ["sha"]
    for name in ("query_metrics", "search_logs", "get_exceptions", "get_recent_changes", "get_dependencies"):
        assert schemas[name]["required"] == ["service"]


def test_a_system_without_services_accepts_any_name_and_asks_for_no_category(stack: Any) -> None:
    environment = environment_of(System())
    listed = {row["function"]["name"]: row["function"]["parameters"] for row in environment.schemas()}
    assert "One of" not in json.dumps(listed) and "catalog" not in json.dumps(listed)
    assert "cause_category" not in environment.diagnosis_prompt and "four keys" in environment.diagnosis_reprompt
    tools = service_tools(system=System())
    assert call(tools, "query_metrics", service="loans")["samples"]
    assert call(tools, "get_dependencies", service="anything")["dependencies"] == []


def test_offline_without_records_is_degraded() -> None:
    result = call(service_tools(offline=True, system=LIBRARY), "search_logs", service="catalog")
    assert result["degraded"] is True
    assert call(service_tools(offline=True, system=LIBRARY), "search_logs", service="inventory")["services"] == list(LIBRARY.services)


def test_offline_records_come_from_the_function_that_the_system_names() -> None:
    system = replace(LIBRARY, offline_records="tests.tools.test_services:library_records")
    tools = service_tools(offline=True, system=system)
    assert call(tools, "query_metrics", service="catalog")["samples"] == [{"metric": "catalog_p95_ms", "value": 900}]
    assert call(tools, "search_logs", service="catalog", query="INDEX")["records"] == [{"service": "catalog", "message": "index is old"}]
    assert call(tools, "get_commit_diff", sha="none")["not_found"] is True


def library_records() -> dict[str, Any]:
    return {"catalog": {"p95_ms": 900}, "logs": [{"service": "catalog", "message": "index is old"}, {"service": "loans", "message": "index"}]}
