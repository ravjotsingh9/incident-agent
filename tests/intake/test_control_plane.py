"""Webhook acceptance, correlation, resolved alerts, and response codes."""

from __future__ import annotations

import socket
import time
from typing import Any, Iterator, Optional

import pytest

from incident_agent.intake.control_plane import ControlPlaneHandler, serve_control_plane
from incident_agent.shared.httpapi import serve, server_url, start_in_thread
from tests.helpers import http, supported


def start_control_plane(store: Any, host: str = "127.0.0.1") -> Any:
    server = serve_control_plane(host, 0, store=store)
    start_in_thread(server)
    return server


@pytest.fixture
def api(store: Any) -> Iterator[tuple[str, Any]]:
    server = start_control_plane(store)
    yield server_url(server), store
    server.shutdown()
    server.server_close()


def entry(
    name: str, starts_at: str = "2026-12-22T16:05:02Z", service: str = "catalog", **extra: Any
) -> dict[str, Any]:
    labels = {"alertname": name, "service": service} if service else {"alertname": name}
    return {"fingerprint": f"fp-{name}", "startsAt": starts_at, "labels": labels, **extra}


def test_every_alert_in_a_payload_is_stored(api: Any) -> None:
    url, store = api
    code, body, _ = http("POST", url + "/webhooks/alerts", {"alerts": [entry("A"), entry("B")]})
    assert (code, body["duplicate"], len(body["investigation_ids"])) == (202, False, 1)
    assert http("POST", url + "/webhooks/alerts", {"alerts": [entry("A"), entry("B")]})[1]["duplicate"] is True
    assert [row["alert_name"] for row in store.alerts_for(body["investigation_id"])] == ["A", "B"]


@pytest.mark.parametrize("services", [1, 2000])
def test_a_large_group_is_stored_as_a_whole(api: Any, services: int) -> None:
    url, store = api
    count = 2000
    rows = [entry(f"A{index}", service=f"service-{index % services}") for index in range(count)]
    code, body, _ = http("POST", url + "/webhooks/alerts", {"alerts": rows})
    assert (code, body["duplicate"], len(body["investigation_ids"])) == (202, False, services)
    stored = [row["alert_name"] for opened in body["investigation_ids"] for row in store.alerts_for(opened)]
    assert sorted(stored) == sorted(f"A{index}" for index in range(count))


def test_a_group_over_the_limit_is_refused_as_a_whole(api: Any) -> None:
    url, store = api
    code, body, _ = http("POST", url + "/webhooks/alerts", {"alerts": [entry(f"A{index}") for index in range(2001)]})
    assert (code, body["error"]) == (400, "alerts is limited to 2000 entries")
    assert store.list_investigations() == []


def test_alerts_join_the_open_investigation_of_their_service(api: Any) -> None:
    url, store = api
    send = lambda *rows: http("POST", url + "/webhooks/alerts", {"alerts": list(rows)})[1]["investigation_id"]  # noqa: E731
    first = send(entry("A"))
    # A later alert joins at any stage before the investigation closes.
    store.update_investigation(first, status="awaiting_approval")
    assert send(entry("B")) == first
    assert send(entry("C", service="loans")) != first
    store.update_investigation(first, status="closed")
    assert send(entry("D")) != first
    # Alerts that name no service have nothing in common.
    assert send(entry("E", service="")) != send(entry("F", service=""))


def test_an_investigation_is_resolved_only_when_all_its_alerts_are(api: Any) -> None:
    url, store = api
    opened = http("POST", url + "/webhooks/alerts", {"alerts": [entry("A"), entry("B")]})[1]["investigation_id"]
    for name, expected in (("A", "firing"), ("B", "resolved")):
        http("POST", url + "/webhooks/alerts", {"alerts": [entry(name, status="resolved")]})
        assert store.get_investigation(opened)["alert_state"] == expected
    http("POST", url + "/webhooks/alerts", {"alerts": [entry("A", "2026-12-22T17:00:00Z")]})
    assert store.get_investigation(opened)["alert_state"] == "firing"


