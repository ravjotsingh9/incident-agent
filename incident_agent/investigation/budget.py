"""What one investigation may spend, and what it has spent: tokens, cost, model calls, and time."""

from __future__ import annotations

import threading
import time
from typing import Any, Optional

from incident_agent.shared.config import cost_cap_state, investigation_budget
from incident_agent.storage.store import Store


class BudgetExceeded(RuntimeError):
    pass


class BudgetTracker:
    def __init__(self, store: Store, investigation: dict[str, Any], replay: bool) -> None:
        self.store = store
        self.investigation_id = investigation["id"]
        self.replay = replay
        self.limits = investigation_budget()
        # A retry continues the budget that earlier attempts already spent.
        self.tokens = int(investigation.get("token_used") or 0)
        self.cost = float(investigation.get("cost_used") or 0.0)
        self.calls = int(investigation.get("provider_attempts") or 0)
        self.started = time.monotonic()
        self._lock = threading.Lock()

    def add_usage(self, tokens: int, cost: float) -> None:
        with self._lock:
            self.tokens += tokens
            self.cost += cost

    def take_call(self) -> None:
        """Count one model request before it leaves, or refuse it at the cap."""
        with self._lock:
            if self.calls_left() < 1:
                raise BudgetExceeded(self.call_cap_reason())
            self.calls += 1
            # Stored first, so a later attempt continues this count even after a crash.
            self.store.update_investigation(self.investigation_id, provider_attempts=self.calls)

    def calls_left(self) -> int:
        return int(self.limits["call_cap"]) - self.calls

    def call_cap_reason(self) -> str:
        return f"model call cap of {self.limits['call_cap']:g}"

    def deadline(self) -> float:
        return self.started + self.limits["diagnosis_seconds"]

    def time_cap_reason(self) -> str:
        return f"diagnosis time cap of {self.limits['diagnosis_seconds']:g} seconds"

    def assess_deadline(self) -> Optional[float]:
        """None in a replay, which has no clock."""
        return None if self.replay else self.started + self.limits["assess_seconds"]

    def assess_cap_reason(self) -> str:
        return f"assessment time cap of {self.limits['assess_seconds']:g} seconds"

    def check(self) -> None:
        """Runs before every model and tool step. Replay has no clock."""
        if self.tokens >= self.limits["token_cap"]:
            raise BudgetExceeded(f"token cap of {self.limits['token_cap']:g}")
        if cost_cap_state()["cost_cap_active"] and self.cost >= self.limits["cost_cap"]:
            raise BudgetExceeded(f"cost cap of {self.limits['cost_cap']:g}")
        if not self.replay and time.monotonic() > self.deadline():
            raise BudgetExceeded(self.time_cap_reason())
