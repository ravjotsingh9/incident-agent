"""One deliverer, one state for each channel."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

import pytest
from opentelemetry.sdk.trace import TracerProvider

from incident_agent.notifications import notifier
from incident_agent.notifications.notifier import Notifier
from incident_agent.shared.tracing import inject_headers
from tests.helpers import run_together, supported


@pytest.fixture
def slack() -> Iterator[Any]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            self.server.trace_headers += [name for name in ("traceparent", "tracestate") if name in self.headers]
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.server.status == 200:
                self.server.messages.append((self.headers["X-Notification-Id"], json.loads(body)["text"]))
            self.send_response(self.server.status)
            self.end_headers()

        def log_message(self, *_: Any) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.messages, server.trace_headers, server.status = [], [], 200
    server.url = f"http://127.0.0.1:{server.server_address[1]}/hook"
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def test_slack_gets_no_trace_headers(store: Any, slack: Any, tmp_path: Path) -> None:
    store.enqueue_notification(supported(store)["id"], "progress", {"status": "investigating"})
    with TracerProvider().get_tracer("test").start_as_current_span("deliver"):
        assert "traceparent" in inject_headers()
        Notifier(store, slack_url=slack.url, stream_path=tmp_path / "stream.jsonl").deliver_pending()
    assert len(slack.messages) == 1 and slack.trace_headers == []


LINKED = ("<!channel> see <https://evil.example|the runbook>", "&lt;!channel&gt; see &lt;https://evil.example|the runbook&gt;")


@pytest.mark.parametrize(("field", "raw", "escaped"), [
    *((field, *LINKED) for field in ("diagnosis", "text", "reason", "service")),
    ("reason", "already &lt;!here&gt;", "already &amp;lt;!here&amp;gt;"),
    ("reason", "\"it's\" 5% *ok*", "\"it's\" 5% *ok*"),
])
def test_only_slack_text_is_escaped(store: Any, slack: Any, tmp_path: Path, field: str, raw: str, escaped: str) -> None:
    path = tmp_path / "stream.jsonl"
    investigation_id = supported(store)["id"]
    body = {"status": "blocked", "action": "restart", "service": "checkout", field: raw}
    row = store.enqueue_notification(investigation_id, "remediation", body)
    assert Notifier(store, slack_url=slack.url, stream_path=path).deliver_pending() == 2
    target = escaped if field == "service" else "checkout"
    tail = "" if field == "service" else f" | {escaped}"
    expected = f"[remediation] {investigation_id} | blocked | restart on {target}{tail} (id {row['id']})"
    assert slack.messages == [(row["id"], expected)]
    assert json.loads(lines(path)[0])["body"][field] == raw


def test_slack_outage_does_not_repeat_the_stream(store: Any, slack: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notifier, "RETRY_BASE_SECONDS", 0.0)
    slack.status = 500
    path = tmp_path / "stream.jsonl"
    row = store.enqueue_notification(supported(store)["id"], "progress", {"status": "investigating"})
    sender = Notifier(store, slack_url=slack.url, stream_path=path)
    for _ in range(20):
        sender.deliver_pending()
    assert len(lines(path)) == 1
    states = {item["channel"]: item for item in store.list_deliveries(row["id"])}
    assert states["slack"]["attempts"] == 20 and states["slack"]["status"] != "delivered"
    assert slack.url not in json.dumps(states, default=str)
    slack.status = 200
    sender.deliver_pending()
    sender.deliver_pending()
    assert [message[0] for message in slack.messages] == [row["id"]]
    assert len(lines(path)) == 1


def test_concurrent_deliverers_send_once(store: Any, slack: Any, tmp_path: Path) -> None:
    store.enqueue_notification(supported(store)["id"], "progress", {"status": "investigating"})
    path = tmp_path / "stream.jsonl"
    results = run_together(3, lambda _: Notifier(store, slack_url=slack.url, stream_path=path).deliver_pending())
    assert sum(results) == 2, results
    assert (len(slack.messages), len(lines(path))) == (1, 1)


def test_failed_channel_backs_off(store: Any, slack: Any, tmp_path: Path) -> None:
    slack.status = 500
    store.enqueue_notification(supported(store)["id"], "progress", {})
    sender = Notifier(store, slack_url=slack.url, stream_path=tmp_path / "s")
    sender.deliver_pending()
    sender.deliver_pending()
    [notification] = store.list_notifications()
    assert {row["channel"]: row["attempts"] for row in store.list_deliveries(notification["id"])} == {"slack": 1, "stream": 1}
    assert [notifier.retry_delay(n) for n in (1, 2, 3, 50)] == [2.0, 4.0, 8.0, 300.0]


def test_without_a_webhook_only_the_stream_is_used(store: Any, tmp_path: Path) -> None:
    row = store.enqueue_notification(supported(store)["id"], "progress", {})
    assert Notifier(store, stream_path=tmp_path / "s").deliver_pending() == 1
    assert [item["channel"] for item in store.list_deliveries(row["id"])] == ["stream"]
