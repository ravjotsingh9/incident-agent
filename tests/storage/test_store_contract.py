"""One contract, checked against the memory store and the Postgres store."""

from __future__ import annotations

import inspect
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from incident_agent.shared.system import System
from incident_agent.storage.model import LeaseLost
from incident_agent.storage.store import LeasedStore, MemoryStore, Store, build_store, contract_operations
from tests.helpers import alert, run_together, supported
from tests.sample_system import LIBRARY

ARCHIVE = System(
    name="archive",
    services=("search", "vault"),
    dependencies=(("search", "vault", "http"),),
    notes=({"id": "note-vault", "service": "vault", "cause": "full disk", "notes": "The vault refused new files."},),
)


def action(investigation_id: str, action_id: str = "act-1", service: str = "catalog") -> dict[str, Any]:
    return {"id": action_id, "investigation_id": investigation_id, "mode": "human-approval", "action": "restore_version", "service": service}


CHECKS = [{"check_name": "mode", "passed": True, "reason": "ok"}, {"check_name": "cooldown", "passed": None, "reason": "skipped"}]


def test_both_stores_have_the_contract_operations_and_parameters() -> None:
    pytest.importorskip("psycopg")
    from incident_agent.storage.postgres_store import PostgresStore

    assert not issubclass(PostgresStore, MemoryStore)
    for name in contract_operations():
        wanted = [(item.name, item.default, item.kind) for item in inspect.signature(getattr(Store, name)).parameters.values()]
        for implementation in (MemoryStore, PostgresStore):
            found = [(item.name, item.default, item.kind) for item in inspect.signature(getattr(implementation, name)).parameters.values()]
            assert found == wanted, f"{implementation.__name__}.{name}"


def test_rows_have_the_same_fields_in_both_stores(postgres_store: Any) -> None:
    shapes = []
    for store in (MemoryStore(), postgres_store):
        row = supported(store)
        store.create_action(action(row["id"]), CHECKS)
        store.enqueue_notification(row["id"], "progress", {})
        store.audit("test", "event", {}, row["id"])
        store.add_evidence(row["id"], "search_logs", {}, {}, "summary")
        store.add_llm_turn(row["id"], "lead", "p", "m", 1, 1, 0.0)
        store.save_feedback(row["id"], "helpful", "console")
        store.claim_deliveries(["stream"])
        groups = {
            "investigation": store.get_investigation(row["id"]),
            "alert": store.alerts_for(row["id"])[0],
            "action": store.get_action("act-1"),
            "check": store.list_policy_checks(["act-1"])[0],
            "notification": store.list_notifications()[0],
            "delivery": store.list_deliveries(store.list_notifications()[0]["id"])[0],
            "audit": store.list_audit()[0],
            "turn": store.list_llm_turns(row["id"])[0],
            "feedback": store.list_feedback(row["id"])[0],
        }
        shapes.append({name: set(value) for name, value in groups.items()})
    assert shapes[0] == shapes[1]


# Text that Postgres refuses ------------------------------------------------------------------

# A NUL and both kinds of lone surrogate, next to text that must not change.
BAD = "a\x00b\ud800c\udfff \U0001f600 \\u0000 \\ud800"
CLEAN = "a\ufffdb\ufffdc\ufffd \U0001f600 \\u0000 \\ud800"


def test_text_that_cannot_be_stored_is_replaced(store: Any) -> None:
    nested, wanted = {BAD: [BAD, {"deep": BAD}], "n": 1}, {CLEAN: [CLEAN, {"deep": CLEAN}], "n": 1}
    opened = store.accept_alerts([alert(payload=nested)])[0]["investigation"]["id"]
    assert store.alerts_for(opened)[0]["payload"] == wanted

    row = store.add_evidence(opened, "search_logs", nested, nested, BAD)
    for found in (row, store.get_evidence(opened, "ev-1")):
        assert [found[name] for name in ("args", "payload", "summary")] == [wanted, wanted, CLEAN]
    for found in (store.add_hypothesis(opened, BAD, "tested", ["ev-1"]), store.list_hypotheses(opened)[0]):
        assert found["statement"] == CLEAN

    texts, objects = ("diagnosis", "provider_error", "outcome_reason"), ("diagnosis_detail", "confidence_facts")
    found = store.update_investigation(opened, **dict.fromkeys(texts, BAD), **dict.fromkeys(objects, nested))
    assert [found[name] for name in (*texts, *objects)] == [CLEAN] * 3 + [wanted] * 2

    store.enqueue_notification(opened, "progress", nested)
    assert store.list_notifications(opened)[0]["body"] == wanted
    store.audit("test", "event", nested, opened)
    assert store.list_audit(opened)[0]["detail"] == wanted
    store.create_action(action(opened), CHECKS)
    assert store.transition_action("act-1", "requested", "blocked", reason=BAD)["reason"] == CLEAN


def test_keys_that_become_equal_keep_their_values(store: Any) -> None:
    row = supported(store)
    payload = dict([("k\x00", 1), ("k\ud800", 2), ("k\ufffd", 3)])
    stored = store.add_evidence(row["id"], "search_logs", {}, payload, "summary")["payload"]
    assert stored["k\ufffd"] == 3
    assert sorted(stored.values()) == [1, 2, 3]