def test_a_new_investigation_waits_for_related_alerts(api: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    url, store = api
    monkeypatch.setenv("ALERT_GROUP_SECONDS", "0.4")
    opened = http("POST", url + "/webhooks/alerts", {"alerts": [entry("A")]})[1]["investigation_id"]
    assert store.claim("worker") is None
    time.sleep(0.25)
    # A second alert joins, and does not make the first one wait longer.
    assert http("POST", url + "/webhooks/alerts", {"alerts": [entry("B")]})[1]["investigation_id"] == opened
    time.sleep(0.25)
    assert store.claim("worker")["id"] == opened


def test_refired_fingerprint_opens_a_new_investigation_after_close(api: Any) -> None:
    url, store = api
    first = http("POST", url + "/webhooks/alerts", {"alerts": [entry("A")]})[1]["investigation_id"]
    store.update_investigation(first, status="unresolved", verdict="unresolved")
    again = {"alerts": [entry("A", "2026-12-22T17:20:18Z")]}
    second = http("POST", url + "/webhooks/alerts", again)[1]
    assert second["investigation_id"] != first
    assert http("POST", url + "/webhooks/alerts", again)[1]["investigation_id"] == second["investigation_id"]


def test_resolved_alert_never_opens_an_investigation(api: Any) -> None:
    url, store = api
    resolved = {"status": "resolved", "alerts": [entry("A", status="resolved")]}
    code, body, _ = http("POST", url + "/webhooks/alerts", resolved)
    assert (code, body["investigation_id"], store.list_investigations()) == (202, None, [])
    opened = http("POST", url + "/webhooks/alerts", {"alerts": [entry("A")]})[1]["investigation_id"]
    http("POST", url + "/webhooks/alerts", resolved)
    assert http("GET", f"{url}/investigations/{opened}")[1]["investigation"]["alert_state"] == "resolved"


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        b"\xff\xfe",
        {"alerts": ["text"]},
        {"alerts": []},
        {"alerts": {"a": 1}},
        {"alerts": [entry("A"), {"labels": {}}]},
        {"alerts": [entry("A", labels=[1])]},
        {"alerts": [entry("A\x00")]},
        {"alerts": [entry("A"), entry("B\ud800")]},
        {"alert_id": "A", "service": "catalog\udfff"},
        {},
        {"alert_id": {"a": 1}},
    ],
)
def test_malformed_body_is_a_client_error_and_stores_nothing(api: Any, body: Any) -> None:
    url, store = api
    code, reply, _ = http("POST", url + "/webhooks/alerts", body)
    assert code == 400 and reply["error"]
    assert store.list_investigations() == []


def test_an_annotation_with_unstorable_text_does_not_block_the_group(api: Any) -> None:
    url, store = api
    noisy = entry("A", annotations={"summary": "disk\x00 full \ud800 \U0001f600 \\u0000"})
    code, body, _ = http("POST", url + "/webhooks/alerts", {"alerts": [noisy, entry("B")]})
    assert (code, body["duplicate"]) == (202, False)
    stored = {row["alert_name"]: row["payload"] for row in store.alerts_for(body["investigation_id"])}
    assert stored["A"]["annotations"] == {"summary": "disk\ufffd full \ufffd \U0001f600 \\u0000"}
    assert "B" in stored
    assert http("POST", url + "/webhooks/alerts", {"alerts": [noisy]})[1]["duplicate"] is True
    assert http("GET", f"{url}/investigations/{body['investigation_id']}")[0] == 200


