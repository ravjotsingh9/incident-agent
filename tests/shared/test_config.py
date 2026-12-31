"""The settings that are numbers: a wrong one stops a service at its start, and the message names it."""

from __future__ import annotations

import threading
from typing import Any

import pytest

from incident_agent.api.local import process_one, start_core_services
from incident_agent.investigation import worker
from incident_agent.shared import config
from incident_agent.shared.system import ConfigurationError
from incident_agent.storage.store import MemoryStore
from tests.helpers import alert

NUMBERS = (
    "ALERT_GROUP_SECONDS", "LLM_COST_PER_1K_INPUT", "LLM_COST_PER_1K_OUTPUT",
    "INVESTIGATION_TOKEN_CAP", "INVESTIGATION_CALL_CAP", "INVESTIGATION_COST_CAP", "INVESTIGATION_SUBAGENT_CAP",
    "INVESTIGATION_ASSESS_SECONDS", "INVESTIGATION_DIAGNOSIS_SECONDS", "INVESTIGATION_PROGRESS_SECONDS",
)
WHOLE = ("INVESTIGATION_COMPACTION_CHARS", "LLM_REQUESTS_PER_MINUTE")
WRONG = [
    *((name, "-1") for name in NUMBERS + WHOLE),
    *((name, value) for name in ("INVESTIGATION_TOKEN_CAP", "LLM_REQUESTS_PER_MINUTE") for value in ("60k", "nan", "inf", " ")),
    *((name, "2.5") for name in WHOLE),
    ("LLM_REQUESTS_PER_MINUTE", "0"),
    ("ALERT_GROUP_SECONDS", "86401"), ("ALERT_GROUP_SECONDS", "1e300"),
]


@pytest.mark.parametrize(("name", "value"), WRONG)
def test_a_wrong_number_stops_the_worker_and_is_named(name: str, value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(name, value)
    stopped = threading.Event()
    stopped.set()  # A worker that accepts the value ends here at once.
    with pytest.raises(ConfigurationError, match=rf"^{name} must be a .*{value!r}$"):
        worker.loop(stopped)


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("name", NUMBERS + WHOLE)
def test_a_wrong_number_starts_no_investigation_in_one_process(name: str, live: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(name, "60k")
    store = MemoryStore()
    before = store.accept_alerts([alert()])[0]["investigation"]
    with pytest.raises(ConfigurationError, match=rf"^{name} must be a .*'60k'$"):
        start_core_services(store, "t" * 32, lambda: pytest.fail("no repair is asked for"))
    with pytest.raises(ConfigurationError, match=rf"^{name} must be a .*'60k'$"):
        process_one(store, live=live)
    assert store.get_investigation(before["id"]) == before


@pytest.mark.parametrize("name", ["INVESTIGATION_TOKEN_CAP", "LLM_REQUESTS_PER_MINUTE"])
def test_the_error_for_a_wrong_number_stays_short(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(name, "x" * 5000)
    stopped = threading.Event()
    stopped.set()
    with pytest.raises(ConfigurationError, match=name) as refused:
        worker.loop(stopped)
    assert len(str(refused.value)) < 200


def test_valid_and_empty_numbers_keep_their_meaning(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALERT_GROUP_SECONDS")
    defaults = {
        "token_cap": 60000, "call_cap": 30, "cost_cap": 5, "assess_seconds": 60,
        "diagnosis_seconds": 300, "progress_seconds": 180, "subagent_cap": 3,
    }
    assert config.investigation_budget() == defaults
    assert (config.cost_rates(), config.alert_group_seconds(), config.compaction_chars(40000), config.service_port(8081)) == ((0, 0), 30, 40000, 8081)
    for name in (*NUMBERS, *WHOLE, "PORT"):
        monkeypatch.setenv(name, "")
    assert config.investigation_budget() == defaults and config.alert_group_seconds() == 30
    assert config.compaction_chars(40000) == 40000 and config.service_port(8081) == 8081
    for name, value in {"INVESTIGATION_TOKEN_CAP": "6e4", "INVESTIGATION_COST_CAP": "0", "INVESTIGATION_COMPACTION_CHARS": "2500", "PORT": "0"}.items():
        monkeypatch.setenv(name, value)
    budget = config.investigation_budget()
    assert (budget["token_cap"], budget["cost_cap"]) == (60000, 0)
    assert config.compaction_chars(40000) == 2500 and config.service_port(8081) == 0


@pytest.mark.parametrize("value", ["80k", "-1", "65536", "80.5"])
def test_a_port_outside_the_range_is_refused(value: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PORT", value)
    with pytest.raises(ConfigurationError, match="^PORT must be a whole number from 0 to 65535"):
        config.service_port(8081)
