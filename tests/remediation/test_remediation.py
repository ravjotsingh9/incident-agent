"""Approval state machine, policy checks, playbooks, rollback, and the remediator poll."""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from incident_agent.remediation import remediation
from incident_agent.remediation import remediator_service
from incident_agent.remediation.remediation import ActionConflict, RemediationExecutor
from incident_agent.shared.system import Action, ConfigurationError, Playbook, System, playbook_for
from incident_agent.storage.store import MemoryStore
from tests import sample_services
from tests.helpers import http, policy, run_together, supported
from tests.sample_app import FAULT_NAMES, inject_fault, load_state, reset_state, service_health, updating
from tests.sample_services import LibraryDriver, LibraryProbe, library_executors, start_stack, stop_stack
from tests.sample_system import LIBRARY

REPAIRS = {
    "stale-index-after-release": {("restore_version", "catalog")},
    "short-loans-timeout": {("restore_timeout", "catalog")},
    "held-records": {("release_records", "records")},
    "bad-loans-release": {("restore_version", "loans")},
}


@pytest.fixture(autouse=True)
def fresh_remediator(monkeypatch: pytest.MonkeyPatch) -> None:
    reset_state()
    monkeypatch.setattr(remediator_service, "_RETRY_AT", {})
    monkeypatch.setattr(remediator_service, "_IN_FLIGHT", set())


def executor(store: Any, tmp_path: Path, mode: str, **changes: Any) -> RemediationExecutor:
    return RemediationExecutor(store, LibraryDriver(), LibraryProbe(), policy_path=policy(tmp_path, mode, **changes))


def events(store: Any, name: str) -> list[dict[str, Any]]:
    return [row for row in store.list_audit() if row["event"] == name]


# Playbooks ------------------------------------------------------------------------------


@pytest.mark.parametrize("fault", FAULT_NAMES)
def test_every_playbook_recovers_its_fault(fault: str, store: Any, tmp_path: Path) -> None:
    inject_fault(fault)
    investigation = supported(store, fault)
    planned = playbook_for(LIBRARY, investigation)
    result = executor(store, tmp_path, "auto-remediate").request(investigation, planned.action, planned.service)
    assert (planned.action, planned.service) in REPAIRS[fault]
    assert result["action"]["status"] == "succeeded", result
    health = service_health()
    assert health["alerts"] == [] and health["fault"] is None
    assert store.get_investigation(investigation["id"])["status"] == "closed"


@pytest.mark.parametrize("fault", FAULT_NAMES)
def test_unrelated_actions_do_not_recover_a_fault(fault: str, tmp_path: Path) -> None:
    for action in LIBRARY.actions:
        for service in ("catalog", "loans"):
            target = "records" if action == "release_records" else service
            if (action, target) in REPAIRS[fault] or (action, target) == ("restore_timeout", "loans"):
                continue
            reset_state()
            inject_fault(fault)
            store = MemoryStore()
            result = executor(store, tmp_path, "auto-remediate", blast_radius=9).request(supported(store, fault), action, target)
            assert result["action"]["status"] == "rolled_back", (action, target)
            assert service_health()["alerts"], (action, target)