def test_store_failure_is_503_without_detail(api: Any, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    url, store = api

    def broken(alerts: Any, delay_seconds: float) -> None:
        raise RuntimeError("password=hunter2")

    monkeypatch.setattr(store, "accept_alerts", broken)
    code, body, _ = http("POST", url + "/webhooks/alerts", {"alerts": [entry("A")]})
    assert (code, body["error"]) == (503, "store unavailable")
    assert "hunter2" not in str(body)
    log = capsys.readouterr().err
    assert body["reference"] in log and "hunter2" in log


def test_reads_are_bounded_and_hide_the_lease(api: Any) -> None:
    url, store = api
    row = supported(store)
    listed = http("GET", url + "/investigations?limit=1")[1]["investigations"]
    assert [item["id"] for item in listed] == [row["id"]]
    assert "lease_token" not in listed[0]
    detail = http("GET", f"{url}/investigations/{row['id']}")[1]
    assert "lease_token" not in detail["investigation"]
    assert detail["budget"]["cost_cap_active"] is False and "inactive" in detail["budget"]["cost_cap_note"]
    assert http("GET", url + "/investigations/inv-none")[0] == 404
    for query in ("limit=0", "limit=9999", "limit=x", "offset=-1"):
        assert http("GET", f"{url}/investigations?{query}")[0] == 400
    assert http("GET", url + "/nope")[0] == 404


@pytest.mark.parametrize("origin", ["https://evil.example", "null", "", "own"])
@pytest.mark.parametrize("content_type", ["text/plain", "application/json"])
def test_a_web_page_cannot_create_or_read_anything(api: Any, origin: str, content_type: str) -> None:
    url, store = api
    sent = {"Origin": url if origin == "own" else origin, "Content-Type": content_type}
    assert http("POST", url + "/webhooks/alerts", {"alerts": [entry("A")]}, sent)[0] == 403
    assert store.list_investigations() == []
    code, _, headers = http("GET", url + "/investigations", headers=sent)
    assert code == 403 and "Access-Control-Allow-Origin" not in headers


def _with_host(server: Any, host: Optional[str], method: str = "GET", path: str = "/investigations", body: bytes = b"") -> int:
    """The status of a request with exactly this Host header, or with none."""
    lines = [f"{method} {path} HTTP/1.1", *([] if host is None else [f"Host: {host}"]), f"Content-Length: {len(body)}"]
    with socket.create_connection(("127.0.0.1", server.server_address[1]), timeout=5) as client:
        client.sendall("\r\n".join([*lines, "", ""]).encode() + body)
        return int(client.makefile("rb").readline().split()[1])


ALERT = b'{"alert_id": "A-1", "service": "catalog"}'
LOCAL_HOSTS = ("127.0.0.1", "127.0.0.1:8081", "localhost:8081", "LOCALHOST", "[::1]:8081", "[::1]")
FOREIGN_HOSTS = (None, "", "evil.example", "evil.example:8081", "localhost.evil.example", "127.0.0.1.evil.example", "[::1", "[::2]:8081")


@pytest.fixture
def serve_on(store: Any) -> Iterator[Any]:
    servers = []

    def start(address: str) -> Any:
        servers.append(start_control_plane(store, address))
        return servers[-1]

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def test_an_intake_on_loopback_answers_only_to_local_names(serve_on: Any, store: Any) -> None:
    server = serve_on("localhost")
    for host in FOREIGN_HOSTS:
        for path in ("/investigations", "/investigations/inv-none", "/dependencies/catalog"):
            assert _with_host(server, host, path=path) == 403, (host, path)
        assert _with_host(server, host, "POST", "/webhooks/alerts", ALERT) == 403, host
    assert store.list_investigations() == []
    for host in LOCAL_HOSTS:
        assert _with_host(server, host) == 200, host
        assert _with_host(server, host, "POST", "/webhooks/alerts", ALERT) == 202, host


def test_a_refused_host_is_logged_once_cut_and_escaped(serve_on: Any, caplog: pytest.LogCaptureFixture) -> None:
    server = serve_on("127.0.0.1")
    assert _with_host(server, "localhost") == 200 and caplog.messages == []
    assert _with_host(server, "proxy.example\x1b[2J\x85" + "x" * 5000, "POST", "/webhooks/alerts", ALERT) == 403
    [record] = caplog.records
    message = record.getMessage()
    assert record.levelname == "WARNING" and "INTAKE_ALLOWED_HOSTS" in message
    assert "proxy.example\\x1b[2J" in message and message.isascii() and message.isprintable() and len(message) < 250


def test_an_intake_on_another_address_accepts_its_service_name(serve_on: Any) -> None:
    server = serve_on("0.0.0.0")
    for host in ("investigation-api:8081", "intake.monitoring.svc:8081", "127.0.0.1:8081"):
        assert _with_host(server, host, "POST", "/webhooks/alerts", ALERT) == 202, host
    sent = {"Origin": "https://evil.example", "Content-Type": "text/plain"}
    assert http("POST", server_url(server) + "/webhooks/alerts", ALERT, sent)[0] == 403


@pytest.mark.parametrize("address", ["127.0.0.1", "0.0.0.0"])
def test_allowed_hosts_limit_the_intake_on_every_address(
    serve_on: Any, monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    monkeypatch.setenv("INTAKE_ALLOWED_HOSTS", "Investigation-API, host.docker.internal")
    server = serve_on(address)
    for host in ("investigation-api:8081", "host.docker.internal:8081", *LOCAL_HOSTS):
        assert _with_host(server, host) == 200, host
    for host in FOREIGN_HOSTS:
        assert _with_host(server, host) == 403, host


@pytest.mark.parametrize("address", ["127.0.0.1", "0.0.0.0"])
def test_only_the_health_route_accepts_every_host(serve_on: Any, monkeypatch: pytest.MonkeyPatch, address: str) -> None:
    """A Kubernetes probe sends the IP address of the pod."""
    monkeypatch.setenv("INTAKE_ALLOWED_HOSTS", "investigation-api")
    server = serve_on(address)
    for host in ("10.1.2.3:8081", *FOREIGN_HOSTS):
        assert _with_host(server, host, path="/health") == 200, host
        assert _with_host(server, host) == 403, host
    for path in ("/health/", "/healthz", "/health/x"):
        assert _with_host(server, "10.1.2.3:8081", path=path) == 404, path
    assert http("GET", server_url(server) + "/health", headers={"Origin": "https://evil.example"})[0] == 403


def test_a_server_without_a_store_says_so() -> None:
    server = serve(ControlPlaneHandler, "127.0.0.1", 0)
    start_in_thread(server)
    try:
        url = server_url(server)
        for method, path, body in (("POST", "/webhooks/alerts", {"alerts": [entry("A")]}), ("GET", "/investigations", None), ("GET", "/dependencies/catalog", None)):
            code, reply, _ = http(method, url + path, body)
            assert (code, reply) == (503, {"error": "store unavailable"})
        assert http("GET", url + "/health")[0] == 200
    finally:
        server.shutdown()
        server.server_close()
