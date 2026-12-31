"""The extension point of the console: addresses, checks, and failures that stay in one panel."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, Iterator

import pytest

from incident_agent.console import console_app
from incident_agent.console.console_app import ConsoleHandler, console_handler
from incident_agent.console.extension import ConsoleExtension
from incident_agent.shared.httpapi import MAX_BODY_BYTES, JsonHandler, serve, server_url, start_in_thread
from incident_agent.shared.system import ConfigurationError
from tests.helpers import http, supported

RECEIVED: list[Any] = []


def _note(handler: JsonHandler) -> None:
    RECEIVED.append(handler.read_json())
    handler.send_json(200, {"notes": len(RECEIVED)})


@pytest.fixture
def notes(tmp_path: Path) -> ConsoleExtension:
    RECEIVED.clear()
    (tmp_path / "static").mkdir()
    (tmp_path / "static" / "notes.js").write_text("export function render() {}\n", encoding="utf-8")
    (tmp_path / "static" / "private.txt").write_text("not declared", encoding="utf-8")
    (tmp_path / "outside.js").write_text("outside", encoding="utf-8")
    return ConsoleExtension(
        name="notes",
        title="Notes",
        static_dir=tmp_path / "static",
        static_files={"notes.js": "text/javascript; charset=utf-8"},
        module="notes.js",
        routes={("POST", "/add"): _note},
        overview=lambda store: {"open": len(store.list_investigations(open_only=True))},
    )


@pytest.fixture
def run(store: Any) -> Iterator[Any]:
    servers = []

    def start(*extensions: ConsoleExtension) -> str:
        server = serve(console_handler(extensions), "127.0.0.1", 0, {"store": store})
        start_in_thread(server)
        servers.append(server)
        return server_url(server)

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def test_its_routes_files_and_data_are_under_its_own_name(run: Any, notes: ConsoleExtension) -> None:
    base = run(notes, replace(notes, name="notes-2", overview=None))
    sent = {"Origin": base, "Content-Type": "application/json"}
    assert http("POST", base + "/api/ext/notes/add", {"a": 1}, sent)[:2] == (200, {"notes": 1})
    code, script, headers = http("GET", base + "/ext/notes-2/notes.js")
    assert code == 200 and "render" in script
    core = http("GET", base + "/app.js")[2]
    for name in ("Content-Security-Policy", "Referrer-Policy", "X-Content-Type-Options"):
        assert headers[name] == core[name]
    rows = http("GET", base + "/api/overview")[1]["extensions"]
    assert rows == [
        {"name": "notes", "title": "Notes", "module": "/ext/notes/notes.js", "data": {"open": 0}, "failed": False},
        {"name": "notes-2", "title": "Notes", "module": "/ext/notes-2/notes.js", "data": {}, "failed": False},
    ]
    # One console with extensions leaves another without them.
    assert ConsoleHandler.extensions == () and not [path for _, path in ConsoleHandler.routes if "/ext/" in path]


def test_only_declared_files_are_served(run: Any, notes: ConsoleExtension) -> None:
    base = run(notes)
    for path in ("private.txt", "../outside.js", "..%2Foutside.js", "", "notes.js/../private.txt"):
        assert http("GET", f"{base}/ext/notes/{path}")[0] == 404, path


def test_requests_pass_the_checks_of_core_before_its_code_runs(run: Any, notes: ConsoleExtension) -> None:
    base = run(notes)
    own = {"Origin": base, "Content-Type": "application/json"}
    for headers, expected in (
        ({**own, "Origin": "http://evil.example"}, 403),
        ({"Content-Type": "application/json"}, 403),
        ({**own, "Content-Type": "text/plain"}, 415),
        ({**own, "Host": "evil.example", "Origin": "http://evil.example"}, 403),
    ):
        assert http("POST", base + "/api/ext/notes/add", {"a": 1}, headers)[0] == expected
    assert http("POST", base + "/api/ext/notes/add", b" " * (MAX_BODY_BYTES + 1), own)[0] == 413
    assert RECEIVED == []


def test_a_wrong_extension_stops_the_start_with_its_name(
    notes: ConsoleExtension, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "static" / "link.js").symlink_to(tmp_path / "outside.js")
    script = "text/javascript"
    for change, reason in (
        ({"name": "Notes"}, "name is not valid"),
        ({"name": "../notes"}, "name is not valid"),
        ({"routes": {("DELETE", "/add"): _note}}, "route DELETE /add"),
        ({"routes": {("POST", "/../../approve"): _note}}, "route POST"),
        ({"routes": {("POST", "add"): _note}}, "route POST add"),
        ({"static_files": {"missing.js": script}, "module": "missing.js"}, "file missing.js"),
        ({"static_files": {"../outside.js": script}, "module": "../outside.js"}, "outside.js"),
        ({"static_files": {"link.js": script}, "module": "link.js"}, "file link.js"),
        ({"module": "private.txt"}, "module private.txt"),
    ):
        with pytest.raises(ConfigurationError, match="otes") as caught:
            console_handler([replace(notes, **change)])
        assert reason in str(caught.value)
    with pytest.raises(ConfigurationError, match="'notes' is refused: its name is used twice"):
        console_handler([notes, notes])
    monkeypatch.setattr(console_app, "serve", lambda *_: pytest.fail("the console started"))
    assert console_app.serve_console([notes, notes]) == 2
    assert "used twice" in caplog.text


def test_page_data_that_fails_leaves_the_rest_of_the_page(run: Any, notes: ConsoleExtension, store: Any) -> None:
    def broken(_: Any) -> dict[str, Any]:
        raise RuntimeError("a private detail")

    row = supported(store)
    base = run(replace(notes, name="broken", overview=broken), notes)
    code, overview, _ = http("GET", base + "/api/overview")
    assert code == 200 and [item["id"] for item in overview["open"]] == [row["id"]]
    assert [(item["failed"], item["data"]) for item in overview["extensions"]] == [(True, None), (False, {"open": 1})]
    assert "private detail" not in str(overview)
