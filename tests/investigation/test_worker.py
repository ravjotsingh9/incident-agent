"""Claiming, retries, lease renewal, handoff, and live captures."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from incident_agent.investigation import worker
from incident_agent.investigation.environment import environment_of
from incident_agent.investigation.llm import MissingCredentials, ProviderFailed, RequestRateLimiter, RoleModels, live_models
from incident_agent.notifications.notifier import notification_text
from incident_agent.remediation import remediator_service
from incident_agent.remediation.remediation import RemediationExecutor
from incident_agent.remediation.remediator_service import poll_pending
from incident_agent.storage.model import LeaseLost
from incident_agent.shared.system import Action, KnownAlert, Playbook, System
from incident_agent.tools.kubernetes.environment import KUBERNETES, kubernetes_environment
from incident_agent.tools.kubernetes.toolset import ClusterAccess
from tests.conftest import ROOT
from tests.helpers import Script, alert, answer_metrics, models, policy, run_together, text, tool
from tests.sample_system import LIBRARY
from tests.tools.cluster import cluster_diagnosis, cluster_models, sample_profile

WITH_PLAYBOOK = {"service": "catalog", "cause_category": "stale_index"}


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker, "RETRY_DELAY_SECONDS", 0.0)


def use(monkeypatch: pytest.MonkeyPatch, **roles: Any) -> None:
    monkeypatch.setattr(worker, "live_models", lambda environment: models(**roles))
    answer_metrics(monkeypatch)


def test_stored_alert_selects_the_task(store: Any) -> None:
    cases = [
        (alert("A-1", "held-records"), "sample-held-records"),
        (alert("A-2", "0a28cc", alert_name="CatalogTimeouts"), "sample-short-loans-timeout"),
    ]
    for row, expected in cases:
        opened = store.accept_alerts([row])[0]["investigation"]
        assert worker.task_for(store, opened)["id"] == expected


def test_joined_alerts_reach_the_model_as_one_task(store: Any) -> None:
    names = ("CatalogSlow", "CatalogTimeouts", "CatalogRecordsHeld")
    rows = [alert(f"A-{name}", "service:catalog", alert_name=name) for name in names]
    for row in rows:
        row["fingerprint"] = row["alert_id"]
    opened = [result["investigation"]["id"] for result in store.accept_alerts(rows)]
    assert len(set(opened)) == 1
    task = worker.task_for(store, store.get_investigation(opened[0]))
    assert task["id"] == "sample-held-records"
    related = task["prompt"].split("Related alerts on the same service: ")[1]
    assert "CatalogSlow" in related and "CatalogTimeouts" in related and "RecordsHeld" not in related


def test_unknown_alert_keeps_its_identity(store: Any) -> None:
    payload = {"labels": {"alertname": "DiskFull", "mount": "/data"}, "annotations": {"summary": "disk is 98% full"}}
    opened = store.accept_alerts([alert("A-1", "F-9", "loans", alert_name="DiskFull", payload=payload)])[0]["investigation"]
    task = worker.task_for(store, opened)
    assert task["service"] == "loans" and task["id"] == "alert-loans-diskfull"
    for part in ("DiskFull", "loans", "/data", "98% full"):
        assert part in task["prompt"]
    assert "catalog" not in task["prompt"].lower()
    worker.process_one(store)
    row = store.get_investigation(opened["id"])
    assert row["diagnosis_detail"]["cause_category"] == "unknown"


def test_repeated_crash_stops_after_three_attempts(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    use(monkeypatch, lead=Script(ValueError("secret value")))
    opened = store.accept_alerts([alert()])[0]["investigation"]
    statuses = [worker.process_one(store, live=True)["status"] for _ in range(3)]
    assert statuses == ["queued", "queued", "unresolved"]
    assert worker.process_one(store, live=True) is None
    row = store.get_investigation(opened["id"])
    assert "after 3 attempts" in row["outcome_reason"] and "secret" not in row["outcome_reason"]
    assert row["token_used"] == sum(turn["input_tokens"] for turn in store.list_llm_turns(opened["id"]))
    body = store.list_notifications(opened["id"])[0]["body"]
    assert (body["status"], body["investigation_id"], body["service"]) == ("unresolved", opened["id"], "catalog")


def test_an_unrelated_error_with_a_retryable_mark_is_not_a_provider_failure(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    failure = ValueError("secret value")
    failure.retryable = False
    use(monkeypatch, lead=Script(failure))
    opened = store.accept_alerts([alert()])[0]["investigation"]
    assert [worker.process_one(store, live=True)["status"] for _ in range(3)] == ["queued", "queued", "unresolved"]
    assert "unexpected ValueError" in store.get_investigation(opened["id"])["outcome_reason"]


@pytest.mark.parametrize("failure", [ProviderFailed("gemini model gone-1: provider HTTP 404", retryable=False), MissingCredentials("GEMINI_API_KEY is not set")])
def test_permanent_provider_failure_is_not_retried(store: Any, monkeypatch: pytest.MonkeyPatch, failure: Exception) -> None:
    use(monkeypatch, assess=Script(failure))
    store.accept_alerts([alert()])
    row = worker.process_one(store, live=True)
    assert (row["status"], row["outcome_reason"]) == ("unresolved", str(failure))
    assert worker.process_one(store, live=True) is None


def test_default_workers_have_distinct_owners(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    first = worker.default_worker_id()
    monkeypatch.setattr(worker.os, "getpid", lambda: 999_999)
    assert worker.default_worker_id() != first


def test_renewal_survives_errors_and_keeps_the_lease(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker, "LEASE_SECONDS", 0.6)
    original, calls = store.heartbeat, []

    def flaky(*args: Any, **kwargs: Any) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionError("database restarted")
        original(*args, **kwargs)

    monkeypatch.setattr(store, "heartbeat", flaky)

    def slow(_: Any) -> dict[str, Any]:
        time.sleep(1.2)
        return text("Catalog latency is above normal.")

    use(monkeypatch, assess=Script(slow))
    store.accept_alerts([alert()])
    row = worker.process_one(store, live=True)
    assert (row["status"], row["attempts"]) == ("remediation_pending", 1)
    assert len(calls) > 3


def test_worker_that_lost_its_lease_writes_nothing(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    opened = store.accept_alerts([alert()])[0]["investigation"]

    def stolen(_: Any) -> dict[str, Any]:
        store.requeue_job(opened["id"])
        assert store.claim("other")["id"] == opened["id"]
        return text("Catalog latency is above normal.")

    use(monkeypatch, assess=Script(stolen))
    row = worker.process_one(store, live=True)
    assert row["claimed_by"] == "other"
    assert not row["diagnosis"] and row["status"] == "claimed"


def test_a_stopped_investigation_sends_no_more_model_calls(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    opened = store.accept_alerts([alert()])[0]["investigation"]

    def stop(_: Any) -> dict[str, Any]:
        assert store.stop_investigation(opened["id"], "console")["status"] == "unresolved"
        return tool("query_metrics", service="catalog")

    assess = Script(stop)
    others = {role: Script(RuntimeError("must not run")) for role in ("subagent", "lead", "verifier")}
    use(monkeypatch, assess=assess, **others)
    row = worker.process_one(store, live=True)
    assert len(assess.requests) == 1 and not any(script.requests for script in others.values())
    assert (row["status"], row["outcome_reason"], row["verdict"]) == ("unresolved", "stopped by the operator", None)
    assert row["closed_at"] and worker.process_one(store, live=True) is None
    assert store.list_notifications(opened["id"])[0]["body"]["reason"] == "stopped by the operator"
    assert [item["event"] for item in store.list_audit(opened["id"])] == ["investigation_stopped"]
    # The same alert does not start it again.
    assert store.accept_alerts([alert()])[0]["duplicate"] and worker.process_one(store, live=True) is None


def test_crash_after_diagnosis_resumes_at_the_handoff(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    opened = store.accept_alerts([alert()])[0]["investigation"]
    store.claim("crashed", lease_seconds=0.01)
    store.update_investigation(opened["id"], status="diagnosed", verdict="supported", diagnosis="stored", diagnosis_detail=WITH_PLAYBOOK)
    time.sleep(0.05)
    use(monkeypatch, assess=Script(RuntimeError("must not run")))
    row = worker.process_one(store, live=True)
    assert (row["status"], row["diagnosis"]) == ("remediation_pending", "stored")
    assert store.list_llm_turns(opened["id"]) == []


def events_and_statuses(store: Any, investigation_id: str) -> tuple[list[tuple[str, Any]], list[Any]]:
    entries = [(row["actor"], row["detail"]) for row in store.list_audit(investigation_id) if row["event"] == "no_playbook"]
    notes = [row["body"] for row in store.list_notifications(investigation_id) if row["kind"] == "remediation_status"]
    return entries, notes


@pytest.mark.parametrize("system", [System(), replace(LIBRARY, playbooks={})], ids=["no system", "no playbook"])
def test_a_supported_diagnosis_without_a_playbook_closes_in_the_worker(
    store: Any, monkeypatch: pytest.MonkeyPatch, system: System
) -> None:
    def diagnose(leased: Any, investigation: dict[str, Any], *_: Any) -> None:
        leased.update_investigation(investigation["id"], status="diagnosed", verdict="supported", diagnosis_detail=WITH_PLAYBOOK)

    monkeypatch.setattr(worker, "_investigate", diagnose)
    opened = store.accept_alerts([alert()])[0]["investigation"]
    row = worker.process_one(store, system=system)
    assert (row["id"], row["status"], row["outcome_reason"]) == (opened["id"], "closed", "no playbook for this diagnosis")
    assert row["closed_at"] and row["lease_token"] is None
    # A remediator that also runs adds nothing.
    remediator_service.poll_pending(store, lambda: pytest.fail("a closed investigation needs no executor"))
    note = {"investigation_id": opened["id"], "service": "catalog", "status": "no_action", "reason": row["outcome_reason"]}
    assert events_and_statuses(store, opened["id"]) == ([("worker", WITH_PLAYBOOK)], [note])
    later = store.accept_alerts([alert("A-2")])[0]["investigation"]
    assert (later["id"] != opened["id"], later["status"]) == (True, "queued")


@pytest.mark.parametrize("failing", ["enqueue_notification", "audit", "complete_job"])
def test_a_close_without_a_playbook_that_stopped_half_way_is_finished_once(
    store: Any, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    monkeypatch.setattr(worker, "LEASE_SECONDS", 0.2)
    opened = store.accept_alerts([alert()])[0]["investigation"]
    store.claim("crashed", lease_seconds=0.01)
    unknown = {"service": "catalog", "cause_category": "unknown"}
    store.update_investigation(opened["id"], status="diagnosed", verdict="supported", diagnosis_detail=unknown)
    time.sleep(0.05)

    def crash(*_: Any, **__: Any) -> None:
        raise RuntimeError("stopped here")

    with monkeypatch.context() as broken:
        broken.setattr(store, failing, crash)
        with pytest.raises(RuntimeError):
            worker.process_one(store)
    assert store.get_investigation(opened["id"])["closed_at"] is None
    time.sleep(0.3)
    row = worker.process_one(store)
    assert (row["status"], row["attempts"]) == ("closed", 1)
    entries, notes = events_and_statuses(store, opened["id"])
    assert entries == [("worker", unknown)] and [body["status"] for body in notes] == ["no_action"]


def test_two_workers_split_the_queue(store: Any) -> None:
    store.accept_alerts([alert("A-1", "F-1"), alert("A-2", "F-2")])
    rows = run_together(2, lambda index: worker.process_one(store, worker_id=f"w{index}"))
    assert len({row["id"] for row in rows}) == 2


@pytest.mark.usefixtures("freezereplay")
def test_retry_appends_to_one_capture(store: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    opened = store.accept_alerts([alert()])[0]["investigation"]
    use(monkeypatch, verifier=Script(ProviderFailed("gemini model x: provider HTTP 429")))
    assert worker.process_one(store, live=True)["status"] == "queued"
    [path] = (tmp_path / "capture").glob("*.json")
    assert path.name == f"{opened['id']}-live.json"
    partial = json.loads(path.read_text(encoding="utf-8"))
    use(monkeypatch)
    assert worker.process_one(store, live=True)["status"] == "remediation_pending"
    merged = json.loads(path.read_text(encoding="utf-8"))

    def spans(payload: Any) -> list[dict[str, Any]]:
        found, pending = [], list(payload["trace"]["roots"])
        while pending:
            found.append(pending.pop())
            pending.extend(found[-1].get("children") or [])
        return found

    assert {row["span_id"] for row in spans(partial)} < {row["span_id"] for row in spans(merged)}
    assert len([row for row in spans(merged) if row["name"] == "phase verifier"]) == 2
    assert "429" in partial["final_answer"] and "429" not in merged["final_answer"]
    assert merged["token_totals"]["total_tokens"] == store.get_investigation(opened["id"])["token_used"]


@pytest.mark.usefixtures("freezereplay")
def test_a_refused_capture_does_not_lose_the_diagnosis(
    store: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: Any
) -> None:
    import freezereplay.record
    from freezereplay.redact import RedactionError

    def refuse(*_: Any) -> None:
        raise RedactionError("github-token is still in result")

    monkeypatch.setattr(freezereplay.record, "write_run", refuse)
    use(monkeypatch)
    store.accept_alerts([alert()])
    assert worker.process_one(store, live=True)["status"] == "remediation_pending"
    assert "kept no capture" in capsys.readouterr().out and not list((tmp_path / "capture").glob("*.json"))


def live_adapters(environment: Any) -> RoleModels:
    """The live adapters with the real requests and replies of a provider, and scripted answers behind them."""
    scripted = models()
    adapters = live_models(environment, RequestRateLimiter(limit=1000))

    def answers(role: str) -> Any:
        def transport(_url: str, _headers: Any, payload: Any, _timeout: float) -> dict[str, Any]:
            message = scripted.for_role(role).chat(payload["messages"])["message"]
            calls = [
                {"id": call["id"], "type": "function", "function": {"name": call["name"], "arguments": json.dumps(call["arguments"])}}
                for call in message["tool_calls"]
            ]
            return {"choices": [{"message": {**message, "tool_calls": calls}, "finish_reason": "stop"}]}

        return transport

    for role, adapter in adapters.adapters.items():
        adapter.transport = answers(role)
    return adapters


def test_live_runs_without_freezereplay_give_a_diagnosis_and_one_notice(
    store: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # None in this table makes the import fail, also where the package is installed.
    for name in ("freezereplay", "freezereplay.record", "freezereplay.redact", "freezereplay.replay"):
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    monkeypatch.setattr(worker, "live_models", live_adapters)
    answer_metrics(monkeypatch)
    for number in range(2):
        store.accept_alerts([alert(f"A-{number}", f"F-{number}")])
        row = worker.process_one(store, live=True)
        assert (row["status"], row["verdict"]) == ("remediation_pending", "supported")
    notices = [record for record in caplog.records if "live runs are not recorded" in record.message]
    assert len(notices) == 1 and not (tmp_path / "capture").exists()


def test_a_worker_that_cannot_renew_its_lease_makes_no_more_calls(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker, "LEASE_SECONDS", 0.3)

    def unreachable(*_: Any, **__: Any) -> None:
        raise ConnectionError("database is unreachable")

    monkeypatch.setattr(store, "heartbeat", unreachable)

    def slow(_: Any) -> dict[str, Any]:
        time.sleep(0.9)
        return text("Catalog latency is above normal.")

    later = {role: Script(text("late")) for role in ("subagent", "lead", "verifier")}
    use(monkeypatch, assess=Script(slow), **later)
    store.accept_alerts([alert()])
    row = worker.process_one(store, live=True)
    assert [script.requests for script in later.values()] == [[], [], []]
    assert not row["diagnosis"] and row["closed_at"] is None


def test_the_heartbeat_reports_a_stolen_lease(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker, "LEASE_SECONDS", 0.3)
    store.accept_alerts([alert()])
    claimed = store.claim("first", lease_seconds=30)
    with worker._Lease(store, claimed) as lease:
        lease.check()
        store.requeue_job(claimed["id"])
        assert store.claim("other")["id"] == claimed["id"]
        time.sleep(0.4)
        with pytest.raises(LeaseLost):
            lease.check()


@pytest.mark.parametrize("system", ["", "tests.sample_system:LIBRARY"])
def test_an_offline_worker_without_a_scripted_model_stops_and_names_both_settings(
    system: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("INCIDENT_SYSTEM", system)
    assert worker.main() == 2
    assert "LIVE_INVESTIGATION" in caplog.text and "INCIDENT_SYSTEM" in caplog.text


LOADED = """
import sys
from incident_agent.investigation import worker
from incident_agent.storage.store import MemoryStore
from tests.helpers import alert, models

