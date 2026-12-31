"""Notification outbox delivery to a file, the stream, and to an optional Slack webhook.

The notifier service is the only deliverer. Each channel has its own state, so a failing
channel is retried alone. A process that dies between sending and recording can send a
notification again, so every delivery carries the stable notification id.
"""

from __future__ import annotations

import html
import json
import os
import urllib.request
from pathlib import Path
from typing import Any, Optional

from incident_agent.shared.paths import notification_stream_path
from incident_agent.storage.store import Store

STREAM = "stream"
SLACK = "slack"
RETRY_BASE_SECONDS = 2.0
RETRY_MAX_SECONDS = 300.0


def retry_delay(attempts: int) -> float:
    return min(RETRY_BASE_SECONDS * 2 ** min(max(attempts - 1, 0), 10), RETRY_MAX_SECONDS)


def notification_text(row: dict[str, Any]) -> str:
    body = row.get("body") or {}
    parts = [f"[{row['kind']}] {row['investigation_id']}", str(body.get("status") or "")]
    if body.get("action"):
        where = f" in {body['namespace']}" if body.get("namespace") else ""
        parts.append(f"{body['action']} on {body.get('service')}{where}")
    parts.extend(str(body[name]) for name in ("diagnosis", "text", "reason") if body.get(name))
    return " | ".join(part for part in parts if part)


class Notifier:
    def __init__(self, store: Store, slack_url: Optional[str] = None, stream_path: Optional[Path] = None) -> None:
        self.store = store
        self.slack_url = slack_url if slack_url is not None else os.environ.get("SLACK_WEBHOOK_URL") or ""
        self.stream_path = Path(stream_path) if stream_path else notification_stream_path()
        self.senders = {STREAM: self._send_stream}
        if self.slack_url:
            self.senders[SLACK] = self._send_slack

    def deliver_pending(self) -> int:
        """Deliver every due notification. Returns how many deliveries succeeded."""
        delivered = 0
        for row in self.store.claim_deliveries(sorted(self.senders)):
            channel = row["channel"]
            try:
                self.senders[channel](row)
            except Exception as exc:  # noqa: BLE001 - the outbox retries this channel later
                # The error may contain the webhook address, so store only its type.
                self.store.finish_delivery(
                    row["id"], channel, error=type(exc).__name__, retry_seconds=retry_delay(row["attempts"])
                )
                continue
            self.store.finish_delivery(row["id"], channel)
            delivered += 1
        return delivered

    def _send_stream(self, row: dict[str, Any]) -> None:
        self.stream_path.parent.mkdir(parents=True, exist_ok=True)
        record = {name: row[name] for name in ("id", "investigation_id", "kind", "body", "created_at")}
        with self.stream_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")

    def _send_slack(self, row: dict[str, Any]) -> None:
        # The text quotes alerts, logs and model output. Unescaped, <!channel> and <url|label> are Slack commands.
        text = html.escape(f"{notification_text(row)} (id {row['id']})", quote=False)
        payload = {"text": text}
        request = urllib.request.Request(
            self.slack_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Notification-Id": row["id"]},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            response.read(1024)