def test_many_keys_that_become_equal_stay_small(store: Any) -> None:
    # Every pair of lone surrogates is cleaned to the same two characters.
    keys = [chr(0xDC00 + n // 64) + chr(0xDC00 + n % 64) for n in range(4000)]
    # A sender can also use the generated names, before and after the keys that need them.
    guesses = [f"\ufffd\ufffd\ufffd{n}" for n in range(1, 4001)]
    names = [*guesses[:2000], *keys, *guesses[2000:]]
    payload = {name: number for number, name in enumerate(names)}
    row = supported(store)
    stored = store.add_evidence(row["id"], "search_logs", {}, payload, "summary")["payload"]
    assert sorted(stored.values()) == list(range(8000))
    assert all(stored[name] == payload[name] for name in guesses)
    assert len(json.dumps(stored)) < 3 * len(json.dumps(payload))


def test_a_surrogate_pair_is_one_character(store: Any) -> None:
    row = supported(store)
    stored = store.add_evidence(row["id"], "search_logs", {}, {"text": "\ud83d\ude00"}, "\ud83d\ude00")
    assert (stored["payload"]["text"], stored["summary"]) == ("\U0001f600", "\U0001f600")


@pytest.mark.parametrize("bad", ("v\x00", "v\ud800"))
def test_a_prior_value_that_cannot_be_stored_is_refused(store: Any, bad: str) -> None:
    row = supported(store)
    store.create_action(action(row["id"]), CHECKS)
    store.transition_action("act-1", "requested", "executing")
    with pytest.raises(ValueError, match="prior_values"):
        store.transition_action("act-1", "executing", "verifying_health", prior_values=[["catalog", "version", bad]])
    assert store.get_action("act-1")["status"] == "executing"


@pytest.mark.parametrize("bad", ("F\x00", "F\ud800"))
def test_a_lookup_by_an_id_that_cannot_be_stored_finds_nothing(store: Any, bad: str) -> None:
    # A cleaned id would be this one. It must not be found instead.
    row = store.ensure_investigation("F\ufffd")
    store.add_evidence(row["id"], "search_logs", {}, {}, "summary", handle="F\ufffd")
    store.create_action(action(row["id"], "F\ufffd"), CHECKS)
    assert (store.get_investigation(bad), store.get_evidence(row["id"], bad), store.get_action(bad)) == (None, None, None)
    assert (store.get_dependencies(bad), store.get_dependents(bad), store.get_notes(bad)) == ([], [], [])


# Alerts ---------------------------------------------------------------------------------


def test_duplicate_alert_and_open_fingerprint_share_one_investigation(store: Any) -> None:
    first = store.accept_alerts([alert("A-1")])[0]
    assert store.accept_alerts([alert("A-1")])[0]["duplicate"] is True
    second = store.accept_alerts([alert("A-2")])[0]
    assert second["investigation"]["id"] == first["investigation"]["id"]
    other = store.accept_alerts([alert("A-3", "F-2")])[0]
    assert other["investigation"]["id"] != first["investigation"]["id"]
    assert len(store.alerts_for(first["investigation"]["id"])) == 2


def test_closed_investigation_releases_its_fingerprint(store: Any) -> None:
    first = store.accept_alerts([alert("A-1")])[0]["investigation"]
    store.update_investigation(first["id"], status="unresolved")
    assert store.accept_alerts([alert("A-2")])[0]["investigation"]["id"] != first["id"]


def test_concurrent_alerts_open_one_investigation(store: Any) -> None:
    results = run_together(4, lambda index: store.accept_alerts([alert(f"A-{index}", "F-200")])[0])
    assert len({row["investigation"]["id"] for row in results}) == 1
    open_rows = store.list_investigations(open_only=True)
    assert len(open_rows) == 1
    assert len(store.alerts_for(open_rows[0]["id"])) == 4


def test_overlapping_payloads_do_not_deadlock(store: Any) -> None:
    def post(index: int) -> Any:
        rows = [alert(f"A-{index}-{key}", key) for key in ("F-1", "F-2", "F-3")]
        return store.accept_alerts(rows if index % 2 else rows[::-1])

    assert not [row for row in run_together(6, post) if isinstance(row, Exception)]
    assert len(store.list_investigations(open_only=True)) == 3


def test_failed_payload_stores_nothing_and_can_be_sent_again(store: Any) -> None:
    broken = {**alert("A-3", "F-3"), "payload": {"bad": object()}}
    payload = [alert("A-1", "F-1"), alert("A-2", "F-2"), broken]
    with pytest.raises(TypeError):
        store.accept_alerts(payload)
    assert store.list_investigations() == []
    payload[2] = alert("A-3", "F-3")
    assert [row["duplicate"] for row in store.accept_alerts(payload)] == [False, False, False]
    assert [row["duplicate"] for row in store.accept_alerts(payload)] == [True, True, True]


def test_resolved_alert_marks_only_an_open_investigation(store: Any) -> None:
    assert store.accept_alerts([alert("A-1", resolved=True)])[0]["investigation"] is None
    assert store.list_investigations() == []
    opened = store.accept_alerts([alert("A-1")])[0]["investigation"]
    resolved = store.accept_alerts([alert("A-1", resolved=True)])[0]["investigation"]
    assert (resolved["id"], resolved["alert_state"]) == (opened["id"], "resolved")
    assert [row["event"] for row in store.list_audit(opened["id"])] == ["alert_resolved"]


def test_a_stopped_investigation_takes_later_alerts_until_the_fault_clears(store: Any) -> None:
    def send(alert_id: str, fingerprint: str, **extra: Any) -> Any:
        row = {**alert(alert_id, "service:catalog", **extra), "fingerprint": fingerprint}
        return store.accept_alerts([row])[0]["investigation"]

    first = send("A-1", "F-1")["id"]
    assert store.stop_investigation(first, "console")["closed_at"]
    late = send("B-1", "F-2")
    assert (late["id"], late["status"]) == (first, "unresolved")
    assert store.claim("worker") is None and store.list_investigations(open_only=True) == []
    send("A-1", "F-1", resolved=True)
    assert send("C-1", "F-3")["id"] == first
    for alert_id, fingerprint in (("B-1", "F-2"), ("C-1", "F-3")):
        send(alert_id, fingerprint, resolved=True)
    # Every alert resolved, so the next one is a new fault.
    assert send("A-2", "F-1")["id"] != first


def test_a_stopped_investigation_does_not_take_alerts_forever(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from incident_agent.storage import postgres_store
    from incident_agent.storage import store as memory

    for module in (memory, postgres_store):
        monkeypatch.setattr(module, "STOPPED_JOIN_SECONDS", 0.0)
    first = store.accept_alerts([alert("A-1")])[0]["investigation"]["id"]
    store.stop_investigation(first, "console")
    assert store.accept_alerts([alert("A-2")])[0]["investigation"]["id"] != first


# Queue ----------------------------------------------------------------------------------


def test_concurrent_claims_have_one_winner(store: Any) -> None:
    store.accept_alerts([alert()])
    claims = run_together(6, lambda index: store.claim(f"worker-{index}"))
    assert len([row for row in claims if row]) == 1


def test_stale_worker_cannot_write_and_the_new_owner_can(store: Any) -> None:
    store.accept_alerts([alert()])
    first = store.claim("one", lease_seconds=0.01)
    time.sleep(0.05)
    second = store.claim("two")
    assert (second["id"], second["attempts"]) == (first["id"], 2)
    stale = LeasedStore(store, first["lease_token"])
    writes = (
        lambda: stale.update_investigation(first["id"], diagnosis="late"),
        lambda: stale.add_evidence(first["id"], "search_logs", {}, {}, "late"),
        lambda: stale.add_llm_turn(first["id"], "lead", "p", "m", 1, 1, 0.0),
        lambda: stale.enqueue_notification(first["id"], "diagnosis", {}),
        lambda: stale.complete_job(first["id"], status="closed"),
        lambda: stale.requeue_job(first["id"]),
        lambda: store.heartbeat(first["id"], first["lease_token"]),
    )
    for write in writes:
        with pytest.raises(LeaseLost):
            write()
    LeasedStore(store, second["lease_token"]).update_investigation(first["id"], diagnosis="current")
    assert store.get_investigation(first["id"])["diagnosis"] == "current"


def test_diagnosed_work_resumes_without_another_attempt(store: Any) -> None:
    store.accept_alerts([alert()])
    row = store.claim("one", lease_seconds=0.01)
    store.update_investigation(row["id"], status="diagnosed")
    time.sleep(0.05)
    again = store.claim("two")
    assert (again["status"], again["attempts"]) == ("diagnosed", 1)


def test_requeue_waits_and_complete_ends_the_claim(store: Any) -> None:
    store.accept_alerts([alert()])
    row = store.claim("one")
    store.requeue_job(row["id"], row["lease_token"], delay_seconds=60)
    assert store.claim("two") is None
    store.requeue_job(row["id"])
    row = store.claim("two")
    done = store.complete_job(row["id"], row["lease_token"], status="remediation_pending")
    assert (done["status"], done["lease_token"], done["closed_at"]) == ("remediation_pending", None, None)
    assert store.claim("three") is None


def test_memory_queue_survives_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "store.json"
    MemoryStore(persist_path=path).accept_alerts([alert()])
    assert build_store(persist_path=str(path)).claim("after-restart")
    assert build_store(persist_path=str(path)).persist_path == path and build_store(persist_path="").persist_path is None


# Evidence and lists -----------------------------------------------------------------------


def test_evidence_handles_are_ordered_and_can_be_named(store: Any) -> None:
    row = store.accept_alerts([alert()])[0]["investigation"]
    run_together(8, lambda index: store.add_evidence(row["id"], "search_logs", {}, {"n": index}, str(index)))
    assert [item["id"] for item in store.list_evidence(row["id"])] == [f"ev-{number}" for number in range(1, 9)]
    named = store.add_evidence(row["id"], "search_logs", {"service": "records"}, {"n": 1}, "named", handle="ev-20")
    assert (named["id"], store.get_evidence(row["id"], "ev-20")["args"]) == ("ev-20", {"service": "records"})
    assert store.get_evidence(row["id"], "ev-99") is None


def test_token_use_is_added_to_the_investigation(store: Any) -> None:
    row = store.accept_alerts([alert()])[0]["investigation"]
    run_together(5, lambda _: store.add_llm_turn(row["id"], "subagent", "p", "m", 10, 2, 0.5))
    stored = store.get_investigation(row["id"])
    assert (stored["token_used"], stored["cost_used"]) == (60, 2.5)


def test_lists_are_filtered_limited_and_newest_first(store: Any) -> None:
    ids = [store.accept_alerts([alert(f"A-{n}", f"F-{n}")])[0]["investigation"]["id"] for n in range(4)]
    store.update_investigation(ids[0], status="remediation_pending")
    store.update_investigation(ids[1], status="closed")
    assert [row["id"] for row in store.list_investigations(limit=2)] == ids[:1:-1]
    assert [row["id"] for row in store.list_investigations(limit=2, offset=2)] == ids[1::-1]
    assert [row["id"] for row in store.list_investigations(status="remediation_pending")] == ids[:1]
    assert ids[1] not in {row["id"] for row in store.list_investigations(open_only=True)}


def test_a_notification_is_pending_until_every_channel_finished(store: Any) -> None:
    row = store.accept_alerts([alert()])[0]["investigation"]
    first, second = (store.enqueue_notification(row["id"], "progress", {"n": n}) for n in range(2))
    assert [note["id"] for note in store.pending_notifications()] == [first["id"], second["id"]]
    store.claim_deliveries(["stream", "slack"])
    store.finish_delivery(first["id"], "stream")
    assert [note["id"] for note in store.pending_notifications()] == [first["id"], second["id"]]
    store.finish_delivery(first["id"], "slack")
    assert [note["id"] for note in store.pending_notifications()] == [second["id"]]


def test_unknown_field_is_refused(store: Any) -> None:
    row = store.accept_alerts([alert()])[0]["investigation"]
    with pytest.raises(ValueError):
        store.update_investigation(row["id"], id="other")


# Actions ----------------------------------------------------------------------------------


def test_concurrent_decisions_have_one_winner(store: Any) -> None:
    row = supported(store)
    store.create_action(action(row["id"]), CHECKS)
    store.transition_action("act-1", "requested", "awaiting_approval")
    results = run_together(
        6,
        lambda index: store.transition_action(
            "act-1", "awaiting_approval", "executing", approval={"actor": f"a{index}", "decision": "approve"}, executed_at=time.time()
        ),
    )
    winners = [index for index, result in enumerate(results) if result]
    assert len(winners) == 1
    assert store.get_approval("act-1")["actor"] == f"a{winners[0]}"


def test_approvals_are_listed_for_the_named_actions_only(store: Any) -> None:
    for number in range(4):
        name = f"act-{number}"
        store.create_action(action(supported(store, key=f"F-{number}")["id"], name), CHECKS)
        store.transition_action(name, "requested", "awaiting_approval")
        if number != 1:
            store.transition_action(name, "awaiting_approval", "denied", approval={"actor": f"a{number}", "decision": "deny"})
    found = store.list_approvals(["act-2", "act-0", "act-1", "act-none"])
    assert [(item["action_id"], item["actor"]) for item in found] == [("act-0", "a0"), ("act-2", "a2")]
    assert found[0] == store.get_approval("act-0") and store.get_approval("act-1") is None
    assert store.list_approvals([]) == []


def test_transition_outside_the_state_machine_is_refused(store: Any) -> None:
    row = supported(store)
    store.create_action(action(row["id"]), CHECKS)
    with pytest.raises(ValueError):
        store.transition_action("act-1", "denied", "executing")


def test_an_action_and_its_investigation_end_in_one_write(store: Any) -> None:
    row = supported(store)
    store.create_action(action(row["id"]), CHECKS)
    closing = ("remediation planned", {"status": "planned"})
    with pytest.raises(TypeError):
        # The body is written last and cannot be stored, so the two writes before it must not stay.
        store.transition_action("act-1", "requested", "planned", close=("remediation planned", {"status": object()}))
    assert store.transition_action("act-1", "awaiting_approval", "denied", close=closing) is None, "not in this state"
    assert store.get_action("act-1")["status"] == "requested"
    assert store.get_investigation(row["id"])["closed_at"] is None and store.list_notifications(row["id"]) == []

    assert store.transition_action("act-1", "requested", "planned", close=closing)["status"] == "planned"
    closed = store.get_investigation(row["id"])
    assert (closed["status"], closed["outcome_reason"]) == ("closed", "remediation planned") and closed["closed_at"]
    assert [(note["kind"], note["body"]) for note in store.list_notifications(row["id"])] == [("remediation_status", {"status": "planned"})]


def test_last_action_ignores_the_named_parent(store: Any) -> None:
    row = supported(store)
    store.create_action(action(row["id"]), CHECKS)
    at = time.time()
    store.transition_action("act-1", "requested", "executing", executed_at=at, prior_values=[["records", "x", 1]])
    assert store.last_action_at("catalog") == pytest.approx(at, abs=0.01)
    assert store.last_action_at("catalog", exclude_action_id="act-1") is None
    assert store.last_action_at("loans") is None
    assert store.get_action("act-1")["prior_values"] == [["records", "x", 1]]
    assert [row["check_name"] for row in store.list_policy_checks(["act-1"])] == ["mode", "cooldown"]


def test_one_owner_at_a_time_claims_an_action(store: Any) -> None:
    row = supported(store)
    store.create_action(action(row["id"]), CHECKS)
    assert store.claim_action("act-1", "a", 30) is None, "an action that has not started needs no claim"
    assert store.transition_action("act-1", "requested", "executing", claim=("a", 30))
    assert store.claim_action("act-1", "a", 30)["id"] == "act-1"
    assert store.claim_action("act-1", "b", 30) is None
    assert store.transition_action("act-1", "executing", "verifying_health", claim=("b", 30)) is None
    store.release_action("act-1", "b")
    assert store.claim_action("act-1", "b", 30) is None, "only the owner releases a claim"
    store.release_action("act-1", "a")
    winners = [won for won in run_together(8, lambda index: store.claim_action("act-1", f"w{index}", 0.2)) if won]
    assert len(winners) == 1
    time.sleep(0.3)
    assert store.claim_action("act-1", "b", 30), "an expired claim is free"
    assert store.transition_action("act-1", "executing", "verifying_health", claim=("b", 30))
    assert store.transition_action("act-1", "verifying_health", "succeeded", claim=("b", 30))
    assert store.claim_action("act-1", "b", 30) is None, "a finished action cannot be claimed"
    assert store.claim_action("missing", "b", 30) is None


def test_an_investigation_has_one_action_until_it_is_superseded(store: Any) -> None:
    row, other = supported(store), supported(store, key="F-2")
    made = [item for item in run_together(8, lambda index: store.create_action(action(row["id"], f"act-{index}"), CHECKS, ("a", 30))) if item]
    assert len(made) == 1 and store.list_actions() == made
    name = made[0]["id"]
    assert {check["action_id"] for check in store.list_policy_checks([f"act-{index}" for index in range(8)])} == {name}
    assert store.create_action(action(other["id"], "act-other"), CHECKS), "another investigation is not affected"
    retry = {"reason": "superseded by a retry", "superseded": True}
    assert store.transition_action(name, "requested", "blocked", claim=("b", 30), **retry) is None, "its creator may still decide"
    assert store.create_action(action(row["id"], "act-retry"), CHECKS) is None
    assert store.transition_action(name, "requested", "blocked", claim=("a", 30), **retry)["superseded"] is True
    assert store.create_action(action(row["id"], "act-retry"), CHECKS)["superseded"] is False
    assert store.transition_action("act-retry", "requested", "blocked", reason="cooldown")
    assert store.create_action(action(row["id"], "act-late"), CHECKS) is None, "a finished action still counts"


def test_a_decision_without_a_claim_ends_the_claim(store: Any) -> None:
    store.create_action(action(supported(store)["id"]), CHECKS, claim=("a", 30))
    store.transition_action("act-1", "requested", "awaiting_approval")
    assert store.transition_action("act-1", "awaiting_approval", "executing", claim=("b", 30))


def test_dependents(store: Any) -> None:
    assert store.get_dependents("records") == ["catalog"]
    assert store.get_dependents("catalog") == []


# Postgres only ----------------------------------------------------------------------------


def test_eight_clients_list_actions_without_a_pool_timeout(postgres_store: Any) -> None:
    row = supported(postgres_store)
    postgres_store.create_action(action(row["id"]), CHECKS)
    results = run_together(24, lambda _: len(postgres_store.list_actions()))
    assert results == [1] * 24


def test_an_application_error_keeps_the_connection_and_leaves_no_work_behind(postgres_store: Any) -> None:
    row = postgres_store.ensure_investigation("inv-1", "catalog")
    with postgres_store._connect() as conn:
        pid = conn.info.backend_pid
    for error in (LeaseLost("lease lost"), ValueError("bad value")):
        with pytest.raises(type(error)):
            with postgres_store._connect() as conn:
                conn.execute("UPDATE investigations SET service = 'other' WHERE id = %s", (row["id"],))
                raise error
        with postgres_store._connect() as conn:
            assert conn.info.backend_pid == pid
    assert postgres_store.get_investigation(row["id"])["service"] == "catalog"


def test_only_unfinished_work_needs_a_rollback(postgres_store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import psycopg

    rollbacks, original = [], psycopg.Connection.rollback
    monkeypatch.setattr(psycopg.Connection, "rollback", lambda conn: (rollbacks.append(1), original(conn))[1])
    postgres_store.ensure_investigation("inv-1", "catalog")
    postgres_store.list_actions()
    assert rollbacks == []
    with pytest.raises(ValueError):
        with postgres_store._connect() as conn:
            conn.execute("UPDATE investigations SET service = 'other'")
            raise ValueError("bad value")
    assert rollbacks == [1]
    assert postgres_store.get_investigation("inv-1")["service"] == "catalog"


def test_a_connection_error_discards_the_connection(postgres_store: Any) -> None:
    import psycopg

    for error in (psycopg.OperationalError("lost"), psycopg.InterfaceError("closed")):
        with pytest.raises(type(error)):
            with postgres_store._connect() as conn:
                pid = conn.info.backend_pid
                raise error
        assert conn.closed
        with postgres_store._connect() as conn:
            assert conn.info.backend_pid != pid


def test_a_dead_connection_is_not_reused_after_an_application_error(postgres_store: Any) -> None:
    with pytest.raises(ValueError):
        with postgres_store._connect() as conn:
            conn.close()
            raise ValueError("bad value")
    assert postgres_store.list_actions() == []


def test_migrations_run_once_and_a_store_refuses_another_version(postgres_dsn: str) -> None:
    import psycopg

    from incident_agent.storage.migrate import migrate
    from incident_agent.storage.model import expected_version
    from incident_agent.storage.postgres_store import PostgresStore
    from incident_agent.storage.model import StoreUnavailable

    with psycopg.connect(postgres_dsn, autocommit=True) as conn:
        assert migrate(conn) == []
        conn.execute("INSERT INTO schema_migrations (version, name) VALUES (9999, 'future')")
        try:
            with pytest.raises(StoreUnavailable, match=f"needs {expected_version()}"):
                PostgresStore(postgres_dsn, schema_wait_seconds=0)
        finally:
            conn.execute("DELETE FROM schema_migrations WHERE version = 9999")


@pytest.mark.parametrize("system", [LIBRARY, ARCHIVE, System()], ids=lambda system: system.name)
def test_both_stores_hold_the_service_graph_and_notes_of_the_system(postgres_dsn: str, system: System) -> None:
    import psycopg

    from incident_agent.storage.migrate import migrate
    from incident_agent.storage.postgres_store import PostgresStore

    dsn = psycopg.conninfo.make_conninfo(postgres_dsn, dbname="system_check")
    with psycopg.connect(postgres_dsn, autocommit=True) as conn:
        conn.execute("CREATE DATABASE system_check")
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            migrate(conn, system)
        seeded = PostgresStore(dsn, schema_wait_seconds=5)
        names = {*LIBRARY.services, *ARCHIVE.services}
        for store in (MemoryStore(system=system), seeded):
            edges = {(row["service"], row["depends_on"], row["kind"]) for name in names for row in store.get_dependencies(name)}
            assert edges == set(system.dependencies)
            assert {row["id"] for name in names for row in store.get_notes(name)} == {note["id"] for note in system.notes}
        seeded.close()
    finally:
        with psycopg.connect(postgres_dsn, autocommit=True) as conn:
            conn.execute("DROP DATABASE system_check WITH (FORCE)")


def test_upgrade_closes_duplicate_open_investigations(postgres_dsn: str) -> None:
    import psycopg

    from incident_agent.storage.migrate import migrate, migration_files

    with psycopg.connect(postgres_dsn, autocommit=True) as conn:
        conn.execute("CREATE DATABASE upgrade_check")
    try:
        with psycopg.connect(psycopg.conninfo.make_conninfo(postgres_dsn, dbname="upgrade_check"), autocommit=True) as conn:
            conn.execute(migration_files()[0][1].read_text(encoding="utf-8"))
            for name, status, minutes in (("old", "investigating", 3), ("new", "queued", 1), ("done", "unresolved", 9)):
                conn.execute(
                    "INSERT INTO investigations (id, status, correlation_key, service, opened_at) VALUES (%s, %s, 'F', 'catalog', NOW() - make_interval(mins => %s))",
                    (name, status, minutes),
                )
            assert migrate(conn) == [version for version, _ in migration_files()]
            rows = dict(conn.execute("SELECT id, closed_at IS NULL FROM investigations").fetchall())
            assert rows == {"old": True, "new": False, "done": False}
    finally:
        with psycopg.connect(postgres_dsn, autocommit=True) as conn:
            conn.execute("DROP DATABASE upgrade_check WITH (FORCE)")


def test_upgrade_keeps_one_action_for_each_investigation(postgres_dsn: str) -> None:
    import psycopg

    from incident_agent.storage.migrate import migrate, migration_files

    # The newest action comes first. The kept one is marked with a star.
    before = {
        "retry": ("succeeded*", "blocked:superseded by a retry"),
        "waiting": ("awaiting_approval*", "awaiting_approval", "succeeded"),
        "running": ("awaiting_approval", "verifying_health*", "executing"),
        "stopped": ("requested", "rolled_back*"),
        "blocked": ("blocked:cooldown*", "blocked:cooldown"),
        "single": ("requested*",),
    }
    with psycopg.connect(postgres_dsn, autocommit=True) as conn:
        conn.execute("CREATE DATABASE upgrade_actions")
    try:
        with psycopg.connect(psycopg.conninfo.make_conninfo(postgres_dsn, dbname="upgrade_actions"), autocommit=True) as conn:
            conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TIMESTAMPTZ DEFAULT NOW())")
            for version, path in migration_files()[:4]:
                conn.execute(path.read_text(encoding="utf-8"))
                conn.execute("INSERT INTO schema_migrations (version, name) VALUES (%s, %s)", (version, path.name))
            for key, states in before.items():
                conn.execute("INSERT INTO investigations (id, status, correlation_key, service) VALUES (%s, 'closed', %s, 'catalog')", (key, key))
                for age, state in enumerate(states):
                    status, _, reason = state.rstrip("*").partition(":")
                    conn.execute(
                        """
                        INSERT INTO remediation_actions (id, investigation_id, mode, action, status, reason, requested_at)
                        VALUES (%s, %s, 'auto-remediate', 'x', %s, %s, NOW() - make_interval(mins => %s))
                        """,
                        (f"{key}-{age}", key, status, reason or None, age),
                    )
            assert 5 in migrate(conn)
            rows = {row[0]: row[1:] for row in conn.execute("SELECT id, status, superseded, reason FROM remediation_actions").fetchall()}
            for key, states in before.items():
                for age, state in enumerate(states):
                    status, superseded, _ = rows[f"{key}-{age}"]
                    assert superseded is not state.endswith("*"), f"{key}-{age}"
                    old = state.rstrip("*").partition(":")[0]
                    unstarted = superseded and old in ("requested", "awaiting_approval")
                    assert status == ("blocked" if unstarted else old), f"{key}-{age}"
            assert rows["waiting-1"][2] == "duplicate of another action" and rows["blocked-1"][2] == "cooldown"
    finally:
        with psycopg.connect(postgres_dsn, autocommit=True) as conn:
            conn.execute("DROP DATABASE upgrade_actions WITH (FORCE)")


def test_a_new_database_needs_no_extension_and_has_no_unused_tables(postgres_dsn: str) -> None:
    import psycopg

    with psycopg.connect(postgres_dsn, autocommit=True) as conn:
        assert conn.execute("SELECT extname FROM pg_extension WHERE extname <> 'plpgsql'").fetchall() == []
        assert unused(conn) == set()


def unused(conn: Any) -> set[str]:
    """The tables that migration 0006 drops, and the tables with a column that it drops."""
    tables = conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'").fetchall()
    columns = conn.execute("SELECT table_name FROM information_schema.columns WHERE column_name = 'embedding'").fetchall()
    return ({name for name, in tables} & {"changes", "budget_ledger", "investigation_alerts"}) | {name for name, in columns}


@pytest.mark.parametrize("wrote", [False, True], ids=["read", "wrote"])
@pytest.mark.parametrize("version", [5, 6])
def test_upgrade_waits_for_an_alert_that_is_being_stored(postgres_dsn: str, version: int, wrote: bool) -> None:
    import psycopg

    from incident_agent.storage.migrate import migrate, migration_files

    dsn = psycopg.conninfo.make_conninfo(postgres_dsn, dbname="upgrade_busy")
    failed: list[Exception] = []
    stored = "INSERT INTO alerts (alert_id, fingerprint, service, payload, investigation_id) VALUES (%s, 'F-1', 'catalog', '{}', 'inv-1')"

    def upgrade() -> None:
        try:
            with psycopg.connect(dsn, autocommit=True) as conn:
                migrate(conn, LIBRARY)
        except psycopg.Error as exc:
            failed.append(exc)

    with psycopg.connect(postgres_dsn, autocommit=True) as conn:
        conn.execute("CREATE DATABASE upgrade_busy")
    try:
        with psycopg.connect(dsn, autocommit=True) as conn, psycopg.connect(dsn) as intake:
            conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TIMESTAMPTZ DEFAULT NOW())")
            for number, path in migration_files()[:version]:
                conn.execute(path.read_text(encoding="utf-8"))
                conn.execute("INSERT INTO schema_migrations (version, name) VALUES (%s, %s)", (number, path.name))
            # What the intake of that version does for one group of alerts, with the upgrade started in the middle.
            intake.execute("SELECT 1 FROM alerts")
            intake.execute("INSERT INTO investigations (id, status, correlation_key, service) VALUES ('inv-1', 'queued', 'F-1', 'catalog')")
            if wrote:
                intake.execute(stored, ("A-0",))
            thread = threading.Thread(target=upgrade)
            thread.start()
            deadline = time.monotonic() + 10
            # The index alone waits only for writes, so after a read the upgrade can end at once.
            while thread.is_alive() and not conn.execute("SELECT 1 FROM pg_locks WHERE NOT granted").fetchall() and time.monotonic() < deadline:
                time.sleep(0.02)
            intake.execute(stored, ("A-1",))
            if version == 5:
                intake.execute("INSERT INTO investigation_alerts VALUES ('inv-1', 'A-1')")
            intake.commit()
            thread.join(10)
            assert not thread.is_alive() and failed == [] and unused(conn) == set()
            assert conn.execute("SELECT alert_id FROM alerts ORDER BY 1").fetchall() == [("A-0",), ("A-1",)][not wrote :]
            assert conn.execute("SELECT 1 FROM pg_indexes WHERE indexname = 'alerts_fingerprint_idx'").fetchall()
    finally:
        with psycopg.connect(postgres_dsn, autocommit=True) as conn:
            conn.execute("DROP DATABASE upgrade_busy WITH (FORCE)")


def test_upgrade_drops_what_nothing_read_and_keeps_the_data(postgres_dsn: str) -> None:
    import psycopg

    from incident_agent.storage.migrate import migrate, migration_files
    from incident_agent.storage.postgres_store import PostgresStore

    dsn = psycopg.conninfo.make_conninfo(postgres_dsn, dbname="upgrade_unused")
    with psycopg.connect(postgres_dsn, autocommit=True) as conn:
        conn.execute("CREATE DATABASE upgrade_unused")
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TIMESTAMPTZ DEFAULT NOW())")
            for version, path in migration_files()[:5]:
                conn.execute(path.read_text(encoding="utf-8"))
                conn.execute("INSERT INTO schema_migrations (version, name) VALUES (%s, %s)", (version, path.name))
            # The type was vector(8). The server of this test may lack that extension, and dropping it is the same.
            for table in ("evidence", "incident_notes"):
                conn.execute(f"ALTER TABLE {table} ADD COLUMN embedding REAL[]")
            conn.execute("INSERT INTO investigations (id, status, correlation_key, service) VALUES ('inv-1', 'closed', 'F-1', 'catalog')")
            conn.execute("INSERT INTO alerts (alert_id, fingerprint, service, payload, investigation_id) VALUES ('A-1', 'F-1', 'catalog', '{}', 'inv-1')")
            conn.execute("INSERT INTO investigation_alerts VALUES ('inv-1', 'A-1')")
            conn.execute(
                "INSERT INTO evidence (id, investigation_id, tool_name, args, payload, summary, embedding) "
                "VALUES ('inv-1:ev-1', 'inv-1', 'search_logs', '{}', '{}', 'one error', '{0.5}')"
            )
            conn.execute("INSERT INTO incident_notes VALUES ('note-old', 'catalog', 'a cause', 'an old note', '{0.5}')")
            assert unused(conn) == {"changes", "budget_ledger", "investigation_alerts", "evidence", "incident_notes"}
            assert 6 in migrate(conn, LIBRARY)
            assert unused(conn) == set() and migrate(conn, LIBRARY) == []
        upgraded = PostgresStore(dsn, schema_wait_seconds=5)
        assert upgraded.get_evidence("inv-1", "ev-1")["summary"] == "one error"
        assert [row["alert_id"] for row in upgraded.alerts_for("inv-1")] == ["A-1"]
        assert "an old note" in [row["notes"] for row in upgraded.get_notes("catalog")]
        assert upgraded.add_evidence("inv-1", "search_logs", {}, {}, "two errors")["id"] == "ev-2"
        upgraded.close()
    finally:
        with psycopg.connect(postgres_dsn, autocommit=True) as conn:
            conn.execute("DROP DATABASE upgrade_unused WITH (FORCE)")


class ExplainedConnection:
    """Keeps the plan of each statement that it runs."""

    def __init__(self, conn: Any) -> None:
        self.conn = conn
        self.plans: list[str] = []

    def execute(self, statement: str, values: Any = ()) -> Any:
        rows = self.conn.execute(f"EXPLAIN {statement}", values).fetchall()
        self.plans.append("\n".join(row["QUERY PLAN"] for row in rows))
        return self.conn.execute(statement, values)


def test_a_resolved_alert_does_not_read_the_whole_table(postgres_dsn: str) -> None:
    import psycopg

    from incident_agent.storage.migrate import migrate
    from incident_agent.storage.postgres_store import PostgresStore

    dsn = psycopg.conninfo.make_conninfo(postgres_dsn, dbname="many_alerts")
    with psycopg.connect(postgres_dsn, autocommit=True) as conn:
        conn.execute("CREATE DATABASE many_alerts")
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            migrate(conn, LIBRARY)
            conn.execute(
                "INSERT INTO investigations (id, status, correlation_key, service, closed_at) "
                "SELECT 'inv-' || n, 'closed', 'F-' || n, 'catalog', NOW() FROM generate_series(1, 10000) AS n"
            )
            conn.execute(
                "INSERT INTO alerts (alert_id, fingerprint, service, payload, investigation_id, resolved_at) "
                "SELECT 'A-' || n, 'F-' || n, 'catalog', '{}', 'inv-' || (n % 10000 + 1), NOW() FROM generate_series(1, 100000) AS n"
            )
            conn.execute("ANALYZE")
        store = PostgresStore(dsn, schema_wait_seconds=5)
        opened = store.accept_alerts([alert("A-new", "F-new")])[0]["investigation"]
        with store._connect() as conn:
            explained = ExplainedConnection(conn)
            resolved = store._resolve(explained, alert("A-new", "F-new"))
        assert resolved["id"] == opened["id"] and resolved["alert_state"] == "resolved"
        plans = [plan for plan in explained.plans if " alerts" in plan]
        assert len(plans) == 3 and not [plan for plan in plans if "Seq Scan on alerts" in plan], plans
        store.close()
    finally:
        with psycopg.connect(postgres_dsn, autocommit=True) as conn:
            conn.execute("DROP DATABASE many_alerts WITH (FORCE)")


def test_investigation_role_cannot_write_remediation_rows(postgres_dsn: str, postgres_store: Any) -> None:
    import psycopg

    from incident_agent.storage.migrate import INVESTIGATION_ROLE, REMEDIATION_ROLE, apply_roles
    from incident_agent.storage.postgres_store import PostgresStore

    secrets = {INVESTIGATION_ROLE: "test-only-one", REMEDIATION_ROLE: "test-only-two"}
    with psycopg.connect(postgres_dsn, autocommit=True) as conn:
        apply_roles(conn, secrets)
        apply_roles(conn, secrets)

    def connect(role: str) -> Any:
        return PostgresStore(psycopg.conninfo.make_conninfo(postgres_dsn, user=role, password=secrets[role]), schema_wait_seconds=5)

    investigator, remediator = connect(INVESTIGATION_ROLE), connect(REMEDIATION_ROLE)
    try:
        row = supported(investigator)
        claimed = investigator.accept_alerts([alert("A-9", "F-9")])[0]["investigation"]
        assert investigator.claim("worker")["id"] == claimed["id"]
        investigator.add_evidence(row["id"], "search_logs", {}, {}, "s")
        investigator.enqueue_notification(row["id"], "progress", {})
        investigator.claim_deliveries(["stream"])
        remediator.create_action(action(row["id"]), CHECKS)
        remediator.transition_action("act-1", "requested", "awaiting_approval")
        remediator.update_investigation(row["id"], status="awaiting_approval")
        remediator.enqueue_notification(row["id"], "remediation_status", {})
        remediator.audit("remediator", "event", {}, row["id"])
        refused = (
            lambda: investigator.create_action(action(row["id"], "act-2"), []),
            lambda: investigator.transition_action("act-1", "awaiting_approval", "denied", approval={"actor": "w", "decision": "deny"}),
            lambda: investigator.save_policy_checks("act-1", CHECKS),
            lambda: remediator.add_evidence(row["id"], "search_logs", {}, {}, "s"),
        )
        for write in refused:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                write()
    finally:
        investigator.close()
        remediator.close()
        with psycopg.connect(postgres_dsn, autocommit=True) as conn:
            for role in secrets:
                conn.execute(f"DROP OWNED BY {role}")
                conn.execute(f"DROP ROLE {role}")