store = MemoryStore()
store.accept_alerts([alert()])
worker.live_models = lambda environment: models()
row = worker.process_one(store, live={live})
assert row["status"] in {{"closed", "unresolved"}}, row
print(*sorted(name for name in sys.modules if name.startswith(("incident_agent", "tests.sample"))))
"""


@pytest.mark.parametrize("live", [True, False])
def test_the_worker_loads_no_driver_and_a_scripted_model_only_offline(live: bool, tmp_path: Path) -> None:
    done = subprocess.run(
        [sys.executable, "-c", LOADED.format(live=live)], capture_output=True, text=True, check=True, cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT), "CAPTURE_DIR": str(tmp_path)},
    )
    loaded = set(done.stdout.splitlines()[-1].split())
    assert ("tests.sample_app" in loaded) is not live
    assert "tests.sample_system" in loaded
    assert not {name for name in loaded if name.startswith("incident_agent.remediation") or name == "tests.sample_services"}


CLUSTER_SYSTEM = System(
    name="cluster", environment=KUBERNETES, scripted_model="tests.sample_app:scripted_models"
)


def start_once(monkeypatch: pytest.MonkeyPatch, system: str) -> int:
    """The worker starts, finds no work, and stops."""
    monkeypatch.setenv("INCIDENT_SYSTEM", system)
    monkeypatch.setattr(worker, "configure_logging", lambda name: None)
    monkeypatch.setattr(threading.Event, "is_set", lambda self: True)
    return worker.main()


def test_the_worker_says_at_its_start_which_toolsets_can_run(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    monkeypatch.setenv("PATH", "")
    assert start_once(monkeypatch, "tests.investigation.test_worker:CLUSTER_SYSTEM") == 0
    assert "toolset kubernetes cannot run: kubectl is not installed" in caplog.text
    assert "toolset telemetry-mcp cannot run: no telemetry profile is given" in caplog.text
    assert "toolset evidence is ready" in caplog.text


MISNAMED_CONNECTION = replace(CLUSTER_SYSTEM, connections={"kubernets": object()})
CONNECTED = replace(CLUSTER_SYSTEM, connections={"telemetry-mcp": sample_profile(lambda *_: "ok")})


def test_the_start_report_uses_the_connections_of_the_system(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    assert start_once(monkeypatch, "tests.investigation.test_worker:CONNECTED") == 0
    assert "toolset telemetry-mcp is ready" in caplog.text


def test_a_connection_of_no_toolset_stops_the_worker(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    assert start_once(monkeypatch, "tests.investigation.test_worker:MISNAMED_CONNECTION") == 2
    assert "kubernets" in caplog.text


# An alert of a cluster ------------------------------------------------------------------------


class Cluster:
    """Records what the worker asks `kubectl` and the telemetry servers."""

    def __init__(self, **deployments: str) -> None:
        """The name of the one deployment in a namespace. `web` where none is given."""
        self.deployments = deployments
        self.commands: list[list[str]] = []
        self.queries: list[str] = []

    def kubectl(self, arguments: list[str]) -> "subprocess.CompletedProcess[str]":
        self.commands.append(arguments)
        namespace = next((part.partition("=")[2] for part in arguments if part.startswith("--namespace=")), "")
        name = self.deployments.get(namespace, "web")
        rows = {"pods": f"{name}-1  1/1", "deployments": f"deployment.apps/{name}  1/1"}.get(arguments[1].split(",")[0], "")
        body = json.dumps({"items": []}) if "--output=json" in arguments else f"NAME  READY\n{rows}"
        return subprocess.CompletedProcess(arguments, 0, body, "")

    def telemetry(self, _server: str, _tool: str, arguments: dict[str, Any]) -> str:
        self.queries.append(str(arguments.get("query") or ""))
        return "No firing alerts"

    def system(self, **changes: Any) -> System:
        connections = {"kubernetes": ClusterAccess(self.kubectl), "telemetry-mcp": sample_profile(self.telemetry)}
        return System(**{"name": "cluster", "environment": KUBERNETES, "connections": connections, **changes})

    def namespaces(self) -> list[str]:
        return list(dict.fromkeys(part.partition("=")[2] for each in self.commands for part in each if part.startswith("--namespace=")))


def investigate(store: Any, monkeypatch: pytest.MonkeyPatch, system: System, *labels: Any, **roles: Any) -> dict[str, Any]:
    """The final row after the worker took the alerts with these labels."""
    monkeypatch.setattr(worker, "live_models", lambda environment: cluster_models(**roles))
    rows = [
        alert(f"A-{n}", f"F-{n}", "web", correlation_key="service:web", alert_name=each.get("alertname", f"Alert{n}"), payload={"labels": each})
        for n, each in enumerate(labels)
    ]
    store.accept_alerts(rows)
    row = worker.process_one(store, live=True, system=system)
    assert row is not None
    return row


def test_the_worker_reads_the_namespace_of_an_alert_and_the_given_telemetry(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = Cluster()
    row = investigate(store, monkeypatch, cluster.system(), {"namespace": "shop", "service": "web"})
    assert cluster.namespaces() == ["shop"]
    evidence = store.list_evidence(row["id"])
    read = {each["tool_name"] for each in evidence if (each["args"] or {}).get("namespace") == "shop"}
    assert {"list_resources", "check_pods", "get_events", "list_recent_changes"} <= read
    assert any('namespace="shop"' in query for query in cluster.queries)
    assert not any(each["payload"].get("degraded") for each in evidence)
    assert row["confidence_facts"]["degraded_sources"] == []


@pytest.mark.parametrize("label", [
    "--all-namespaces", "all", "Shop", "shop/x", "shop web", "-shop", "shop.web", "a" * 64, "shop\n", "", 7, None, ["shop"], {"a": 1},
])
def test_a_label_that_is_no_namespace_never_reaches_the_cluster(label: Any, store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = Cluster()
    investigate(store, monkeypatch, cluster.system(), {"namespace": label})
    assert cluster.commands and cluster.namespaces() == []
    assert not any("--all-namespaces" in each for each in cluster.commands)


@pytest.mark.parametrize(("known", "expected"), [
    ({}, ["cart", "shop", "db"]),
    ({"slow": KnownAlert("web-slow", "web", "WebSlow", "p95", "p95 > 1")}, ["shop", "cart", "db"]),
])
def test_every_namespace_is_read_once_and_that_of_the_primary_alert_first(
    known: dict[str, KnownAlert], expected: list[str], store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    labels = [{"namespace": "cart"}, {"namespace": "shop", "alertname": "WebSlow"}, {"namespace": "cart"}, {"namespace": "db"}, {}]
    cluster = Cluster()
    investigate(store, monkeypatch, cluster.system(known_alerts=known), *labels)
    assert cluster.namespaces() == expected


def test_an_alert_without_a_namespace_keeps_its_task(store: Any) -> None:
    opened = store.accept_alerts([alert("A-1", "held-records")])[0]["investigation"]
    assert set(worker.task_for(store, opened)) == {"id", "prompt", "service"}


def with_playbook(cluster: Cluster) -> System:
    return cluster.system(
        environment=kubernetes_environment(("bad_release",)),
        actions={"undo": Action("Undo {service}.")},
        playbooks={("deployment/web", "bad_release"): Playbook("undo", "deployment/web")},
        playbook_namespace="production",
        health_services=("deployment/web",),
    )


def blames_web(**changes: Any) -> Script:
    return Script(text("Enough."), cluster_diagnosis(**{"service": "Deployment/web", "cause_category": "bad_release", **changes}))


@pytest.mark.parametrize(("category", "status"), [("bad_release", "remediation_pending"), ("unknown", "closed")])
def test_the_category_of_a_cluster_diagnosis_selects_its_playbook(
    category: str, status: str, store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    lead = blames_web(cause_category=category, namespace="production")
    row = investigate(store, monkeypatch, with_playbook(Cluster()), {"namespace": "production"}, lead=lead)
    assert (row["status"], row["diagnosis_detail"]["cause_category"]) == (status, category)
    assert "one of: bad_release, unknown." in json.dumps(lead.requests[-1]["messages"])


@pytest.mark.parametrize(
    ("alerting", "named", "stored"),
    [
        ("staging", "staging", "staging"),
        # The model names the namespace of the playbooks, but nobody looked there.
        ("staging", "production", ""),
        ("production", "", ""),
        ("production", None, ""),
        ("production", ["production"], ""),
    ],
)
def test_a_diagnosis_without_the_namespace_of_the_playbooks_plans_no_repair(
    alerting: str, named: Any, stored: str, store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = investigate(store, monkeypatch, with_playbook(Cluster()), {"namespace": alerting}, lead=blames_web(namespace=named))
    assert (row["status"], row["verdict"], row["diagnosis_detail"]["namespace"]) == ("closed", "supported", stored)
    [entry] = [each for each in store.list_audit(row["id"]) if each["event"] == "no_playbook"]
    assert stored in str(entry) and "namespace" in str(entry)


def test_a_longer_name_in_the_namespace_of_the_playbooks_starts_no_repair(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The model blames production, where only `webhook` runs, and the fault is in staging."""
    system = with_playbook(Cluster(production="webhook"))
    labels = [{"namespace": "staging"}, {"namespace": "production"}]
    row = investigate(store, monkeypatch, system, *labels, lead=blames_web(namespace="production"))
    assert (row["status"], row["diagnosis_detail"]["namespace"]) == ("closed", "")


