"""The budget of one investigation, without a runtime."""

from __future__ import annotations

from typing import Any

import pytest

from incident_agent.investigation import budget as module
from incident_agent.investigation.budget import BudgetExceeded, BudgetTracker
from incident_agent.storage.store import MemoryStore


def tracker(replay: bool = False, **spent: Any) -> BudgetTracker:
    store = MemoryStore()
    return BudgetTracker(store, {**store.ensure_investigation("inv-1", "catalog"), **spent}, replay)


def test_calls_continue_from_the_stored_count_and_stop_at_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INVESTIGATION_CALL_CAP", "3")
    budget = tracker(provider_attempts=2)
    budget.take_call()
    assert budget.calls_left() == 0 and budget.store.get_investigation("inv-1")["provider_attempts"] == 3
    with pytest.raises(BudgetExceeded, match="model call cap of 3"):
        budget.take_call()
    assert budget.calls == 3


def test_tokens_and_cost_have_their_own_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INVESTIGATION_TOKEN_CAP", "100")
    budget = tracker(token_used=60)
    budget.add_usage(39, 5000.0)
    budget.check()  # The cost cap needs configured rates.
    budget.add_usage(1, 0.0)
    with pytest.raises(BudgetExceeded, match="token cap of 100"):
        budget.check()
    monkeypatch.setenv("LLM_COST_PER_1K_INPUT", "0.01")
    monkeypatch.setenv("LLM_COST_PER_1K_OUTPUT", "0.01")
    with pytest.raises(BudgetExceeded, match="cost cap"):
        tracker(cost_used=5000.0).check()


def test_only_a_live_run_has_a_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    live, replayed = tracker(), tracker(replay=True)
    late = live.deadline() + 60
    monkeypatch.setattr(module.time, "monotonic", lambda: late)
    replayed.check()
    with pytest.raises(BudgetExceeded, match="diagnosis time cap"):
        live.check()