def test_a_missing_policy_file_allows_no_action(tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INCIDENT_HOME", str(tmp_path / "empty"))
    with pytest.raises(FileNotFoundError):
        RemediationExecutor(store, LibraryDriver(), LibraryProbe()).request(supported(store, key="F-0"), "restore_version", "catalog")
    assert store.list_actions() == []
    # The file can also go away while the remediator runs.
    inject_fault("stale-index-after-release")
    before = load_state()
    runner = executor(store, tmp_path, "auto-remediate")
    runner.policy_path.unlink()
    with pytest.raises(FileNotFoundError):
        runner.request(supported(store), "restore_version", "catalog")
    assert store.list_actions() == [] and load_state() == before


def test_wrong_diagnosis_is_not_corrected_by_the_simulator(tmp_path: Path, store: Any) -> None:
    inject_fault("held-records")
    investigation = supported(store, "short-loans-timeout")
    planned = playbook_for(LIBRARY, investigation)
    assert planned.action == "restore_timeout"
    result = executor(store, tmp_path, "auto-remediate").request(investigation, planned.action, planned.service)
    assert result["action"]["status"] == "rolled_back"
    assert load_state()["records"]["held"] == 10


# Approval state machine -------------------------------------------------------------------


def awaiting(store: Any, tmp_path: Path, **changes: Any) -> tuple[RemediationExecutor, dict[str, Any]]:
    inject_fault("stale-index-after-release")
    runner = executor(store, tmp_path, "human-approval", **changes)
    return runner, runner.request(supported(store), "restore_version", "catalog")["action"]


def test_dry_run_denied_and_blocked_actions_cannot_be_approved(store: Any, tmp_path: Path) -> None:
    inject_fault("stale-index-after-release")
    before = load_state()
    planned = executor(store, tmp_path, "dry-run").request(supported(store, key="F-1"), "restore_version", "catalog")["action"]
    runner = executor(store, tmp_path, "human-approval")
    denied = runner.request(supported(store, key="F-2"), "restore_version", "catalog")["action"]
    denied = runner.deny(denied["id"], actor="console")["action"]
    blocked = runner.request(supported(store, key="F-3", confidence=0.1), "restore_version", "catalog")["action"]
    assert [row["status"] for row in (planned, denied, blocked)] == ["planned", "denied", "blocked"]
    for action in (planned, denied, blocked):
        for decide in (runner.approve, runner.deny):
            with pytest.raises(ActionConflict):
                decide(action["id"], actor="console")
    assert load_state() == before
    assert len(events(store, "approval_refused")) == 6
    assert store.list_investigations(open_only=True) == []


@pytest.mark.parametrize("outcome", ["planned", "denied", "blocked", "succeeded", "rolled_back"])
def test_a_store_that_fails_after_the_last_step_leaves_no_open_investigation(
    outcome: str, store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing looks at a finished action again, so its investigation must not need a later write to close."""
    runner = executor(store, tmp_path, "human-approval")
    if outcome != "rolled_back":
        inject_fault("stale-index-after-release")
    investigation = supported(store)
    request = (investigation, "restore_version", "catalog")
    update = store.update_investigation

    def refuse_to_close(investigation_id: str, lease_token: Any = None, **fields: Any) -> Any:
        if fields.get("status") == "closed":
            raise ConnectionError("the store went away")
        return update(investigation_id, lease_token, **fields)

    monkeypatch.setattr(store, "update_investigation", refuse_to_close)
    if outcome == "planned":
        policy(tmp_path, "dry-run")
        runner.request(*request)
    else:
        action = runner.request(*request)["action"]
        if outcome == "denied":
            runner.deny(action["id"], actor="console")
        elif outcome == "blocked":
            policy(tmp_path, "dry-run")
            runner.approve(action["id"], actor="console")
        else:
            if outcome == "rolled_back":
                monkeypatch.setattr(runner.health, "check", lambda: {})
                monkeypatch.setattr(remediation, "settle_seconds", lambda *_: 0.0)
            runner.execute(runner.approve(action["id"], actor="console")["action"])
    closed = store.get_investigation(investigation["id"])
    assert store.list_actions(investigation["id"])[0]["status"] == outcome
    assert closed["status"] == "closed" and closed["outcome_reason"] == f"remediation {outcome}"
    told = [row["body"]["status"] for row in store.list_notifications(investigation["id"])]
    assert told.count(outcome) == 1


def test_concurrent_approvals_execute_once(store: Any, tmp_path: Path) -> None:
    runner, action = awaiting(store, tmp_path)

    def approve(_: int) -> Any:
        claimed = runner.approve(action["id"], actor="console")["action"]
        return runner.execute(claimed)

    results = run_together(5, approve)
    assert len([row for row in results if isinstance(row, ActionConflict)]) == 4, results
    assert store.get_action(action["id"])["status"] == "succeeded"
    assert len([row for row in events(store, "executed") if row["detail"]["action"] == "restore_version"]) == 1


def test_a_decision_on_an_old_copy_of_the_action_is_refused(store: Any, tmp_path: Path) -> None:
    runner, action = awaiting(store, tmp_path)
    runner.deny(action["id"], actor="console")
    with pytest.raises(ActionConflict):
        runner._decide(action, "executing", {"actor": "console", "decision": "approve"}, "console")
    assert store.get_action(action["id"])["status"] == "denied"
    assert len(events(store, "approval_refused")) == 1


def test_a_decision_that_waited_uses_the_current_policy(store: Any, tmp_path: Path) -> None:
    runner, action = awaiting(store, tmp_path)
    found: list[Any] = []
    waiting = threading.Thread(target=lambda: found.append(runner.approve(action["id"], actor="console")["action"]))
    with runner.locks.decision:
        waiting.start()
        time.sleep(0.3)
        policy(tmp_path, "dry-run")
    waiting.join(10)
    assert found[0]["status"] == "blocked" and "dry-run" in found[0]["reason"]


def test_approval_checks_the_cooldown_again(store: Any, tmp_path: Path) -> None:
    runner, action = awaiting(store, tmp_path)
    other = executor(store, tmp_path, "auto-remediate").request(supported(store, key="F-2"), "add_copy", "catalog")
    assert other["action"]["executed_at"]
    policy(tmp_path, "human-approval")
    result = runner.approve(action["id"], actor="console")
    assert result["action"]["status"] == "blocked"
    assert "cooldown" in result["action"]["reason"]
    assert load_state()["catalog"]["version"] == "catalog:v2"


@pytest.mark.parametrize(
    ("change", "check"),
    [
        (lambda store, path, row: policy(path, "dry-run"), "mode"),
        (lambda store, path, row: policy(path, "human-approval", allowlist=["rebuild_index"]), "allowlist"),
        (lambda store, path, row: policy(path, "human-approval", blast_radius=0), "blast_radius"),
        (lambda store, path, row: policy(path, "human-approval", confidence_floor=0.99), "confidence_and_evidence"),
        (lambda store, path, row: store.update_investigation(row, verdict="unresolved"), "supported_verdict"),
    ],
)
def test_approval_runs_every_policy_check_again(change: Any, check: str, store: Any, tmp_path: Path) -> None:
    runner, action = awaiting(store, tmp_path)
    change(store, tmp_path, action["investigation_id"])
    result = runner.approve(action["id"], actor="console")
    assert result["action"]["status"] == "blocked"
    assert [row["check_name"] for row in result["checks"] if row["passed"] is False] == [check]
    assert load_state()["catalog"]["version"] == "catalog:v2"
    stored = [row for row in store.list_policy_checks([action["id"]]) if row["stage"] == "execution"]
    assert len(stored) == 6


def test_allowlist_is_checked_at_execution(store: Any, tmp_path: Path) -> None:
    runner, action = awaiting(store, tmp_path)
    claimed = runner.approve(action["id"], actor="console")["action"]
    runner.policy["allowlist"] = []
    assert runner.execute(claimed)["action"]["status"] == "rolled_back"
    assert load_state()["catalog"]["version"] == "catalog:v2"
    assert events(store, "executed") == []


# Policy -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fields", "changes", "check"),
    [
        ({"verdict": "contradicted"}, {}, "supported_verdict"),
        ({"cited_handles": []}, {}, "confidence_and_evidence"),
        ({"confidence": 0.69}, {}, "confidence_and_evidence"),
        ({}, {"allowlist": []}, "allowlist"),
    ],
)
def test_each_check_blocks_a_request(fields: Any, changes: Any, check: str, tmp_path: Path, store: Any) -> None:
    inject_fault("stale-index-after-release")
    before = load_state()
    values = {"mode": "auto-remediate", **changes}
    result = executor(store, tmp_path, values.pop("mode"), **values).request(supported(store, **fields), "restore_version", "catalog")
    assert result["action"]["status"] == "blocked"
    rows = store.list_policy_checks([result["action"]["id"]])
    assert [row["check_name"] for row in rows] == list(remediation.CHECK_NAMES)
    failed = [row["check_name"] for row in rows].index(check)
    assert [row["passed"] for row in rows] == [True] * failed + [False] + [None] * (5 - failed)
    assert load_state() == before


def test_unknown_action_is_blocked_and_audited(tmp_path: Path, store: Any) -> None:
    result = executor(store, tmp_path, "auto-remediate").request(supported(store), "delete_cluster", "catalog")
    assert result["action"]["status"] == "blocked"
    assert events(store, "remediation_blocked")


def test_blast_radius_counts_dependents(tmp_path: Path, store: Any) -> None:
    runner = executor(store, tmp_path, "dry-run", blast_radius=1)
    blocked = runner.request(supported(store, key="F-1"), "release_records", "records")["action"]
    assert blocked["status"] == "blocked"
    assert "records, catalog" in blocked["reason"]
    assert runner.request(supported(store, key="F-2"), "restore_timeout", "catalog")["action"]["status"] == "planned"


@pytest.mark.parametrize(
    ("edges", "affected"),
    [
        (["web orders", "orders db"], "db, orders, web"),
        (["a db", "b db", "web a", "web b", "shop web"], "db, a, b, web, shop"),  # two paths to web
        (["orders db", "web orders", "db web"], "db, orders, web"),  # a cycle through the target
        (["a db", "b a", "a b"], "db, a, b"),  # a cycle beside it
        (["db db", "orders db"], "db, orders"),
        (["db disk", "orders db", "orders mail"], "db, orders"),  # what the target needs is not affected
        (["web orders"], "db"),  # the graph does not know the target
    ],
)
def test_blast_radius_counts_every_dependent_once(edges: list[str], affected: str, tmp_path: Path) -> None:
    system = replace(LIBRARY, dependencies=tuple((*edge.split(), "http") for edge in edges))
    count = len(affected.split(", "))
    for limit in (count - 1, count):
        store = MemoryStore(system=system)
        result = executor(store, tmp_path, "dry-run", blast_radius=limit).request(supported(store), "restart_service", "db")
        check = next(row for row in result["checks"] if row["check_name"] == "blast_radius")
        assert check["passed"] is (count <= limit)
        assert f"affects {count} " in check["reason"] and f"({affected})" in check["reason"]


def test_investigation_identity_cannot_execute(store: Any) -> None:
    with pytest.raises(PermissionError):
        RemediationExecutor(store, LibraryDriver(), LibraryProbe(), identity="investigation").request(supported(store), "restore_version", "catalog")
    assert store.list_actions() == []


# Execution and rollback -------------------------------------------------------------------------


def test_follow_up_ignores_only_its_own_parent(tmp_path: Path, store: Any) -> None:
    inject_fault("stale-index-after-release")
    runner = executor(store, tmp_path, "auto-remediate")
    result = runner.request(supported(store), "restore_version", "catalog")
    assert result["action"]["status"] == "succeeded"
    assert len(events(store, "followup")) == 1
    state = load_state()
    assert state["catalog"]["index_fresh"] and state["index"]["entries"] == 8
    with updating() as state:
        state["catalog"]["index_fresh"] = False
    other = {"id": "act-other", "action": "restore_version", "service": "catalog"}
    assert runner._needs(LIBRARY.follow_ups[0], other, service_health(), runner.policy) is False


def test_follow_up_needs_the_allowlist(tmp_path: Path, store: Any) -> None:
    inject_fault("stale-index-after-release")
    result = executor(store, tmp_path, "auto-remediate", allowlist=["restore_version"]).request(
        supported(store), "restore_version", "catalog"
    )
    assert result["action"]["status"] == "rolled_back"
    assert load_state()["catalog"]["version"] == "catalog:v2"
    assert events(store, "followup") == []


def test_a_follow_up_over_the_blast_radius_does_not_run(tmp_path: Path, store: Any) -> None:
    inject_fault("stale-index-after-release")
    before = load_state()
    runner = executor(store, tmp_path, "auto-remediate", blast_radius=1)
    result = runner.request(supported(store), "restore_version", "catalog")
    # The parent affects only the catalog. Its follow-up touches the index, which the catalog needs.
    assert "affects 1 of 1" in next(row["reason"] for row in result["checks"] if row["check_name"] == "blast_radius")
    assert (result["action"]["status"], result["action"]["reason"]) == ("rolled_back", "health did not recover")
    after = load_state()
    assert (after["catalog"], after["index"]) == (before["catalog"], before["index"])
    assert events(store, "followup") == []
    [blocked] = events(store, "followup_blocked")
    assert blocked["investigation_id"] == result["action"]["investigation_id"]
    assert blocked["detail"] == {
        "action": "rebuild_index",
        "action_id": result["action"]["id"],
        "reason": "affects 2 services (index, catalog), over the limit of 1",
        "check": "blast_radius",
    }


@pytest.mark.parametrize(("limit", "later", "status"), [(1, 9, "rolled_back"), (2, 0, "succeeded")])
def test_a_follow_up_keeps_the_blast_radius_of_its_parent(
    tmp_path: Path, store: Any, limit: int, later: int, status: str
) -> None:
    runner, action = awaiting(store, tmp_path, blast_radius=limit)
    claimed = runner.approve(action["id"], actor="console")["action"]
    policy(tmp_path, "human-approval", blast_radius=later)
    assert runner.execute(claimed)["action"]["status"] == status
    assert len(events(store, "followup_blocked")) == (status == "rolled_back")


def test_an_unreadable_graph_stops_only_the_follow_up(
    tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, action = awaiting(store, tmp_path)
    before = load_state()
    claimed = runner.approve(action["id"], actor="console")["action"]

    def broken(service: str) -> list[str]:
        raise ConnectionError("no route, token=hidden")

    monkeypatch.setattr(store, "get_dependents", broken)
    assert runner.execute(claimed)["action"]["status"] == "rolled_back"
    after = load_state()
    assert (after["catalog"], after["index"]) == (before["catalog"], before["index"])
    assert events(store, "followup") == []
    [blocked] = events(store, "followup_blocked")
    assert blocked["detail"]["reason"] == "the affected services could not be read: ConnectionError"
    assert "hidden" not in str(store.list_audit())


def test_rollback_restores_prior_values(tmp_path: Path, store: Any) -> None:
    inject_fault("held-records")
    result = executor(store, tmp_path, "auto-remediate").request(supported(store), "add_copy", "catalog")
    assert result["action"]["status"] == "rolled_back"
    assert result["action"]["prior_values"] == [["catalog", "copies", 1]]
    assert load_state()["catalog"]["copies"] == 1


def test_failed_rollback_is_reported(tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    inject_fault("held-records")
    runner = executor(store, tmp_path, "auto-remediate")

    def broken(prior: Any) -> None:
        raise OSError("state is read-only")

    monkeypatch.setattr(runner.driver, "restore", broken)
    investigation = supported(store)
    result = runner.request(investigation, "add_copy", "catalog")
    assert result["action"]["status"] == "rollback_failed"
    assert "rollback_failed" in [row["body"]["status"] for row in store.list_notifications(investigation["id"])]
    assert store.get_investigation(investigation["id"])["status"] == "closed"


def test_interrupted_action_is_finished_after_a_restart(tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    runner, action = awaiting(store, tmp_path)
    claimed = runner.approve(action["id"], actor="console")["action"]
    monkeypatch.setattr(runner, "_health_after_action", lambda *_: (_ for _ in ()).throw(SystemExit()))
    with pytest.raises(SystemExit):
        runner.execute(claimed)
    assert store.get_action(action["id"])["status"] == "verifying_health"
    remediator_service.resume_interrupted(store, library_executors(store))
    # The image rollback alone leaves the cache cold, so the resumed action must roll back.
    assert store.get_action(action["id"])["status"] == "rolled_back"
    assert load_state()["catalog"]["version"] == "catalog:v2"


def test_a_restart_after_the_follow_up_undoes_both_changes(
    tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, action = awaiting(store, tmp_path)
    broken = load_state()
    claimed = runner.approve(action["id"], actor="console")["action"]
    checks = iter([runner._health_after_action])

    def stop_in_the_second_wait(*arguments: Any) -> dict[str, Any]:
        check = next(checks, None)
        if check is None:
            raise SystemExit
        return check(*arguments)

    monkeypatch.setattr(runner, "_health_after_action", stop_in_the_second_wait)
    with pytest.raises(SystemExit):
        runner.execute(claimed)
    warmed, stored = load_state(), store.get_action(action["id"])
    assert warmed["catalog"]["version"] != broken["catalog"]["version"] and warmed["catalog"]["index_fresh"]
    assert stored["status"] == "verifying_health"
    changed = {(section, field) for section, field, _ in stored["prior_values"]}
    assert {("catalog", "version"), ("catalog", "index_fresh")} <= changed

    restarted = executor(store, tmp_path, "human-approval")
    monkeypatch.setattr(restarted, "_health_after_action", lambda *_: {"alerts": [{"status": "firing", "name": "X"}]})
    assert restarted.resume(stored)["action"]["status"] == "rolled_back"
    restored = load_state()
    assert (restored["catalog"], restored["index"]) == (broken["catalog"], broken["index"])


def test_a_follow_up_cannot_reopen_a_finished_action(tmp_path: Path, store: Any) -> None:
    runner, action = awaiting(store, tmp_path)
    claimed = runner.approve(action["id"], actor="console")["action"]
    finished = runner.execute(claimed)["action"]
    before = load_state()
    runner._follow_up(LIBRARY.follow_ups[0], {**finished, "status": "verifying_health"}, "remediator")
    assert store.get_action(action["id"]) == finished and load_state() == before


class RecordingSystem:
    """A driver and a probe that know nothing about the library."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    def apply(self, action: str, service: str, before: Any = None) -> list[list[Any]]:
        if before:
            before([["old", "value", 1]])
        self.calls.append(("apply", action, service))
        return [["old", "value", 1]]

    def restore(self, prior: list[list[Any]]) -> None:
        self.calls.append(("restore", str(prior)))

    def check(self) -> dict[str, Any]:
        return {"alerts": [{"status": "firing", "name": "X"}]}


def test_the_executor_works_on_any_system_it_is_given(tmp_path: Path, store: Any) -> None:
    system, before = RecordingSystem(), load_state()
    runner = RemediationExecutor(store, system, system, policy_path=policy(tmp_path, "auto-remediate"))
    result = runner.request(supported(store), "restore_version", "catalog")
    assert result["action"]["status"] == "rolled_back"
    assert system.calls == [("apply", "restore_version", "catalog"), ("restore", "[['old', 'value', 1]]")]
    assert load_state() == before


HEALTHY = {"catalog": {"healthy": True, "p95_ms": 40}, "loans": {"healthy": True}, "records": {"healthy": True}}


@pytest.mark.parametrize(
    "answer",
    [{}, {"alerts": []}, {"catalog": HEALTHY["catalog"]}, {**HEALTHY, "records": None}, {**HEALTHY, "loans": {"error_ratio": 0.0}}],
)
def test_a_health_answer_without_evidence_is_not_a_recovery(
    tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any]
) -> None:
    assert remediation.recovered(HEALTHY, LIBRARY.health_services) and not remediation.recovered(answer, LIBRARY.health_services)
    system = RecordingSystem()
    monkeypatch.setattr(system, "check", lambda: answer)
    runner = RemediationExecutor(store, system, system, policy_path=policy(tmp_path, "auto-remediate"))
    result = runner.request(supported(store), "add_copy", "catalog")
    assert (result["action"]["status"], result["action"]["health_result"]) == ("rolled_back", "not_recovered")
    assert system.calls[-1][0] == "restore"


def test_a_slow_service_is_not_a_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    for p95, healthy in ((80, True), (81, False)):
        answer = {"catalog": {"healthy": True, "p95_ms": p95}, "loans": {"healthy": True}, "records": {"healthy": True}, "alerts": []}
        monkeypatch.setattr(sample_services, "service_health", lambda answer=answer: answer)
        health = LibraryProbe().check()
        assert remediation.recovered(health, LIBRARY.health_services) is healthy


def test_without_health_services_no_repair_counts() -> None:
    assert not remediation.recovered({**HEALTHY, "alerts": []}, ())


def test_a_policy_without_an_allowlist_allows_the_actions_of_the_system(tmp_path: Path) -> None:
    path = tmp_path / "open.yaml"
    path.write_text("mode: auto-remediate\n", encoding="utf-8")
    assert remediation.load_policy(path, System())["allowlist"] == []
    assert remediation.policy_allowlist(remediation.load_policy(path, System())) == set()
    assert remediation.load_policy(path, LIBRARY)["allowlist"] == [
        "add_copy", "clear_index", "rebuild_index", "release_records",
        "restart_service", "restore_timeout", "restore_version", "switch_search",
    ]


INVALID_POLICIES = [
    ("allow_list:\n  - add_copy", "allow_list"),
    ("blast-radius: 0", "blast-radius"),
    ("extra:\n  allowlist: add_copy", "extra"),
    ("allowlist:\n  - add_copy\nallowlist:\n  - clear_index", "allowlist"),
    ("blast_radius: 0\n\tblast_radius: 9", "blast_radius"),
    ("mode: dry-run", "mode"),  # repeated
    ("allowlist: add_copy", "allowlist"),
    ('allowlist: "[]"', "allowlist"),
    ('"blast_radius": 0\nblast_radius: 9', "blast_radius"),
    ("{blast_radius: 0, blast_radius: 9}", "blast_radius"),
    ("cooldown_seconds: !!python/object/apply:time.time []", "cooldown_seconds"),
    ("allowlist:\n  add_copy: true", "allowlist"),
    ("allowlist:\n  - 7", "allowlist"),
    ("allowlist:\n  - true", "allowlist"),
    ('allowlist:\n  - ""', "allowlist"),
    *(
        (f"confidence_floor: {value}", "confidence_floor")
        for value in ("nan", ".nan", ".inf", "NaN", '"nan"', "inf", "-inf", "1e999", "-0.1", "1.01", "70", "true", "null", "high", "", "\n  - 0.7", "9" * 400)
    ),
    *((f"cooldown_seconds: {value}", "cooldown_seconds") for value in ("nan", "inf", "-1", "false", "30s", "")),
    *((f"blast_radius: {value}", "blast_radius") for value in ("nan", "inf", "-1", "1.5", "true", "many", "")),
    ("  blast_radius: 0", "blast_radius"),  # indented, so it belongs to the mode
    ("allowlist", "allowlist"),
]


@pytest.mark.parametrize(("lines", "key"), INVALID_POLICIES)
def test_an_invalid_policy_is_refused_and_names_the_key(lines: str, key: str, tmp_path: Path) -> None:
    path = tmp_path / "policy.yaml"
    path.write_text(f"mode: auto-remediate\n{lines}\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match=rf"^policy\.yaml.*{key}"):
        remediation.load_policy(path, LIBRARY)


@pytest.mark.parametrize("mode", ["surprise", "Auto-Remediate", "true", "null", ""])
def test_an_unknown_mode_is_refused(mode: str, tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="mode must be one of"):
        remediation.load_policy(policy(tmp_path, mode), LIBRARY)


def test_a_policy_that_is_not_text_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "policy.yaml"
    path.write_bytes(b"mode: \xff\n")
    with pytest.raises(ConfigurationError, match="cannot be read"):
        remediation.load_policy(path, LIBRARY)


def test_the_error_for_a_wrong_policy_value_stays_short(tmp_path: Path) -> None:
    """Nested aliases stand for a very large value, which the message must not write out."""
    path = tmp_path / "policy.yaml"
    levels = ["  - &a0 [x, x, x, x, x, x, x, x]"] + [f"  - &a{n} [{', '.join([f'*a{n - 1}'] * 8)}]" for n in range(1, 6)]
    path.write_text("allowlist:\n" + "\n".join(levels) + "\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="allowlist must be a list") as refused:
        remediation.load_policy(path, LIBRARY)
    assert len(str(refused.value)) < 1000


def test_valid_policies_keep_their_meaning(tmp_path: Path) -> None:
    path = tmp_path / "policy.yaml"
    defaults = {
        "mode": "dry-run", "confidence_floor": 0.7, "cooldown_seconds": 30, "blast_radius": 1, "allowlist": sorted(LIBRARY.actions)
    }
    for lines, changes in (
        ("", {}),
        ("# only a comment", {}),
        ("confidence_floor: 0\ncooldown_seconds: 0\nblast_radius: 0", {"confidence_floor": 0, "cooldown_seconds": 0, "blast_radius": 0}),
        ("confidence_floor: 1\ncooldown_seconds: 1e3\nblast_radius: 2.0", {"confidence_floor": 1, "cooldown_seconds": 1000, "blast_radius": 2}),
        ("mode: 'human-approval' # a person", {"mode": "human-approval"}),
        ("allowlist:", {"allowlist": []}),
        ("allowlist: []", {"allowlist": []}),
        ("allowlist: [add_copy, clear_index]", {"allowlist": ["add_copy", "clear_index"]}),
        ('"allowlist":\n  - add_copy', {"allowlist": ["add_copy"]}),
        ("allowlist:\n  - 'a # b'", {"allowlist": ["a # b"]}),
        ("confidence_floor: 7e-1", {"confidence_floor": 0.7}),
        ("allowlist:\n- add_copy\n- 'clear_index'", {"allowlist": ["add_copy", "clear_index"]}),
    ):
        path.write_text(lines + "\n", encoding="utf-8")
        assert remediation.load_policy(path, LIBRARY) == {**defaults, **changes}, lines


WRONG_POLICY = "mode: auto-remediate\nblast_radius: 9\nallow_list:\n  - add_copy\n"


def test_no_request_or_approval_runs_under_an_invalid_policy(store: Any, tmp_path: Path) -> None:
    runner, action = awaiting(store, tmp_path)
    before = load_state()
    runner.policy_path.write_text(WRONG_POLICY, encoding="utf-8")
    other = supported(store, key="F-2")
    with pytest.raises(ConfigurationError, match="allow_list"):
        runner.request(other, "restore_version", "catalog")
    with pytest.raises(ConfigurationError, match="allow_list"):
        runner.approve(action["id"], actor="console")
    assert store.list_actions(other["id"]) == []
    assert store.get_action(action["id"])["status"] == "awaiting_approval"
    assert load_state() == before and events(store, "executed") == []


def test_a_policy_replaced_during_the_read_is_not_mixed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path, newer = policy(tmp_path, "auto-remediate", allowlist=["add_copy"]), tmp_path / "newer.yaml"
    newer.write_text(WRONG_POLICY, encoding="utf-8")
    read = Path.read_text

    def read_then_replace(self: Path, *arguments: Any, **options: Any) -> str:
        text = read(self, *arguments, **options)
        if newer.exists():
            newer.replace(path)
        return text

    monkeypatch.setattr(Path, "read_text", read_then_replace)
    assert remediation.load_policy(path, LIBRARY)["allowlist"] == ["add_copy"]
    with pytest.raises(ConfigurationError, match="allow_list"):
        remediation.load_policy(path, LIBRARY)


def test_an_unfinished_repair_is_rolled_back_under_an_invalid_policy(store: Any, tmp_path: Path) -> None:
    path = tmp_path / "wrong.yaml"
    path.write_text(WRONG_POLICY, encoding="utf-8")
    action = interrupted(store, "stopped", 0)
    # Its stale index would need the follow-up `rebuild_index`.
    system = LibrarySystem()
    remediator_service.resume_interrupted(
        store, lambda: RemediationExecutor(store, system, system, policy_path=path, system=LIBRARY)
    )
    assert store.get_action(action["id"])["status"] == "rolled_back"
    assert system.calls == [("restore", str([["old", "value", 1]]))]


def test_deny_works_under_an_invalid_policy_and_approve_does_not(store: Any, tmp_path: Path) -> None:
    runner, action = awaiting(store, tmp_path)
    runner.policy_path.write_text(WRONG_POLICY, encoding="utf-8")
    later = RemediationExecutor(store, LibraryDriver(), LibraryProbe(), policy_path=runner.policy_path)
    with pytest.raises(ConfigurationError, match="allow_list"):
        remediator_service.start_approval(later, action["id"], "console")
    assert store.get_action(action["id"])["status"] == "awaiting_approval"
    assert later.deny(action["id"], actor="console")["action"]["status"] == "denied"
    assert load_state()["catalog"]["version"] == "catalog:v2"


def test_a_new_executor_does_not_execute_under_an_invalid_policy(store: Any, tmp_path: Path) -> None:
    runner, action = awaiting(store, tmp_path)
    claimed = runner.approve(action["id"], actor="console")["action"]
    runner.policy_path.write_text(WRONG_POLICY, encoding="utf-8")
    later = RemediationExecutor(store, LibraryDriver(), LibraryProbe(), policy_path=runner.policy_path)
    with pytest.raises(ConfigurationError, match="allow_list"):
        later.execute(claimed)
    assert load_state()["catalog"]["version"] == "catalog:v2"
    # The approved one keeps the policy that it was approved under.
    assert runner.execute(claimed)["action"]["status"] == "succeeded"


def test_a_poll_under_an_invalid_policy_records_the_key(store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "wrong.yaml"
    path.write_text(WRONG_POLICY, encoding="utf-8")
    monkeypatch.setattr(remediation, "policy_path", lambda: path)
    row = supported(store)
    remediator_service.poll_pending(store, library_executors(store), now=0)
    assert store.list_actions(row["id"]) == []
    [failure] = events(store, "remediator_poll_failed")
    assert "allow_list" in str(failure)


class LibrarySystem(RecordingSystem):
    """The library with only one fault: its index is stale until it is built again."""

    def check(self) -> dict[str, Any]:
        fresh = ("apply", "rebuild_index", "catalog") in self.calls
        return {"catalog": {"healthy": fresh, "index_fresh": fresh}, "loans": {"healthy": True}, "records": {"healthy": True}}


@pytest.mark.parametrize("allowed", [["restore_version", "rebuild_index"], ["restore_version"]])
def test_another_system_declares_its_own_follow_up(tmp_path: Path, allowed: list[str]) -> None:
    store, system = MemoryStore(system=LIBRARY), LibrarySystem()
    runner = RemediationExecutor(
        store, system, system, policy_path=policy(tmp_path, "auto-remediate", allowlist=allowed), system=LIBRARY
    )
    planned = playbook_for(LIBRARY, {"diagnosis_detail": {"service": "catalog", "cause_category": "bad_release"}})
    assert planned == Playbook("restore_version", "catalog")
    result = runner.request(supported(store), planned.action, planned.service)
    assert result["action"]["status"] == ("succeeded" if len(allowed) == 2 else "rolled_back")
    assert (("apply", "rebuild_index", "catalog") in system.calls) == (len(allowed) == 2)


def interrupted(store: Any, owner: str, seconds: float) -> dict[str, Any]:
    """An action that `owner` started and did not finish. Its claim lasts for `seconds`."""
    row = supported(store)
    store.create_action(
        {"id": "act-1", "investigation_id": row["id"], "mode": "auto-remediate", "action": "restore_version", "service": "catalog"}, []
    )
    store.transition_action("act-1", "requested", "executing", claim=(owner, seconds), executed_at=time.time())
    return store.transition_action(
        "act-1", "executing", "verifying_health", claim=(owner, seconds), prior_values=[["old", "value", 1]]
    )


class FailingProbe(RecordingSystem):
    """The health checks in `failures`, counted from 1, raise. The others give `answer`."""

    def __init__(self, failures: Any, answer: dict[str, Any]) -> None:
        super().__init__()
        self.failures, self.answer, self.checks = failures, answer, 0

    def check(self) -> dict[str, Any]:
        self.checks += 1
        if self.checks in self.failures:
            raise ConnectionError("no route, token=hidden")
        return self.answer


def settling(seconds: float, **others: float) -> System:
    """The library with this limit for every action, except for those that are named."""
    actions = {name: replace(each, settle_seconds=others.get(name, seconds)) for name, each in LIBRARY.actions.items()}
    return replace(LIBRARY, actions=actions)


def run_action(store: Any, tmp_path: Path, plant: Any, resumed: bool, system: System = LIBRARY) -> dict[str, Any]:
    """The stored action after a new request, or after a resume by the poll loop."""
    path = policy(tmp_path, "auto-remediate", allowlist=["restore_version", "rebuild_index"])
    runner = RemediationExecutor(store, plant, plant, policy_path=path, system=system)
    if resumed:
        action_id = interrupted(store, "stopped", 0)["id"]
        remediator_service.resume_interrupted(store, lambda: runner)
    else:
        action_id = runner.request(supported(store), "restore_version", "catalog")["action"]["id"]
    return store.get_action(action_id)


@pytest.mark.parametrize("resumed", [False, True])
def test_a_probe_that_always_raises_undoes_the_change(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, resumed: bool
) -> None:
    system = FailingProbe(range(1, 100), HEALTHY)
    action = run_action(store, tmp_path, system, resumed)
    assert (action["status"], action["health_result"]) == ("rolled_back", "not_recovered")
    assert [call for call in system.calls if call[0] == "restore"] == [("restore", "[['old', 'value', 1]]")]
    assert store.get_investigation(action["investigation_id"])["status"] == "closed"
    [check] = events(store, "health_check")
    assert check["detail"] == {"recovered": False, "health": {"probe_error": "ConnectionError"}}
    assert "hidden" not in f"{store.list_audit()}{store.list_notifications(action['investigation_id'])}{caplog.text}"


@pytest.mark.parametrize("resumed", [False, True])
def test_a_probe_that_raises_once_does_not_undo_a_repair(store: Any, tmp_path: Path, resumed: bool) -> None:
    system = FailingProbe({1}, HEALTHY)
    action = run_action(store, tmp_path, system, resumed)
    assert (action["status"], system.checks) == ("succeeded", 2)
    assert "restore" not in [call[0] for call in system.calls]


STALE_INDEX = {**HEALTHY, "catalog": {"healthy": False, "index_fresh": False}}


def test_a_probe_that_raises_after_the_follow_up_undoes_both_changes(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system = FailingProbe(range(2, 100), STALE_INDEX)
    assert run_action(store, tmp_path, system, resumed=False)["status"] == "rolled_back"
    assert [call[:2] for call in system.calls] == [
        ("apply", "restore_version"), ("apply", "rebuild_index"), ("restore", "[['old', 'value', 1], ['old', 'value', 1]]")
    ]
    assert events(store, "health_check")[0]["detail"]["health"] == {"probe_error": "ConnectionError"}


def test_a_probe_that_raises_once_after_the_follow_up_does_not_undo_the_repair(store: Any, tmp_path: Path) -> None:
    class Recovering(FailingProbe):
        def check(self) -> dict[str, Any]:
            self.answer = HEALTHY if self.checks >= 1 else STALE_INDEX
            return super().check()

    system = Recovering({2}, STALE_INDEX)
    assert run_action(store, tmp_path, system, resumed=False)["status"] == "succeeded"
    assert [call[0] for call in system.calls] == ["apply", "apply"]


def test_a_probe_that_raises_after_the_rollback_keeps_the_outcome(store: Any, tmp_path: Path) -> None:
    system = FailingProbe({2}, {"alerts": [{"status": "firing", "name": "X"}]})
    assert run_action(store, tmp_path, system, resumed=False, system=settling(0))["status"] == "rolled_back"
    assert system.checks == 2


# The time that a repair needs to take effect ----------------------------------------------------------


class Plant(RecordingSystem):
    """Its clock moves only when somebody waits. The services are healthy `after` seconds from the last change."""

    def __init__(self, after: float, flag_at: float = 0.0, **others: float) -> None:
        super().__init__()
        self.now = self.changed = 0.0
        self.after, self.flag_at, self.others = after, flag_at, others

    def apply(self, action: str, service: str, before: Any = None) -> list[list[Any]]:
        self.changed, self.after = self.now, self.others.get(action, self.after)
        return super().apply(action, service, before)

    def restore(self, prior: list[list[Any]]) -> None:
        super().restore(prior)
        self.restored_at = self.now

    def check(self) -> dict[str, Any]:
        if self.now >= self.changed + self.after:
            return HEALTHY
        # The flag of a follow-up shows only when the service answers again.
        rebuilt = ("apply", "rebuild_index", "catalog") in self.calls
        flag = {"index_fresh": rebuilt} if self.now >= self.flag_at else {}
        return {**HEALTHY, "catalog": {"healthy": False, **flag}}

    def wait(self, seconds: float) -> bool:
        self.now += seconds
        return False

    def is_set(self) -> bool:
        return False


def settle(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plant: Plant, system: System, action: str = "add_copy"
) -> str:
    """The status of the action on the clock of the plant."""
    monkeypatch.setattr(remediation, "time", SimpleNamespace(time=time.time, monotonic=lambda: plant.now))
    runner = RemediationExecutor(store, plant, plant, policy_path=policy(tmp_path, "auto-remediate"), system=system)
    runner.stopping = plant
    return runner.request(supported(store), action, "catalog")["action"]["status"]


def test_the_default_limit_fits_a_rollout_and_an_alert_that_ends_late(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system = replace(LIBRARY, actions={name: Action(each.effect, each.target) for name, each in LIBRARY.actions.items()})
    plant = Plant(after=240)
    assert settle(store, tmp_path, monkeypatch, plant, system) == "succeeded"
    # It ends with the first healthy answer, and not with the limit.
    assert plant.now == 240


def test_a_service_that_stays_unhealthy_is_rolled_back_when_the_limit_ends(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant = Plant(after=1000)
    assert settle(store, tmp_path, monkeypatch, plant, settling(300, add_copy=45.5)) == "rolled_back"
    assert plant.restored_at == 45.5
    assert [name for name, *_ in plant.calls] == ["apply", "restore"]


@pytest.mark.parametrize(("needs", "status"), [(80, "succeeded"), (100, "rolled_back")])
def test_a_follow_up_has_its_own_limit(
    needs: float, status: str, store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant = Plant(after=1000, flag_at=7, rebuild_index=needs)
    system = settling(20, rebuild_index=90)
    assert settle(store, tmp_path, monkeypatch, plant, system, "restore_version") == status
    # It ran as soon as the health asked for it, and not at the end of the first limit.
    assert plant.changed == 7
    assert status == "succeeded" or plant.restored_at == 97


def test_a_short_limit_of_a_follow_up_does_not_end_the_wait_for_the_first_action(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant = Plant(after=1000, rebuild_index=50)
    assert settle(store, tmp_path, monkeypatch, plant, settling(60, rebuild_index=1), "restore_version") == "succeeded"


def test_a_refused_follow_up_leaves_the_repair_its_time(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant = Plant(after=30)
    monkeypatch.setattr(RemediationExecutor, "_needs", lambda *_: False)
    assert settle(store, tmp_path, monkeypatch, plant, settling(60), "restore_version") == "succeeded"
    assert [name for name, *_ in plant.calls] == ["apply"]


def test_a_resumed_action_waits_too(store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plant = Plant(after=50)
    monkeypatch.setattr(remediation, "time", SimpleNamespace(time=time.time, monotonic=lambda: plant.now))
    runner = RemediationExecutor(store, plant, plant, policy_path=policy(tmp_path, "auto-remediate"), system=settling(60))
    runner.stopping = plant
    interrupted(store, "stopped", 0)
    remediator_service.resume_interrupted(store, lambda: runner)
    assert store.get_action("act-1")["status"] == "succeeded" and plant.now == 50


def test_the_claim_outlives_a_long_wait(store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remediation, "CLAIM_SECONDS", 0.6)
    renewed, original = [], store.claim_action
    enough = threading.Event()

    def claim(action_id: str, owner: str, seconds: float) -> Any:
        if owner == "other":
            return original(action_id, owner, seconds)
        renewed.append(time.monotonic())
        if renewed[-1] - renewed[0] > 1.5:
            enough.set()
        return original(action_id, owner, seconds)

    monkeypatch.setattr(store, "claim_action", claim)
    refused: list[Any] = []

    class Waiting(RecordingSystem):
        def check(self) -> dict[str, Any]:
            assert enough.wait(10)
            refused.append(store.claim_action("act-1", "other", 0.6))
            return HEALTHY

    plant = Waiting()
    interrupted(store, "stopped", 0)
    runner = RemediationExecutor(store, plant, plant, policy_path=policy(tmp_path, "auto-remediate"), system=LIBRARY)
    remediator_service.resume_interrupted(store, lambda: runner)
    assert refused == [None] and store.get_action("act-1")["status"] == "succeeded"


def test_a_stopping_remediator_leaves_a_waiting_action_to_the_next_start(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stop, plant, checked = threading.Event(), Plant(after=1000, flag_at=1000), threading.Event()
    check = plant.check
    monkeypatch.setattr(plant, "check", lambda: (checked.set(), check())[1])
    path = policy(tmp_path, "auto-remediate")
    executors = remediator_service._stopped_by(
        stop, lambda: RemediationExecutor(store, plant, plant, policy_path=path, system=settling(60))
    )
    first, second = supported(store, key="F-1"), supported(store, key="F-2")
    poll = threading.Thread(target=remediator_service.loop, args=(store, executors, stop))
    poll.start()
    assert checked.wait(10)
    stop.set()
    poll.join(5)
    assert not poll.is_alive()
    # The change stays, no other repair starts, and nothing counts as a failed attempt.
    assert [name for name, *_ in plant.calls] == ["apply"] and events(store, "remediator_poll_failed") == []
    [action] = store.list_actions()
    assert action["status"] == "verifying_health" and action["investigation_id"] in (first["id"], second["id"])

    plant.now = 2000
    restarted = RemediationExecutor(store, plant, plant, policy_path=path, system=settling(60), owner="restarted")
    remediator_service.resume_interrupted(store, lambda: restarted)
    assert store.get_action(action["id"])["status"] == "succeeded"


def planned(store: Any, runner: RemediationExecutor, key: str, service: str) -> dict[str, Any]:
    """An action that waits for approval, with the playbook of a diagnosis that blames this service."""
    row = supported(store, key=key, diagnosis_detail={"service": service, "cause_category": "bad_release"})
    return runner.request(row, "restore_version", service)["action"]


def test_a_stop_starts_no_approved_repair_that_waits_for_its_turn(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stop, plant, checked = threading.Event(), Plant(after=1000, flag_at=1000), threading.Event()
    check = plant.check
    monkeypatch.setattr(plant, "check", lambda: (checked.set(), check())[1])
    locks, path = remediation.RemediationLocks(), policy(tmp_path, "human-approval", blast_radius=9)
    executors = remediator_service._stopped_by(
        stop, lambda: RemediationExecutor(store, plant, plant, policy_path=path, system=settling(60), locks=locks)
    )
    first, second = (planned(store, executors(), key, service) for key, service in (("F-1", "catalog"), ("F-2", "loans")))
    remediator_service.start_approval(executors(), first["id"], "console")
    assert checked.wait(10)
    remediator_service.start_approval(executors(), second["id"], "console")
    stop.set()
    remediator_service._finish_running_actions()
    assert remediator_service._IN_FLIGHT == set()
    assert plant.calls == [("apply", "restore_version", "catalog")]

    plant.now, plant.after = 2000, 0
    restarted = lambda: RemediationExecutor(store, plant, plant, policy_path=path, system=settling(60), owner="restarted")  # noqa: E731
    remediator_service.resume_interrupted(store, restarted)
    remediator_service.poll_pending(store, restarted, now=0)
    assert store.get_action(first["id"])["status"] == "succeeded"
    assert plant.calls == [("apply", "restore_version", "catalog")]
    # The second repair never ran. A person decides again, and then it does.
    [again] = store.list_actions(status="awaiting_approval")
    assert (again["investigation_id"], again["service"]) == (second["investigation_id"], "loans")
    runner = restarted()
    runner.execute(runner.approve(again["id"], "console")["action"])
    assert plant.calls[-1] == ("apply", "restore_version", "loans")


def crashed(store: Any, tmp_path: Path, entered: bool) -> dict[str, Any]:
    """An approved action of a process that was killed before the driver was called, or inside it."""
    runner = executor(store, tmp_path, "human-approval", blast_radius=9)
    runner.owner = "killed"
    action = runner.approve(planned(store, runner, "F-1", "loans")["id"], "console")["action"]
    if entered:
        def die(*_: Any) -> None:
            raise SystemExit

        runner.driver = SimpleNamespace(apply=die)
        with pytest.raises(SystemExit):
            runner.execute(action)
    store.release_action(action["id"], "killed")  # The claim of a killed process expires.
    assert store.get_action(action["id"])["status"] == "executing"
    return action


@pytest.mark.parametrize(
    ("mode", "changes", "outcome", "calls"),
    [
        ("human-approval", {}, "awaiting_approval", []),
        ("auto-remediate", {}, "succeeded", [("apply", "restore_version", "loans")]),
        ("auto-remediate", {"allowlist": ["clear_index"]}, "blocked", []),
        ("dry-run", {}, "planned", []),
    ],
)
def test_a_queued_repair_of_a_crashed_process_is_requested_again_under_the_policy_of_now(
    store: Any, tmp_path: Path, mode: str, changes: Any, outcome: str, calls: Any
) -> None:
    old, plant = crashed(store, tmp_path, entered=False), Plant(after=0)
    path = policy(tmp_path, mode, blast_radius=9, **changes)
    restarted = lambda: RemediationExecutor(store, plant, plant, policy_path=path, system=LIBRARY)  # noqa: E731
    remediator_service.resume_interrupted(store, restarted)
    stored = store.get_action(old["id"])
    assert (stored["status"], stored["superseded"], stored["executed_at"]) == ("blocked", True, None)
    remediator_service.poll_pending(store, restarted, now=0)
    [new] = [row for row in store.list_actions(old["investigation_id"]) if row["id"] != old["id"]]
    assert (new["status"], plant.calls) == (outcome, calls)


def failing_at_the_mark(store: Any, monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """The store refuses the write that comes just before the driver, as long as the list is not empty."""
    broken, transition = [True], store.transition_action

    def refuse(action_id: str, before: str, after: str, **fields: Any) -> Any:
        if broken and (before, after) == ("executing", "executing"):
            raise ConnectionError("the store is away")
        return transition(action_id, before, after, **fields)

    monkeypatch.setattr(store, "transition_action", refuse)
    return broken


def test_a_repair_that_never_starts_is_given_up_once(store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plant, path, investigation = Plant(after=0), policy(tmp_path, "auto-remediate"), supported(store)
    broken = failing_at_the_mark(store, monkeypatch)
    executors = lambda: RemediationExecutor(store, plant, plant, policy_path=path, system=LIBRARY)  # noqa: E731
    for turn in range(30):
        if turn == 20:
            broken.clear()  # The store works again. The operator was told that nothing runs, so nothing may run.
        remediator_service.resume_interrupted(store, executors)
        remediator_service.poll_pending(store, executors, now=turn * 1000.0)
    actions = store.list_actions(investigation["id"])
    assert len(actions) == remediation.START_ATTEMPTS and {row["status"] for row in actions} == {"blocked"}
    assert {row["executed_at"] for row in actions} == {None} and plant.calls == []
    [told] = store.list_notifications(investigation["id"])
    assert told["body"]["reason"] == "remediation could not start after 5 attempts"
    assert store.get_investigation(investigation["id"])["status"] == "closed"


def test_approvals_that_never_start_are_given_up_too(store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No poll fails here, because an approved repair starts outside of it."""
    plant, path, investigation = Plant(after=0), policy(tmp_path, "human-approval"), supported(store)
    failing_at_the_mark(store, monkeypatch)
    executors = lambda: RemediationExecutor(store, plant, plant, policy_path=path, system=LIBRARY)  # noqa: E731
    approved = 0
    for _ in range(12):
        remediator_service.poll_pending(store, executors, now=0)
        for action in store.list_actions(status="awaiting_approval"):
            approved += 1
            runner = executors()
            with pytest.raises(ConnectionError):
                runner.execute(runner.approve(action["id"], "console")["action"])
        remediator_service.resume_interrupted(store, executors)
    assert approved == remediation.START_ATTEMPTS and plant.calls == []
    told = [row["body"] for row in store.list_notifications(investigation["id"])]
    statuses = [body["status"] for body in told]
    assert (statuses.count("awaiting_approval"), statuses.count("blocked")) == (approved, 1)
    assert any("could not start after 5 attempts" in str(body.get("reason")) for body in told)
    assert store.get_investigation(investigation["id"])["status"] == "closed"


def test_a_closed_investigation_stays_closed(store: Any, tmp_path: Path) -> None:
    old, plant = crashed(store, tmp_path, entered=False), Plant(after=0)
    store.update_investigation(old["investigation_id"], status="closed", outcome_reason="closed by a person")
    told = len(store.list_notifications(old["investigation_id"]))
    path = policy(tmp_path, "auto-remediate", blast_radius=9)
    restarted = lambda: RemediationExecutor(store, plant, plant, policy_path=path, system=LIBRARY)  # noqa: E731
    for _ in range(3):
        remediator_service.resume_interrupted(store, restarted)
        remediator_service.poll_pending(store, restarted, now=0)
    [stored] = store.list_actions(old["investigation_id"])
    row = store.get_investigation(old["investigation_id"])
    assert (row["status"], row["outcome_reason"]) == ("closed", "closed by a person")
    assert (stored["status"], stored["executed_at"], plant.calls) == ("blocked", None, [])
    assert len(store.list_notifications(old["investigation_id"])) == told


def test_a_repair_that_crashed_inside_the_driver_is_given_up(store: Any, tmp_path: Path) -> None:
    old, plant = crashed(store, tmp_path, entered=True), Plant(after=0)
    path = policy(tmp_path, "auto-remediate", blast_radius=9)
    restarted = lambda: RemediationExecutor(store, plant, plant, policy_path=path, system=LIBRARY)  # noqa: E731
    remediator_service.resume_interrupted(store, restarted)
    remediator_service.poll_pending(store, restarted, now=0)
    [stored] = store.list_actions(old["investigation_id"])
    assert stored["status"] == "blocked" and "check the service" in stored["reason"] and plant.calls == []
    assert store.get_investigation(old["investigation_id"])["status"] == "closed"
    assert stored["reason"] in [row["body"].get("reason") for row in store.list_notifications(old["investigation_id"])]


def test_a_driver_that_does_not_call_before_still_has_its_values_restored(store: Any, tmp_path: Path) -> None:
    system = RecordingSystem()
    apply = system.apply
    system.apply = lambda action, service, before=None: apply(action, service)
    runner = RemediationExecutor(store, system, system, policy_path=policy(tmp_path, "auto-remediate"), system=settling(0))
    action = runner.request(supported(store), "add_copy", "catalog")["action"]
    assert action["status"] == "rolled_back" and system.calls[-1] == ("restore", str([["old", "value", 1]]))


def test_a_stop_starts_no_follow_up(store: Any, tmp_path: Path) -> None:
    plant, stop = Plant(after=1000), threading.Event()
    runner = RemediationExecutor(store, plant, plant, policy_path=policy(tmp_path, "auto-remediate"), system=settling(60))
    runner.stopping, check = stop, plant.check
    plant.check = lambda: (stop.set(), check())[1]
    with pytest.raises(remediation.RemediatorStopping):
        runner.request(supported(store), "restore_version", "catalog")
    [action] = store.list_actions()
    assert plant.calls == [("apply", "restore_version", "catalog")] and action["status"] == "verifying_health"


def test_every_executor_of_the_service_stops_with_it(monkeypatch: pytest.MonkeyPatch) -> None:
    served: list[Any] = []
    seen: list[bool] = []
    monkeypatch.setenv("REMEDIATOR_TOKEN", "a-token-that-is-long-enough")
    monkeypatch.setattr(remediator_service, "serve", lambda *arguments: served.append(arguments[-1]) or SimpleNamespace(shutdown=lambda: None))
    monkeypatch.setattr(remediator_service, "start_in_thread", lambda _: None)
    monkeypatch.setattr(
        remediator_service, "loop",
        lambda _, executors, stop: seen.extend(build().stopping is stop for build in (executors, served[0]["executors"])),
    )
    assert remediator_service.serve_remediator(library_executors) == 0 and seen == [True, True]


@pytest.mark.parametrize("mode", ["auto-remediate", "human-approval"])
def test_no_repair_starts_while_another_one_of_the_service_settles(store: Any, tmp_path: Path, mode: str) -> None:
    """The cooldown can end during the wait, so it does not cover this."""
    second = supported(store, key="F-2")
    runner = executor(store, tmp_path, mode, cooldown_seconds=0)
    waiting = runner.request(second, "add_copy", "catalog")["action"] if mode == "human-approval" else None
    interrupted(store, "other", 30)
    result = runner.approve(waiting["id"], "console") if waiting else runner.request(second, "add_copy", "catalog")
    assert (result["action"]["status"], result["action"]["reason"]) == ("blocked", "an earlier repair of catalog has not finished")


@pytest.mark.parametrize("seconds", [-1, float("nan"), float("inf")])
def test_a_limit_that_is_no_time_is_refused(seconds: float) -> None:
    with pytest.raises(ValueError, match="settle_seconds"):
        Action("Restart {service}.", settle_seconds=seconds)


class SlowSystem(RecordingSystem):
    def check(self) -> dict[str, Any]:
        time.sleep(0.6)
        return super().check()


def remediators(store: Any, tmp_path: Path, system: Any) -> list[RemediationExecutor]:
    """Two processes on one database: each has its own locks and its own owner."""
    path = policy(tmp_path, "auto-remediate")
    runners = [RemediationExecutor(store, system, system, policy_path=path) for _ in range(2)]
    for runner, owner in zip(runners, ("first", "second"), strict=True):
        runner.owner = owner
    return runners


def test_two_remediators_cannot_resume_one_action_together(store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The work takes longer than a claim, so the claim must be renewed.
    monkeypatch.setattr(remediation, "CLAIM_SECONDS", 0.3, raising=False)
    system = SlowSystem()
    action = interrupted(store, "stopped", 0)
    time.sleep(0.05)
    first, second = remediators(store, tmp_path, system)

    def resume(index: int) -> Any:
        time.sleep(0.45 * index)
        return (first, second)[index].resume(action)

    done, refused = run_together(2, resume)
    assert done["action"]["status"] == "rolled_back"
    assert isinstance(refused, ActionConflict)
    assert [name for name, *_ in system.calls] == ["restore"]
    assert len(events(store, "execution_resumed")) == len(events(store, "rollback")) == 1


def test_an_action_is_resumed_only_after_its_claim_ends(store: Any, tmp_path: Path) -> None:
    system = RecordingSystem()
    runner = remediators(store, tmp_path, system)[0]
    interrupted(store, "other", 0.5)
    remediator_service.resume_interrupted(store, lambda: runner)
    assert store.get_action("act-1")["status"] == "verifying_health" and system.calls == []
    time.sleep(0.6)
    remediator_service.resume_interrupted(store, lambda: runner)
    assert store.get_action("act-1")["status"] == "rolled_back"


def test_a_store_error_during_the_claim_does_not_block_a_later_resume(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = remediators(store, tmp_path, RecordingSystem())[0]
    interrupted(store, "stopped", 0)
    time.sleep(0.05)
    with monkeypatch.context() as patch:
        patch.setattr(runner, "can_resume", lambda _: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            remediator_service.resume_interrupted(store, lambda: runner)
    remediator_service.resume_interrupted(store, lambda: runner)
    assert store.get_action("act-1")["status"] == "rolled_back"


def test_a_remediator_that_lost_its_claim_restores_nothing(store: Any, tmp_path: Path) -> None:
    system = RecordingSystem()
    action = interrupted(store, "other", 30)
    with pytest.raises(ActionConflict):
        remediators(store, tmp_path, system)[0]._roll_back(action, "health did not recover", "remediator")
    assert system.calls == [] and store.get_action("act-1")["status"] == "verifying_health"


def quiet_loss(store: Any, investigation_id: str) -> bool:
    """No failure was counted, audited, or reported for the remediator that lost."""
    row = store.get_investigation(investigation_id)
    reported = [sent["body"]["status"] for sent in store.list_notifications(investigation_id)]
    return not row["remediation_attempts"] and not events(store, "remediator_poll_failed") and len(reported) == 1


def test_two_remediators_create_and_apply_one_action(store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    system = RecordingSystem()
    runners = remediators(store, tmp_path, system)
    row = supported(store)
    listed, both = store.list_actions, threading.Barrier(2)

    def list_together(*args: Any, **kwargs: Any) -> Any:
        """Neither remediator goes on before both have seen that there is no action."""
        found = listed(*args, **kwargs)
        both.wait(5)
        return found

    with monkeypatch.context() as patch:
        patch.setattr(store, "list_actions", list_together)
        assert run_together(2, lambda index: remediator_service.poll_pending(store, lambda: runners[index])) == [None, None]
    [action] = store.list_actions(row["id"])
    assert [name for name, *_ in system.calls] == ["apply", "restore"]
    assert len(events(store, "policy_evaluated")) == 1 and quiet_loss(store, row["id"])
    closed = store.get_investigation(row["id"])
    assert (closed["status"], closed["outcome_reason"]) == ("closed", f"remediation {action['status']}")


@pytest.mark.parametrize("changes", [{}, {"allowlist": []}, {"mode": "dry-run"}, {"mode": "human-approval"}])
def test_a_remediator_with_an_old_list_adds_nothing(
    changes: Any, store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system = RecordingSystem()
    first, second = remediators(store, tmp_path, system)
    policy(tmp_path, **{"mode": "auto-remediate", **changes})
    row = supported(store)
    first.request(row, "restore_version", "catalog")
    before, calls = store.get_investigation(row["id"]), list(system.calls)
    # A cooldown must not be what stops the second one.
    monkeypatch.setattr(store, "last_action_at", lambda *_, **__: None)
    with monkeypatch.context() as patch:
        patch.setattr(store, "list_actions", lambda *_, **__: [])
        remediator_service._remediate(store, lambda: second, row)
    assert len(store.list_actions(row["id"])) == 1 and system.calls == calls
    assert store.get_investigation(row["id"]) == before and quiet_loss(store, row["id"])


def requested(store: Any, owner: str, seconds: float) -> dict[str, Any]:
    """An investigation whose action `owner` created and did not decide."""
    row = supported(store)
    store.create_action(
        {"id": "act-1", "investigation_id": row["id"], "mode": "auto-remediate", "action": "restore_version", "service": "catalog"},
        [],
        claim=(owner, seconds),
    )
    return row


def test_an_undecided_action_is_retried_only_after_its_claim_ends(store: Any, tmp_path: Path) -> None:
    second = remediators(store, tmp_path, RecordingSystem())[1]
    row = requested(store, "first", 0.5)
    remediator_service.poll_pending(store, lambda: second)
    assert [item["status"] for item in store.list_actions(row["id"])] == ["requested"]
    assert store.get_investigation(row["id"])["status"] == "remediation_pending"
    time.sleep(0.6)
    remediator_service.poll_pending(store, lambda: second)
    assert store.get_action("act-1")["status"] == "blocked"
    assert [item["status"] for item in store.list_actions(row["id"])] == ["rolled_back", "blocked"]
    assert quiet_loss(store, row["id"])


def test_a_poll_leaves_an_action_that_another_remediator_is_deciding(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system = RecordingSystem()
    first, second = remediators(store, tmp_path, system)
    row = supported(store)
    create = store.create_action

    def poll_after(*args: Any, **kwargs: Any) -> Any:
        monkeypatch.setattr(store, "create_action", create)
        made = create(*args, **kwargs)
        remediator_service.poll_pending(store, lambda: second)
        return made

    monkeypatch.setattr(store, "create_action", poll_after)
    remediator_service.poll_pending(store, lambda: first)
    assert [item["status"] for item in store.list_actions(row["id"])] == ["rolled_back"]
    assert [name for name, *_ in system.calls] == ["apply", "restore"] and quiet_loss(store, row["id"])


def test_a_superseded_action_does_not_close_its_investigation(store: Any, tmp_path: Path) -> None:
    """A remediator can stop, or another can poll, between the superseded action and the next one."""
    first, second = remediators(store, tmp_path, RecordingSystem())
    row = requested(store, "first", 30)
    assert first.supersede(store.get_action("act-1"))
    remediator_service.poll_pending(store, lambda: second)
    assert [item["status"] for item in store.list_actions(row["id"])] == ["rolled_back", "blocked"]


def test_a_remediator_whose_request_was_superseded_backs_off(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system = RecordingSystem()
    first, second = remediators(store, tmp_path, system)
    row = supported(store)
    create = store.create_action

    def stall(*args: Any, **kwargs: Any) -> Any:
        """The first remediator stops for longer than its claim, right after it created the action."""
        monkeypatch.setattr(store, "create_action", create)
        made = create(*args, claim=("first", 0))
        time.sleep(0.05)
        remediator_service.poll_pending(store, lambda: second)
        return made

    monkeypatch.setattr(store, "create_action", stall)
    remediator_service.poll_pending(store, lambda: first)
    assert [item["status"] for item in store.list_actions(row["id"])] == ["rolled_back", "blocked"]
    assert [name for name, *_ in system.calls] == ["apply", "restore"] and quiet_loss(store, row["id"])


def test_another_remediator_can_take_the_approval(store: Any, tmp_path: Path) -> None:
    first, second = remediators(store, tmp_path, RecordingSystem())
    policy(tmp_path, "human-approval")
    action = first.request(supported(store), "restore_version", "catalog")["action"]
    assert second.approve(action["id"], actor="console")["action"]["status"] == "executing"


def test_one_execution_uses_one_policy(store: Any, tmp_path: Path) -> None:
    class Reloading(RecordingSystem):
        def check(self) -> dict[str, Any]:
            # Another decision reads an edited policy file while this action waits for health.
            runner.policy = remediation.load_policy(policy(tmp_path, "auto-remediate", allowlist=["restore_version"], blast_radius=0))
            return {"catalog": {"healthy": False, "index_fresh": False}}

    system = Reloading()
    runner = RemediationExecutor(store, system, system, policy_path=policy(tmp_path, "auto-remediate"))
    runner.request(supported(store), "restore_version", "catalog")
    assert [call[1] for call in system.calls if call[0] == "apply"] == ["restore_version", "rebuild_index"]


def test_every_remediation_notification_names_its_investigation_and_service(store: Any, tmp_path: Path) -> None:
    system = RecordingSystem()
    done = supported(store, key="F-1")
    RemediationExecutor(store, system, system, policy_path=policy(tmp_path, "auto-remediate")).request(done, "restore_version", "catalog")
    unknown = supported(store, key="F-2", diagnosis_detail={"service": "loans", "cause_category": "unknown"})
    remediator_service.poll_pending(store, library_executors(store))
    statuses = set()
    for row in (done, unknown):
        for sent in store.list_notifications(row["id"]):
            assert (sent["body"]["investigation_id"], sent["body"]["service"]) == (row["id"], row["service"])
            statuses.add(sent["body"]["status"])
    assert statuses == {"rolled_back", "no_action"}


def test_only_executors_of_one_service_share_locks(store: Any) -> None:
    executors, others = library_executors(store), library_executors(store)
    first, second, other = executors(), executors(), others()
    assert first is not second and first.locks is second.locks
    assert other.locks.decision is not first.locks.decision and other.locks.execution is not first.locks.execution
    assert first.locks.decision is not first.locks.execution


# Remediator service ---------------------------------------------------------------------------------


def test_no_playbook_closes_once(store: Any) -> None:
    row = supported(store, diagnosis_detail={"service": "loans", "cause_category": "unknown"})
    for _ in range(5):
        remediator_service.poll_pending(store, library_executors(store))
    assert store.get_investigation(row["id"])["status"] == "closed"
    assert len(events(store, "no_playbook")) == 1
    assert store.list_actions() == []


def test_poll_failures_are_bounded(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    row = supported(store)

    def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("store refused the action")

    monkeypatch.setattr(RemediationExecutor, "request", broken)
    remediator_service.poll_pending(store, library_executors(store), now=0)
    remediator_service.poll_pending(store, library_executors(store), now=0.1)
    assert store.get_investigation(row["id"])["status"] == "remediation_pending"
    assert len(events(store, "remediator_poll_failed")) == 1
    for step in range(1, 10):
        remediator_service.poll_pending(store, library_executors(store), now=step * 1000)
    assert len(events(store, "remediator_poll_failed")) == remediation.START_ATTEMPTS
    assert store.get_investigation(row["id"])["status"] == "closed"
    body = store.list_notifications(row["id"])[0]["body"]
    assert (body["status"], body["investigation_id"], body["service"]) == ("failed", row["id"], "catalog")


def test_remediator_refuses_to_start_without_a_token(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    for token in ("", "short"):
        monkeypatch.setenv("REMEDIATOR_TOKEN", token)
        assert remediator_service.serve_remediator(library_executors) == 2
    assert "REMEDIATOR_TOKEN" in caplog.text


def test_remediator_stops_when_the_stored_graph_lacks_a_dependency(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Blast radius counts stored dependents, so a missing row would let an action pass that must not."""
    lacking = MemoryStore(system=replace(LIBRARY, dependencies=LIBRARY.dependencies[:-1]))
    monkeypatch.setattr(remediator_service, "build_store", lambda **_: lacking)
    monkeypatch.setattr(remediator_service, "serve", lambda *_: pytest.fail("the remediator served requests"))
    monkeypatch.setenv("REMEDIATOR_TOKEN", "a-token-that-is-long-enough")
    assert remediator_service.serve_remediator(library_executors) == 2
    assert "catalog -> records" in caplog.text


def test_remediator_stops_on_a_system_that_cannot_be_loaded(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("REMEDIATOR_TOKEN", "a-token-that-is-long-enough")
    monkeypatch.setenv("INCIDENT_SYSTEM", "no_such_module:LIBRARY")
    assert remediator_service.serve_remediator(library_executors) == 2
    assert "INCIDENT_SYSTEM" in caplog.text


def test_remediator_stops_on_an_invalid_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The file is the one that the executors use, also when their start module chose another path."""
    monkeypatch.setattr(remediator_service, "serve", lambda *_: pytest.fail("the remediator served requests"))
    monkeypatch.setenv("REMEDIATOR_TOKEN", "a-token-that-is-long-enough")
    path = tmp_path / "chosen.yaml"
    path.write_text(WRONG_POLICY, encoding="utf-8")
    system = RecordingSystem()
    assert remediator_service.serve_remediator(
        lambda store: lambda: RemediationExecutor(store, system, system, policy_path=path)
    ) == 2
    assert "chosen.yaml: unknown key 'allow_list'" in caplog.text and system.calls == []


def test_remediator_starts_without_a_policy_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def served(*_: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(remediator_service, "serve", served)
    monkeypatch.setattr(remediation, "policy_path", lambda: tmp_path / "none.yaml")
    monkeypatch.setenv("REMEDIATOR_TOKEN", "a-token-that-is-long-enough")
    with pytest.raises(KeyboardInterrupt):
        remediator_service.serve_remediator(library_executors)
    assert "no repair can run yet" in caplog.text


def test_remediator_reads_its_token_when_it_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[Any] = []

    def capture(*arguments: Any) -> None:
        started.append(arguments[-1])
        raise KeyboardInterrupt

    monkeypatch.setattr(remediator_service, "serve", capture)
    monkeypatch.setenv("REMEDIATOR_TOKEN", "set-after-the-import")
    with pytest.raises(KeyboardInterrupt):
        remediator_service.serve_remediator(library_executors)
    assert started[0]["token"] == "set-after-the-import" and started[0]["store"] is not None


def test_remediator_requires_its_token_and_names_the_caller(store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stack = start_stack(store)
    try:
        monkeypatch.setattr(remediation, "policy_path", lambda: policy(tmp_path, "human-approval"))
        _, action = awaiting(store, tmp_path)
        url = stack["urls"]["remediation-executor"]
        body = {"action_id": action["id"], "actor": "somebody-else"}
        for headers in ({}, {"Authorization": "Bearer "}, {"Authorization": "Bearer wrong"}):
            for path in ("/approve", "/deny"):
                assert http("POST", url + path, body, headers)[0] == 403
        assert store.get_action(action["id"])["status"] == "awaiting_approval"
        headers = {"Authorization": f"Bearer {stack['token']}"}
        assert http("POST", url + "/approve", {"action_id": "act-none"}, headers)[0] == 404
        assert http("POST", url + "/approve", {"action_id": 7}, headers)[0] == 400
        assert http("POST", url + "/deny", body, headers)[0] == 200
        assert store.get_approval(action["id"])["actor"] == "console"
        assert http("POST", url + "/approve", body, headers)[0] == 409
    finally:
        stop_stack(stack)


def test_slow_health_check_is_accepted_at_once(store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner, action = awaiting(store, tmp_path)
    original = runner.health.check

    def slow() -> dict[str, Any]:
        time.sleep(0.5)
        return original()

    monkeypatch.setattr(runner.health, "check", slow)
    started = time.monotonic()
    result = remediator_service.start_approval(runner, action["id"], "console")
    assert result["action"]["status"] == "executing"
    assert time.monotonic() - started < 0.4

    def notified() -> str:
        return store.list_notifications(action["investigation_id"])[0]["body"]["status"]

    # The notification is written last, so wait for it and not for the action's status.
    deadline = time.monotonic() + 10
    while notified() != "succeeded" and time.monotonic() < deadline:
        time.sleep(0.02)
    assert store.get_action(action["id"])["status"] == "succeeded"
    assert notified() == "succeeded"
