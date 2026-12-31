"""How a long-running service stops."""

from __future__ import annotations

import signal
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator, Optional

# Below the 10 seconds that Docker waits before it kills a container.
STOP_WAIT_SECONDS = 8.0


class StopEvent(threading.Event):
    """Remembers when it was set, so that everything a service does before it ends shares one time limit."""

    set_at: Optional[float] = None

    def set(self) -> None:
        if self.set_at is None:
            self.set_at = time.monotonic()
        super().set()


@contextmanager
def stop_on_signals() -> Iterator[StopEvent]:
    """An event that SIGTERM or SIGINT sets. A second signal ends the process as usual."""
    stop = StopEvent()
    previous = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT)}

    def handle(_number: int, _frame: Any) -> None:
        stop.set()
        restore()

    def restore() -> None:
        for number, handler in previous.items():
            signal.signal(number, handler)

    for number in previous:
        signal.signal(number, handle)
    try:
        yield stop
    finally:
        restore()
