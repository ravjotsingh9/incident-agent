"""An investigation of a Kubernetes application that has a fault for certain, on a fake cluster."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from typing import Any

import pytest

from incident_agent.investigation.investigation import InvestigationRuntime
from incident_agent.investigation.llm import ProviderFailed
from incident_agent.shared.system import System, playbook_for
from incident_agent.storage.store import MemoryStore
from incident_agent.tools.kubernetes.environment import KUBERNETES
from incident_agent.tools.kubernetes.toolset import ClusterAccess
from tests.helpers import Script, text, tool
from tests.tools.cluster import checked, cluster_diagnosis, cluster_models, read_required, sample_profile

GIVEN_FAULT = replace(KUBERNETES, fault_is_given=True)
TASK = {"id": "t", "service": "Hotel", "namespaces": ["hotel"], "prompt": "Hotel fails. Find the object at fault."}
NO_FAULT = {"service": "none", "symptom": "none", "diagnosis": "There is no object at fault. Every pod is running (ev-1)."}


def cluster(arguments: list[str]) -> "subprocess.CompletedProcess[str]":
    if "--show-managed-fields" in arguments:
        changed = [{"kind": "Service", "metadata": {"name": name, "creationTimestamp": f"2026-01-0{day}T00:00:00Z"}}
                   for day, name in enumerate(("oldest", "older", "newer", "newest"), 1)]
        return subprocess.CompletedProcess(arguments, 0, json.dumps({"items": changed}), "")
    if "--output=json" in arguments:
        return subprocess.CompletedProcess(arguments, 0, json.dumps({"kind": "Service", "metadata": {"name": arguments[2]}}), "")
    return subprocess.CompletedProcess(arguments, 0, f"NAME  READY\n{arguments[1]}  1/1", "")


def investigate(**roles: Script) -> tuple[dict[str, Any], InvestigationRuntime]:
    store = MemoryStore()
    connections = {"kubernetes": ClusterAccess(cluster), "telemetry-mcp": sample_profile(lambda *_: "No firing alerts")}
    runtime = InvestigationRuntime(
        TASK, llm=cluster_models(**roles), store=store, investigation_id="i", replay=False, environment=GIVEN_FAULT,
        connections=connections,
    )
    runtime.run()
    row = store.get_investigation("i")
    assert row is not None
    return {**row, "evidence": store.list_evidence("i")}, runtime


def test_a_supported_diagnosis_names_an_object_and_has_no_playbook() -> None:
    row, runtime = investigate()
    assert row["verdict"] == "supported" and runtime.calls == 10 and runtime.tokens > 0
    assert row["diagnosis_detail"]["cause_category"] == "unknown"
    assert playbook_for(System(), {"diagnosis_detail": row["diagnosis_detail"]}) is None


def test_the_survey_is_stored_before_the_first_model_call() -> None:
    assess = Script(text("The search service is failing now."))
    row, _ = investigate(assess=assess)
    looked = [(item["tool_name"], json.dumps(item.get("args") or {})) for item in row["evidence"]]
    for name, part in (("list_resources", "pods"), ("list_resources", "networkpolicies"), ("list_resources", "resourcequotas"), ("get_events", "hotel")):
        assert any(name == used and part in arguments for used, arguments in looked), part
    assert '"handle": "ev-8"' in assess.requests[0]["messages"][1]["content"]


def test_the_newest_definitions_are_read_before_the_first_model_call() -> None:
    row, _ = investigate()
    read = [item["args"]["name"] for item in row["evidence"] if item["tool_name"] == "get_resource"]
    assert read[:4] == ["newest", "newer", "older", "oldest"]


def test_a_verifier_that_reads_nothing_supports_nothing() -> None:
    row, runtime = investigate(verifier=Script(checked()))
    assert row["verdict"] == "unresolved" and "selects no pods" in (row["diagnosis_detail"] or runtime.proposed)["diagnosis"]


def test_a_tool_of_another_environment_is_refused() -> None:
    lead = Script(tool("get_recent_changes", service="search"), text("Collected."), cluster_diagnosis())
    investigate(lead=lead)
    reply = next(m for m in lead.requests[-1]["messages"] if m["role"] == "tool")
    assert reply["content"]["refused"] is True and "list_resources" in reply["content"]["allowed_tools"]


def test_a_budget_that_ends_the_verifier_keeps_the_diagnosis(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INVESTIGATION_TOKEN_CAP", "55")
    row, runtime = investigate()
    assert row["status"] == "budget_stopped" and "selects no pods" in runtime.proposed["diagnosis"]
    monkeypatch.setenv("INVESTIGATION_TOKEN_CAP", "15")
    row, runtime = investigate()
    assert not row["diagnosis_detail"] and not runtime.proposed


def test_a_provider_failure_keeps_the_evidence() -> None:
    row, runtime = investigate(verifier=Script(ProviderFailed("quota is used up")))
    assert row["status"] == "provider_failed" and row["evidence"] and "quota is used up" in str(runtime.failure)


def test_no_fault_is_not_an_answer_and_the_lead_looks_again() -> None:
    lead = Script(
        text("I have enough evidence."), cluster_diagnosis(**NO_FAULT),
        tool("get_pod_logs", pod="search-1", namespace="hotel"), text("Collected."), cluster_diagnosis(),
    )
    row, _ = investigate(lead=lead)
    assert "selects no pods" in row["diagnosis_detail"]["diagnosis"] and row["verdict"] == "supported"
    assert any(item["tool_name"] == "get_pod_logs" for item in row["evidence"])
    assert "Healthy objects do not rule out a fault" in json.dumps(lead.requests[2]["messages"])


def test_a_lead_that_insists_on_no_fault_has_no_diagnosis() -> None:
    lead = Script(text("Enough."), cluster_diagnosis(**NO_FAULT))
    row, runtime = investigate(lead=lead)
    assert not row["diagnosis_detail"] and not runtime.proposed and row["verdict"] == "unresolved"
    assert len(lead.requests) <= 6 and runtime.calls <= 10


@pytest.mark.parametrize("failed", ["failing", "starts_here", "explains"])
def test_one_failed_check_rules_out_support(failed: str) -> None:
    lead = Script(text("Enough."), cluster_diagnosis())
    verdict = checked(**{failed: "no"}, reason="The error stopped after startup.")
    row, _ = investigate(lead=lead, verifier=Script(read_required, verdict, read_required, verdict))
    assert row["verdict"] == "contradicted" and "The error stopped after startup" in row["outcome_reason"]
    # The lead hears why, so its second look has a direction.
    assert "The error stopped after startup" in json.dumps(lead.requests[-1]["messages"])


@pytest.mark.parametrize("reply", ["supported", '{"reason": "fine", "failing": "yes"}', "{}"])
def test_a_verifier_that_skips_a_check_supports_nothing(reply: str) -> None:
    row, _ = investigate(verifier=Script(read_required, text(reply)))
    assert row["verdict"] == "unresolved"


def test_the_verifier_must_read_what_was_read_about_the_named_object() -> None:
    row, _ = investigate(verifier=Script(tool("get_evidence", handle="ev-3"), checked()))
    assert row["verdict"] == "unresolved"
