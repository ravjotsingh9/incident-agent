"""The system definition: loading, the empty default, and the lookups that read it."""

from __future__ import annotations

from typing import Any

import pytest

from incident_agent.shared.system import (
    Action,
    Playbook,
    System,
    ConfigurationError,
    action_target,
    expected_effect,
    load_system,
    playbook_for,
)
from incident_agent.tools.kubernetes.environment import KUBERNETES
from tests.sample_system import LIBRARY

NOT_A_SYSTEM = {"name": "library"}


def test_the_setting_names_the_system(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INCIDENT_SYSTEM", "tests.sample_system:LIBRARY")
    assert load_system() is LIBRARY
    assert load_system("tests.sample_system:LIBRARY") is LIBRARY


@pytest.mark.parametrize("value", [None, "", " "])
def test_without_a_setting_the_system_is_empty(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    monkeypatch.delenv("INCIDENT_SYSTEM", raising=False)
    if value is not None:
        monkeypatch.setenv("INCIDENT_SYSTEM", value)
    system = load_system()
    assert system == System() and not system.services and not system.actions and not system.playbooks
    diagnosis = {"diagnosis_detail": {"service": "catalog", "cause_category": "bad_release"}}
    assert playbook_for(system, diagnosis) is None


@pytest.mark.parametrize(
    "value", ["tests.sample_system", "tests.no_such_module:X", "tests.sample_system:MISSING", "tests.shared.test_system:NOT_A_SYSTEM"]
)
def test_a_wrong_setting_stops_with_its_name(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("INCIDENT_SYSTEM", value)
    with pytest.raises(ConfigurationError, match="INCIDENT_SYSTEM") as failure:
        load_system()
    assert value in str(failure.value)


def test_a_playbook_cannot_name_an_unknown_action() -> None:
    with pytest.raises(ValueError, match="no action rebuild"):
        System(playbooks={("catalog", "bad_release"): Playbook("rebuild", "catalog")})


PLAYBOOK = Playbook("undo", "deployment/web")
CLUSTER: dict[str, Any] = {"actions": {"undo": Action("Undo {service}.")}, "playbooks": {("deployment/web", "bad_release"): PLAYBOOK}}


@pytest.mark.parametrize(
    ("playbooks_for", "found", "planned"),
    [
        ("production", {"namespace": "production"}, True),
        ("production", {"namespace": "staging"}, False),
        ("production", {"namespace": ""}, False),
        ("production", {"namespace": None}, False),
        ("production", {}, False),
        # A diagnosis of a cluster under a system that names no namespace.
        ("", {"namespace": "production"}, False),
        ("", {"namespace": ""}, False),
        ("", {}, True),
    ],
)
def test_a_diagnosis_selects_a_playbook_only_in_its_namespace(playbooks_for: str, found: Any, planned: bool) -> None:
    system = System(playbook_namespace=playbooks_for, **CLUSTER)
    detail = {"service": "deployment/web", "cause_category": "bad_release", **found}
    assert playbook_for(system, {"diagnosis_detail": detail}) == (PLAYBOOK if planned else None)


def test_a_cluster_with_playbooks_must_name_their_namespace() -> None:
    with pytest.raises(ValueError, match="needs a playbook_namespace"):
        System(environment=KUBERNETES, **CLUSTER)
    assert System(environment=KUBERNETES).playbook_namespace == ""


@pytest.mark.parametrize("name", ["Production", "all", "shop web", "-shop", "shop/x", "a" * 64])
def test_a_playbook_namespace_must_name_one_namespace(name: str) -> None:
    with pytest.raises(ValueError, match="is not the name of one namespace"):
        System(playbook_namespace=name, **CLUSTER)


def test_lookups_read_the_diagnosis_and_the_system() -> None:
    def planned(detail: object) -> Playbook | None:
        return playbook_for(LIBRARY, {"diagnosis_detail": detail})

    assert planned({"service": "loans", "cause_category": "bad_release"}) == Playbook("restore_version", "loans")
    assert planned({"service": "loans", "cause_category": "unknown"}) is None
    assert planned(None) is None and planned("loans bad_release") is None
    assert action_target(LIBRARY, "rebuild_index", "catalog") == "index"
    assert action_target(LIBRARY, "restore_version", "catalog") == "catalog"
    assert expected_effect(LIBRARY, "restore_version", "loans") == "Return loans to its previous version."
    assert expected_effect(LIBRARY, "drop_tables", "loans") == "No recorded effect."
