"""Deliver notification outbox rows without mutating investigation state."""

from __future__ import annotations

import logging
import os
import threading

from incident_agent.notifications.notifier import Notifier
from incident_agent.shared.config import configure_logging
from incident_agent.shared.lifecycle import stop_on_signals
from incident_agent.storage.store import build_store

LOG = logging.getLogger(__name__)
POLL_SECONDS = 0.5


def loop(notifier: Notifier, stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            notifier.deliver_pending()
        except Exception as exc:  # noqa: BLE001 - the outbox keeps every undelivered row
            LOG.error("delivery error: %s", type(exc).__name__)
        stop.wait(POLL_SECONDS)


def main() -> None:
    configure_logging("notifier")
    store = build_store(dsn=os.environ.get("DATABASE_URL"), persist_path=os.environ.get("STORE_PATH"))
    notifier = Notifier(store)
    LOG.info("running channels=%s", ",".join(sorted(notifier.senders)))
    with stop_on_signals() as stop:
        loop(notifier, stop)
    store.close()
    LOG.info("stopped")


if __name__ == "__main__":
    main()
