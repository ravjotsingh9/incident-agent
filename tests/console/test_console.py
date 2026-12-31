"""Console server: origin rules, validation, reads without side effects, and the static page."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Iterator

import pytest

from incident_agent.console import console_app
from incident_agent.shared.httpapi import serve, server_url, start_in_thread
from incident_agent.storage.store import contract_operations
from tests.helpers import alert, http, supported
from tests.sample_services import start_stack, stop_stack


@pytest.fixture
def stack(store: Any) -> Iterator[dict[str, Any]]:
    running = start_stack(store)
    yield running
    stop_stack(running)


def get(stack: Any, path: str) -> tuple[int, Any]:
    return http("GET", stack["urls"]["console"] + path)[:2]


def post(stack: Any, path: str, body: Any, **headers: str) -> tuple[int, Any]:
    base = stack["urls"]["console"]
    sent = {"Origin": base, "Content-Type": "application/json", **{key.replace("_", "-"): value for key, value in headers.items()}}
    return http("POST", base + path, body, sent)[:2]


def waiting(store: Any) -> dict[str, Any]:
    row = supported(store)
    store.create_action(
        {"id": "act-1", "investigation_id": row["id"], "mode": "human-approval", "action": "restore_version", "service": "catalog"},
        [{"check_name": "mode", "passed": True, "reason": "ok"}],
    )
    store.transition_action("act-1", "requested", "awaiting_approval")
    return store.update_investigation(row["id"], status="awaiting_approval")


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"Origin": "http://evil.example"}, 403),
        ({"Origin": "null"}, 403),
        ({"Origin": ""}, 403),
        ({"Origin": "http://evil.example", "Content_Type": "text/plain"}, 403),
        ({"Content_Type": "text/plain"}, 415),
        ({"Content_Type": "application/x-www-form-urlencoded"}, 415),
        ({"Origin": "http://evil.example:80", "Host": "evil.example:80"}, 403),
    ],
)
def test_foreign_or_plain_text_requests_change_nothing(stack: Any, headers: Any, expected: int) -> None:
    store = stack["store"]
    row = waiting(store)
    for path, body in (
        ("/api/approve", {"action_id": "act-1"}),
        ("/api/deny", {"action_id": "act-1"}),
        ("/api/feedback", {"investigation_id": row["id"], "rating": "helpful"}),
        ("/api/stop", {"investigation_id": row["id"]}),
    ):
        assert post(stack, path, body, **headers)[0] == expected, path
    assert store.get_action("act-1")["status"] == "awaiting_approval"
    assert store.list_feedback(row["id"]) == []


def test_core_alone_has_no_fault_control(store: Any) -> None:
    assert console_app.ConsoleHandler.extensions == ()
    assert not [path for _, path in console_app.ConsoleHandler.routes if "ext" in path or "inject" in path or "reset" in path]
    server = serve(console_app.ConsoleHandler, "127.0.0.1", 0, {"store": store})
    start_in_thread(server)
    try:
        waiting(store)
        code, overview, _ = http("GET", server_url(server) + "/api/overview")
        assert code == 200 and overview["extensions"] == [] and len(overview["approvals"]) == 1
        assert http("GET", server_url(server) + "/health")[1] == {"ok": True, "service": "console"}
        sent = {"Origin": server_url(server), "Content-Type": "application/json"}
        for path in ("/api/inject", "/api/reset", "/api/ext/faults/inject"):
            assert http("POST", server_url(server) + path, {}, sent)[0] == 404
    finally:
        server.shutdown()
        server.server_close()


def test_the_namespace_of_a_cluster_repair_is_beside_its_approval(stack: Any) -> None:
    store = stack["store"]
    row = waiting(store)
    detail = {"service": "deployment/web", "cause_category": "bad_release", "namespace": "production"}
    assert get(stack, "/api/overview")[1]["approvals"][0]["action"]["namespace"] == ""
    store.update_investigation(row["id"], diagnosis_detail=detail)
    assert get(stack, "/api/overview")[1]["approvals"][0]["action"]["namespace"] == "production"
    assert get(stack, f"/api/investigations/{row['id']}")[1]["actions"][0]["namespace"] == "production"


def test_foreign_host_cannot_read(stack: Any) -> None:
    code, _, headers = http("GET", stack["urls"]["console"] + "/api/overview", headers={"Host": "evil.example"})
    assert code == 403 and "Access-Control-Allow-Origin" not in headers


def test_invalid_commands_are_client_errors_and_store_nothing(stack: Any) -> None:
    store = stack["store"]
    row = supported(store)
    cases = (
        ("/api/approve", {"action_id": "act-none"}, 404),
        ("/api/deny", {"action_id": ["x"]}, 400),
        ("/api/feedback", {"investigation_id": "inv-none", "rating": "helpful"}, 404),
        ("/api/feedback", {"investigation_id": row["id"], "rating": "great"}, 400),
        ("/api/feedback", b"{", 400),
        ("/api/stop", {"investigation_id": "inv-none"}, 404),
        ("/api/stop", {}, 400),
        ("/api/nope", {}, 404),
    )
    for path, body, expected in cases:
        assert post(stack, path, body)[0] == expected, (path, body)
    empty = store.accept_alerts([{"alert_id": "A-9", "fingerprint": "F-9", "correlation_key": "F-9", "service": "records", "payload": {}}])[0]
    assert post(stack, "/api/feedback", {"investigation_id": empty["investigation"]["id"], "rating": "helpful"})[0] == 409
    assert store.list_feedback(row["id"]) == []
    assert get(stack, "/api/investigations/inv-none")[0] == 404


def test_only_a_running_investigation_can_be_stopped(stack: Any) -> None:
    store = stack["store"]
    pending = waiting(store)
    code, body = post(stack, "/api/stop", {"investigation_id": pending["id"]})
    assert code == 409 and "Deny" in body["error"]
    assert store.get_investigation(pending["id"])["status"] == "awaiting_approval"
    running = store.accept_alerts([{"alert_id": "A-9", "fingerprint": "F-9", "correlation_key": "F-9", "service": "records", "payload": {}}])[0]
    chosen = {"investigation_id": running["investigation"]["id"]}
    assert post(stack, "/api/stop", chosen)[0] == 200
    assert store.get_investigation(chosen["investigation_id"])["closed_at"]
    assert post(stack, "/api/stop", chosen)[0] == 409


def test_feedback_actor_is_assigned_by_the_server(stack: Any) -> None:
    row = supported(stack["store"])
    assert post(stack, "/api/feedback", {"investigation_id": row["id"], "rating": "helpful", "actor": "root"})[0] == 200
    assert stack["store"].list_feedback(row["id"])[0]["actor"] == "console"


def _calls(store: Any, monkeypatch: pytest.MonkeyPatch, request: Any) -> list[str]:
    """The store operations that one request makes."""
    calls: list[str] = []

    def counted(name: str, operation: Any) -> Any:
        def run(*args: Any, **kwargs: Any) -> Any:
            calls.append(name)
            return operation(*args, **kwargs)

        return run

    with monkeypatch.context() as patch:
        for name in contract_operations():
            patch.setattr(store, name, counted(name, getattr(store, name)))
        request()
    return calls


def test_more_actions_need_no_more_queries(stack: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    store = stack["store"]
    row = supported(store)

    def add(name: str, action: str, reason: str) -> None:
        # Superseded, so one investigation can hold several, as after an upgrade.
        store.create_action(
            {"id": name, "investigation_id": row["id"], "mode": "human-approval", "action": action, "service": "catalog"},
            [{"check_name": "mode", "passed": True, "reason": reason}],
        )
        store.transition_action(name, "requested", "awaiting_approval", superseded=True)

    add("act-1", "restore_version", "ok")
    pages = [lambda: get(stack, f"/api/investigations/{row['id']}"), lambda: get(stack, "/api/overview")]
    before = [_calls(store, monkeypatch, page) for page in pages]
    for name in ("act-2", "act-3"):
        add(name, "rebuild_index", name)
    after = [_calls(store, monkeypatch, page) for page in pages]
    assert after[0] == before[0] and after[0].count("list_approvals") == 1
    assert [after[1].count(name) for name in ("list_policy_checks", "get_investigation")] == [1, 0]
    overview = {item["action"]["id"]: item["policy_checks"] for item in get(stack, "/api/overview")[1]["approvals"]}
    assert {name: [check["reason"] for check in checks] for name, checks in overview.items()} == {"act-1": ["ok"], "act-2": ["act-2"], "act-3": ["act-3"]}
    store.transition_action("act-2", "awaiting_approval", "denied", approval={"actor": "console", "decision": "deny"})
    shown = {item["id"]: item["approval"] for item in get(stack, f"/api/investigations/{row['id']}")[1]["actions"]}
    assert shown["act-2"]["decision"] == "deny" and shown["act-1"] is None and shown["act-3"] is None


def test_the_api_and_the_console_hide_the_same_fields_and_keep_them_stored(stack: Any) -> None:
    store, private = stack["store"], {"lease_token", "trace_context"}
    row = supported(store)
    store.update_investigation(row["id"], trace_context={"traceparent": "00-secret-trace"})
    api = stack["urls"]["investigation-api"]
    shown = [
        http("GET", f"{api}/investigations/{row['id']}")[1]["investigation"],
        http("GET", f"{api}/investigations")[1]["investigations"][0],
        get(stack, f"/api/investigations/{row['id']}")[1]["investigation"],
        get(stack, "/api/investigations")[1]["investigations"][0],
        get(stack, "/api/overview")[1]["latest"],
    ]
    stored = store.get_investigation(row["id"])
    assert all(set(item) == set(stored) - private for item in shown)
    assert private <= set(stored) and stored["trace_context"] == {"traceparent": "00-secret-trace"}


def test_approval_carries_its_context(stack: Any) -> None:
    store = stack["store"]
    row = waiting(store)
    store.add_evidence(row["id"], "query_metrics", {}, {"p95": 420}, "p95 420")
    store.add_evidence(row["id"], "search_logs", {}, {}, "not cited")
    [item] = get(stack, "/api/overview")[1]["approvals"]
    assert item["action"]["target"] == "catalog" and "previous version" in item["action"]["effect"]
    assert item["investigation"]["diagnosis"] and [e["id"] for e in item["evidence"]] == ["ev-1"]
    assert item["policy_checks"][0]["check_name"] == "mode"
    assert "lease_token" not in str(get(stack, "/api/overview"))


def test_unavailable_remediator_is_explained(stack: Any, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    waiting(stack["store"])
    monkeypatch.setenv("REMEDIATOR_URL", "http://127.0.0.1:9")
    code, body = post(stack, "/api/approve", {"action_id": "act-1"})
    assert code == 503 and "Check that it is running" in body["error"]
    monkeypatch.setenv("REMEDIATOR_TOKEN", "")
    code, body = post(stack, "/api/approve", {"action_id": "act-1"})
    assert code == 503 and "REMEDIATOR_TOKEN" in body["error"]
    assert stack["store"].get_action("act-1")["status"] == "awaiting_approval"
    assert "inline" not in Path(console_app.__file__).read_text(encoding="utf-8").lower()


@pytest.mark.parametrize(
    ("answered", "sent", "missing", "expected", "told"),
    [
        (400, b"not json", 0, 400, "refused"),
        (404, b"\xff", 0, 404, "refused"),
        (409, b"not json", 0, 409, "refused"),
        (409, b"[]", 0, 409, "refused"),
        (409, b'{"error": "', 9, 409, "refused"),
        # The decision may have been taken, so the operator is told to check it.
        (202, b'{"action": ', 9, 503, "check the action status"),
    ],
)
def test_an_unreadable_remediator_answer_is_never_a_server_error(
    stack: Any, monkeypatch: pytest.MonkeyPatch, answered: int, sent: bytes, missing: int, expected: int, told: str
) -> None:
    class UnreadableAnswer(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(answered)
            self.send_header("Content-Length", str(len(sent) + missing))
            self.end_headers()
            self.wfile.write(sent)

        def log_message(self, *_: Any) -> None:
            pass

    waiting(stack["store"])
    server = serve(UnreadableAnswer, "127.0.0.1", 0)
    start_in_thread(server)
    try:
        monkeypatch.setenv("REMEDIATOR_URL", server_url(server))
        code, body = post(stack, "/api/approve", {"action_id": "act-1"})
    finally:
        server.shutdown()
        server.server_close()
    assert code == expected and told in body["error"] and "not json" not in str(body)
    assert stack["store"].get_action("act-1")["status"] == "awaiting_approval"


def test_feed_is_bounded_pageable_and_has_no_side_effect(stack: Any) -> None:
    store = stack["store"]
    row = supported(store)
    for number in range(120):
        store.enqueue_notification(row["id"], "progress", {"n": number})
    first = get(stack, "/api/feed")[1]
    assert len(first["notifications"]) == 50 and first["notifications"][0]["body"]["n"] == 119
    seen, before = [item["body"]["n"] for item in first["notifications"]], first["next_before"]
    while before:
        page = get(stack, f"/api/feed?before={before}")[1]
        seen += [item["body"]["n"] for item in page["notifications"]]
        before = page["next_before"]
    assert seen == list(range(119, -1, -1))
    assert len(store.pending_notifications()) == 120
    assert get(stack, "/api/feed?limit=500")[0] == 400


def test_every_open_and_archived_investigation_is_readable(stack: Any) -> None:
    store = stack["store"]
    first, second = supported(store, key="F-1"), supported(store, key="F-2")
    closed = supported(store, key="F-3")
    store.update_investigation(closed["id"], status="closed")
    overview = get(stack, "/api/overview")[1]
    assert {row["id"] for row in overview["open"]} == {first["id"], second["id"]}
    archive = get(stack, "/api/investigations")[1]
    assert closed["id"] in {row["id"] for row in archive["investigations"]} and archive["next_offset"] is None
    detail = get(stack, f"/api/investigations/{closed['id']}")[1]
    assert {"evidence", "policy_checks", "audit"} <= set(detail)


def test_remediator_errors_are_visible(stack: Any) -> None:
    row = supported(stack["store"])
    stack["store"].audit("remediator", "remediator_poll_failed", {"error": "x"}, row["id"])
    assert "remediator" in get(stack, f"/api/investigations/{row['id']}")[1]["remediator_error"]


def test_trace_link_uses_the_configured_viewer(monkeypatch: pytest.MonkeyPatch) -> None:
    assert console_app.trace_url("inv-1").startswith("http://localhost:16686/search?service=incident-investigation-agent&tags=")
    monkeypatch.setenv("TRACE_VIEWER_URL", "https://traces.example/ui/")
    assert console_app.trace_url("inv-1").startswith("https://traces.example/ui/search?") and "inv-1" in console_app.trace_url("inv-1")
    monkeypatch.setenv("TRACE_VIEWER_URL", "javascript:alert(1)")
    assert console_app.trace_url().startswith("http://localhost:16686")


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_evidence_score_is_shown_with_its_facts() -> None:
    script = (Path(console_app.__file__).parent / "static" / "app.js").read_text(encoding="utf-8")
    [function] = re.findall(r"^function evidenceScore.+?^}$", script, re.MULTILINE | re.DOTALL)
    facts = {"cited": 2, "cited_fetched_by_verifier": 1, "sources": ["search_logs", "query_metrics"], "degraded_sources": []}
    rows = [
        {"confidence": 1, "confidence_facts": facts},
        {"confidence": 0.67, "confidence_facts": {**facts, "sources": ["search_logs"], "degraded_sources": ["metrics"]}},
        {"confidence": 0.9, "confidence_facts": None},
        {"confidence": 0, "confidence_facts": {**facts, "cited": 0, "cited_fetched_by_verifier": 0, "sources": []}},
        {"confidence": None},
    ]
    command = f"{function}; console.log(JSON.stringify({json.dumps(rows)}.map(evidenceScore)))"
    shown = json.loads(subprocess.run(["node", "-e", command], capture_output=True, text=True, check=True).stdout)
    assert shown == [
        "1.00 of 1, not a probability. Sources: search_logs, query_metrics. Cited results that the verifier read: 1 of 2. Sources that were down: none.",
        "0.67 of 1, not a probability. Sources: search_logs. Cited results that the verifier read: 1 of 2. Sources that were down: metrics.",
        "0.90 of 1, not a probability",
        "0.00 of 1, not a probability. Sources: none. Cited results that the verifier read: 0 of 0. Sources that were down: none.",
        None,
    ]
    assert script.count('["Evidence score", ') == 2 and '["Confidence"' not in script


def test_an_approval_carries_the_facts_of_the_score(stack: Any) -> None:
    facts = {"cited": 1, "cited_fetched_by_verifier": 1, "sources": ["search_logs"], "degraded_sources": ["metrics"]}
    row = waiting(stack["store"])
    stack["store"].update_investigation(row["id"], confidence_facts=facts)
    assert get(stack, "/api/overview")[1]["approvals"][0]["investigation"]["confidence_facts"] == facts


def test_page_blocks_inline_script_and_builds_no_html(stack: Any) -> None:
    code, page, headers = http("GET", stack["urls"]["console"] + "/")
    policy = headers["Content-Security-Policy"]
    assert code == 200 and "script-src 'self'" in policy and "unsafe" not in policy and "frame-ancestors 'none'" in policy
    assert not re.search(r"\son\w+=|<script>|style=", page)
    script = http("GET", stack["urls"]["console"] + "/app.js")[1]
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "DOMParser", "eval("):
        assert sink not in script
    assert 'name="viewport"' in page
    order = [page.index(f'id="{name}"') for name in ("extensions", "incident", "approvals", "evidence", "raw")]
    assert order == sorted(order) and "helpful" not in script.lower()
    for path in ("/../console_app.py", "/console_app.py", "/style.css/../../config.py"):
        assert http("GET", stack["urls"]["console"] + path)[0] == 404


def test_colors_meet_aa_contrast() -> None:
    css = (Path(console_app.__file__).parent / "static" / "style.css").read_text(encoding="utf-8")
    colors = dict(re.findall(r"--(\w+): (#[0-9a-f]{6})", css))

    def luminance(value: str) -> float:
        parts = [int(value[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        parts = [part / 12.92 if part <= 0.03928 else ((part + 0.055) / 1.055) ** 2.4 for part in parts]
        return 0.2126 * parts[0] + 0.7152 * parts[1] + 0.0722 * parts[2]

    def ratio(first: str, second: str) -> float:
        high, low = sorted((luminance(first), luminance(second)), reverse=True)
        return (high + 0.05) / (low + 0.05)

    for name in ("text", "muted", "link", "good", "bad", "wait"):
        for background in (colors["page"], colors["panel"]):
            assert ratio(colors[name], background) >= 4.5, name
    for background in ("#26313c", "#324150", "#1f5fa8"):
        assert ratio(colors["text"], background) >= 4.5, background


def test_remediator_token_never_reaches_the_browser(stack: Any) -> None:
    waiting(stack["store"])
    assert stack["servers"]["remediation-executor"].state["token"] == stack["token"]
    assert "token" not in stack["servers"]["console"].state
    for path in ("/", "/app.js", "/api/overview", "/api/feed"):
        assert stack["token"] not in str(http("GET", stack["urls"]["console"] + path))


# What an extension may use to end open work -------------------------------------------------


def test_open_work_is_closed_and_a_running_remediation_is_left(stack: Any) -> None:
    store = stack["store"]
    pending = waiting(store)["id"]
    rows = [alert(f"A-{name}", name, name) for name in ("queued", "claimed", "remediating")]
    queued, claimed, remediating = [row["investigation"]["id"] for row in store.accept_alerts(rows)]
    store.update_investigation(claimed, status="investigating")
    store.update_investigation(remediating, status="remediating")
    assert console_app.close_open_work(store) == (3, 1)
    assert [row["id"] for row in store.list_investigations(open_only=True)] == [remediating]
    assert store.get_action("act-1")["status"] == "denied"
    assert store.get_investigation(pending)["status"] == "closed"
    for investigation_id in (queued, claimed):
        assert store.get_investigation(investigation_id)["outcome_reason"] == "stopped by the operator"


def test_the_wait_for_a_clear_alert_ends(store: Any) -> None:
    opened = store.accept_alerts([alert()])[0]["investigation"]["id"]
    assert console_app.wait_until_clear(store, {opened}, seconds=0.0) is False
    timer = threading.Timer(0.3, lambda: store.accept_alerts([alert(resolved=True)]))
    timer.start()
    assert console_app.wait_until_clear(store, {opened}, seconds=5.0) is True
    timer.join()


def test_open_work_stays_when_the_remediator_is_down(stack: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    waiting(stack["store"])
    monkeypatch.setenv("REMEDIATOR_URL", "http://127.0.0.1:9")
    assert console_app.close_open_work(stack["store"]) == (0, 1)
    assert stack["store"].get_action("act-1")["status"] == "awaiting_approval"


def test_closing_waits_until_the_remediator_takes_a_diagnosis(stack: Any) -> None:
    store = stack["store"]
    row = supported(store)
    assert console_app.close_open_work(store, seconds=0.3) == (0, 1)

    def take() -> None:
        store.create_action(
            {"id": "act-2", "investigation_id": row["id"], "mode": "human-approval", "action": "restore_version", "service": "catalog"}, []
        )
        store.transition_action("act-2", "requested", "awaiting_approval")
        store.update_investigation(row["id"], status="awaiting_approval")

    timer = threading.Timer(0.3, take)
    timer.start()
    assert console_app.close_open_work(store, seconds=5.0) == (1, 0)
    timer.join()