class ClusterDriver:
    def __init__(self) -> None:
        self.applied: list[tuple[str, str, str]] = []

    def apply(self, action: str, service: str, before: Any = None, namespace: str = "") -> list[list[Any]]:
        before([[namespace, service, 1]])
        self.applied.append((action, service, namespace))
        return [[namespace, service, 1]]

    def restore(self, prior: list[list[Any]]) -> None: ...

    def check(self) -> dict[str, Any]:
        return {"deployment/web": {"healthy": True}}


@pytest.mark.parametrize("alerting", ["production", "staging"])
def test_a_repair_stays_in_its_namespace_from_the_alert_to_the_driver(
    alerting: str, store: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    system, driver = with_playbook(Cluster()), ClusterDriver()
    row = investigate(store, monkeypatch, system, {"namespace": alerting}, lead=blames_web(namespace=alerting))
    path = policy(tmp_path, "human-approval", allowlist=["undo"])
    executors = lambda: RemediationExecutor(store, driver, driver, policy_path=path, system=system)  # noqa: E731
    poll_pending(store, executors, now=0)
    if alerting == "staging":
        assert store.list_actions() == [] and store.get_investigation(row["id"])["status"] == "closed"
        # A request that no playbook selected is stopped by the policy check.
        action = executors().request(store.get_investigation(row["id"]), "undo", "deployment/web")["action"]
        assert action["status"] == "blocked" and "namespace staging" in action["reason"] and driver.applied == []
        return
    [action] = store.list_actions()
    [asked] = [each for each in store.list_notifications(row["id"]) if each["body"].get("status") == "awaiting_approval"]
    assert "undo on deployment/web in production" in notification_text(asked)
    [reach] = [each for each in store.list_policy_checks([action["id"]]) if each["check_name"] == "blast_radius"]
    assert reach["reason"].endswith("in namespace production")
    runner = executors()
    done = runner.execute(runner.approve(action["id"], "console")["action"])["action"]
    assert done["status"] == "succeeded" and driver.applied == [("undo", "deployment/web", "production")]


def test_a_driver_that_takes_no_namespace_changes_no_cluster(store: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class Old(ClusterDriver):
        def apply(self, action: str, service: str, before: Any = None) -> list[list[Any]]:  # type: ignore[override]
            return super().apply(action, service, before)

    system, driver = with_playbook(Cluster()), Old()
    investigate(store, monkeypatch, system, {"namespace": "production"}, lead=blames_web(namespace="production"))
    path = policy(tmp_path, "auto-remediate", allowlist=["undo"])
    poll_pending(store, lambda: RemediationExecutor(store, driver, driver, policy_path=path, system=system), now=0)
    [action] = store.list_actions()
    assert action["status"] == "rolled_back" and "namespace" in action["reason"] and driver.applied == []


@pytest.mark.parametrize("name", ["no_such_module:TOOLSET", "tests.sample_system:LIBRARY"])
def test_a_wrong_toolset_setting_stops_the_worker(
    name: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("INCIDENT_TOOLSETS", name)
    environment = replace(environment_of(LIBRARY))
    monkeypatch.setattr(worker, "environment_of", lambda system: environment)
    assert start_once(monkeypatch, "tests.sample_system:LIBRARY") == 2
    assert "INCIDENT_TOOLSETS" in caplog.text
