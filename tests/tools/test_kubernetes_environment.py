"""After a diagnosis names an object, the code reads that object and what it depends on."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from incident_agent.investigation.investigation import InvestigationRuntime
from incident_agent.storage.store import MemoryStore
from incident_agent.tools.evidence import read_evidence
from incident_agent.tools.kubernetes.environment import KUBERNETES, _cache_pod, _failing_pods, _follow_up, _related, _survey
from tests.helpers import Script, text
from tests.tools.cluster import checked, cluster_diagnosis, cluster_models, read_required

GIVEN_FAULT = replace(KUBERNETES, fault_is_given=True)
TASK = {"id": "t", "service": "Shop", "namespaces": ["shop"], "prompt": "Shop fails."}
WORKLOADS = "NAME  READY\ndeployment.apps/cart  0/1\ndeployment.apps/cart-cache  1/1\ndeployment.apps/web  1/1\nstatefulset.apps/db  1/1"
PODS = "NAME  READY\ncart-5556fb494c-jrx95  0/1\ncart-cache-859985f49d-f67l8  1/1\nweb-68745cb99c-pd4wd  1/1\ndb-0  1/1"
SURVEY = [{"id": "ev-2", "tool_name": "list_resources", "args": {"namespace": "shop"}, "payload": {"text": WORKLOADS}}]


class Tools:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.store: Any = None

    def run(self, call: dict[str, Any]) -> Any:
        name, arguments = call["name"], call["arguments"]
        if name == "get_evidence":
            return read_evidence(self.store, "i", **arguments)
        self.calls.append((name, str(arguments.get("selector") or arguments.get("name") or arguments.get("pod") or arguments.get("kinds") or "")))
        if name == "list_resources":
            return {"text": PODS if arguments["kinds"] == "pods" else WORKLOADS}
        if name == "list_recent_changes":
            return {"changes": [{"kind": "ConfigMap", "name": "settings"}, {"kind": "StatefulSet", "name": "db"}]}
        if name == "get_resource" and arguments["kind"] == "service":
            return {"object": {"spec": {"selector": {"app": "cart", "tier": "x"}}}}
        if name == "get_resource":
            return {"object": {"env": [{"value": "db:5432"}] if arguments["name"] == "cart" else []}}
        return {"text": "nothing"}

    def __call__(self, name: str, /, **arguments: Any) -> Any:
        return self.run({"name": name, "arguments": arguments})


def read(service: str, diagnosis: str, evidence: Any = SURVEY) -> list[tuple[str, str]]:
    tools = Tools()
    _follow_up(tools, TASK, {"service": service, "symptom": "requests fail", "diagnosis": diagnosis}, evidence)
    return tools.calls


def test_the_dependency_that_a_victim_names_is_read() -> None:
    calls = read("deployment/cart", "The cart cannot connect to its cache.")
    assert calls[0] == ("list_resources", "pods")
    assert ("get_resource", "cart-cache") in calls and ("get_pod_logs", "cart-cache-859985f49d-f67l8") in calls
    # Named only in the definition of the cart.
    assert ("get_pod_logs", "db-0") in calls and not any("web" in name for _, name in calls)


@pytest.mark.parametrize("service", ["deployment/cart", "cart", "pod/cart-5556fb494c-jrx95", "service/cart"])
def test_every_way_to_name_a_workload_reaches_its_pod(service: str) -> None:
    calls = read(service, "It crashes.")
    assert ("get_pod_logs", "cart-5556fb494c-jrx95") in calls and ("get_resource", "cart") in calls


def test_an_object_that_is_no_workload_is_read_with_the_workload_it_affects() -> None:
    calls = read("networkpolicy/deny-web", "The policy deny-web blocks web.")
    assert ("get_resource", "deny-web") in calls and ("get_pod_logs", "web-68745cb99c-pd4wd") in calls


@pytest.mark.parametrize("service", ["search to rate path", "topic/orders fulfillment", "x y/z?", "/", "deployment/"])
def test_a_name_that_is_no_object_is_harmless(service: str) -> None:
    assert read(service, "Unclear.")[0] == ("list_resources", "pods")


def test_a_dependency_comes_before_a_word_that_only_looks_like_a_name() -> None:
    workloads = {name: "deployment" for name in ("a-provider", "image-provider", "kafka", "web")}
    assert _related("web", workloads, "the web image is wrong", '"kafka:9092"') == ["kafka", "web", "image-provider"]


def test_dependencies_come_before_the_callers_that_suffer() -> None:
    workloads = {name: "deployment" for name in ("checkout", "flags", "frontend", "cart-cache", "cart")}
    found = _related("cart", workloads, "frontend and checkout cannot reach cart", '"cart-cache:6379" "flags:1"')
    assert found[:2] == ["flags", "cart-cache"] and set(found[2:4]) == {"checkout", "frontend"}


def test_pods_that_fail_or_restart_are_found() -> None:
    table = (
        "NAME  READY  STATUS  RESTARTS  AGE\nok-1  1/1  Running  0  9m\nloop-1  0/1  CrashLoopBackOff  4 (7s ago)  9m\n"
        "back-1  1/1  Running  1 (5s ago)  9m\nwait-1  0/1  Pending  0  9m\ndone-1  0/1  Completed  0  9m"
    )
    assert _failing_pods(table) == [("loop-1", True), ("back-1", True), ("wait-1", False)]


def test_the_follow_up_reads_the_namespace_that_the_diagnosis_gives() -> None:
    tools = Tools()
    seen: list[Any] = []

    def look(name: str, /, **arguments: Any) -> dict[str, Any]:
        seen.append(arguments.get("namespace"))
        return tools(name, **arguments)

    detail = {"service": "deployment/cart", "namespace": "db", "symptom": "s", "diagnosis": "d", "evidence": []}
    _follow_up(look, {**TASK, "namespaces": ["shop", "db"]}, detail, [])
    assert set(seen) - {None} == {"db"}


def test_nothing_is_read_twice() -> None:
    known = [*SURVEY, {"id": "ev-3", "tool_name": "get_resource", "args": {"name": "cart"}, "payload": {"object": {}}}]
    assert ("get_resource", "cart") not in read("deployment/cart", "It crashes.", known)


def test_the_lead_can_correct_itself_before_the_verifier() -> None:
    lead = Script(
        text("Enough."), cluster_diagnosis(service="deployment/cart", diagnosis="The cart cannot connect to its cache (ev-3)."),
        text("Seen."), cluster_diagnosis(service="deployment/cart-cache", diagnosis="The cache refuses every login (ev-3)."),
    )
    verifier = Script(read_required, checked())
    store, tools = MemoryStore(), Tools()
    tools.store = store
    runtime = InvestigationRuntime(
        TASK, llm=cluster_models(lead=lead, verifier=verifier), store=store, investigation_id="i", replay=False,
        environment=GIVEN_FAULT,
    )
    runtime.tools = tools
    runtime.run()
    row = store.get_investigation("i")
    assert row["diagnosis_detail"]["service"] == "deployment/cart-cache" and row["verdict"] == "supported"
    assert "Does it start at this object" in json.dumps(lead.requests[-1]["messages"])
    # The verifier is told to read what was read about the object that is finally named.
    pack = json.loads(verifier.requests[0]["messages"][1]["content"])
    assert set(runtime.followed["deployment/cart-cache"]) <= set(pack["must_read"])


def test_the_logs_of_changed_workloads_are_read_first() -> None:
    tools = Tools()
    _survey(tools, TASK, "Shop")
    assert ("get_pod_logs", "db-0") in tools.calls


def test_the_pods_that_a_service_selects_are_listed() -> None:
    assert ("list_resources", "app=cart,tier=x") in read("service/cart", "The service has a wrong selector.")


def test_doubt_about_an_object_does_not_end_in_no_object() -> None:
    nothing = cluster_diagnosis(service="none", symptom="none", diagnosis="Nothing is at fault (ev-3).")
    lead = Script(text("Enough."), cluster_diagnosis(service="deployment/cart"), text("Seen."), nothing)
    store, tools = MemoryStore(), Tools()
    tools.store = store
    runtime = InvestigationRuntime(
        TASK, llm=cluster_models(lead=lead), store=store, investigation_id="i", replay=False, environment=GIVEN_FAULT,
    )
    runtime.tools = tools
    runtime.run()
    assert store.get_investigation("i")["diagnosis_detail"]["service"] == "deployment/cart"


class Answers(Tools):
    def __init__(self, answers: dict[str, Any]) -> None:
        super().__init__()
        self.answers = answers

    def run(self, call: dict[str, Any]) -> Any:
        result = super().run(call)
        kinds = str(call["arguments"].get("kinds") or "")
        return self.answers.get(call["name"], {"text": self.answers["webhooks"]} if "webhook" in kinds and "webhooks" in self.answers else result)


@pytest.mark.parametrize("finding, expected", [({"differs_from_template": []}, True), ({"containers": []}, False)])
def test_webhooks_are_read_only_when_a_pod_differs_from_its_definition(finding: dict[str, Any], expected: bool) -> None:
    listed = "NAME  WEBHOOKS\nmutatingwebhookconfiguration.admissionregistration.k8s.io/defaults  1"
    tools = Answers({"check_pods": {"findings": [{"pod": "web-1", **finding}]}, "webhooks": listed})
    _survey(tools, TASK, "Shop")
    assert (("get_resource", "defaults") in tools.calls) is expected


@pytest.mark.parametrize("line, expected", [("dial tcp: lookup db: no such host", True), ("connection refused", False)])
def test_the_name_service_is_read_only_when_names_fail(line: str, expected: bool) -> None:
    tools = Answers({"search_logs": {"text": line}})
    _survey(tools, TASK, "Shop")
    assert (("get_resource", "coredns") in tools.calls) is expected


CACHE_PODS = "NAME  READY  STATUS  RESTARTS  AGE  IP  NODE\ncart-1  1/1  Running  0  9m  10.0.0.12  n\nfirst-1  1/1  Running  0  9m  10.0.0.1  n\nstore-1  1/1  Running  0  9m  10.0.0.2  n"
CACHE_ENDPOINTS = (
    "NAME  ADDRESSTYPE  PORTS  ENDPOINTS  AGE\nendpointslice.discovery.k8s.io/cart-aaaaa  IPv4  8080  10.0.0.12  9m\n"
    "endpointslice.discovery.k8s.io/first-cache-bbbbb  IPv4  6379  10.0.0.1  9m\n"
    "endpointslice.discovery.k8s.io/cart-cache-ccccc  IPv4  9121,6379  10.0.0.2,10.0.0.3  9m"
)


def test_the_cache_that_the_errors_name_is_chosen() -> None:
    assert _cache_pod(CACHE_ENDPOINTS, CACHE_PODS, "redis at cart-cache:6379 failed") == "store-1"
    assert _cache_pod(CACHE_ENDPOINTS, CACHE_PODS, "redis failed") == "first-1"
    assert _cache_pod("NAME\nendpointslice.discovery.k8s.io/web-aaaaa  IPv4  80  10.0.0.1  9m", CACHE_PODS, "redis") == ""


@pytest.mark.parametrize(("error", "asked"), [("Wasn't able to connect to redis", True), ("payment was refused", False)])
def test_a_cache_is_asked_only_when_an_error_names_one(error: str, asked: bool) -> None:
    calls = []

    def look(name: str, /, **arguments: Any) -> dict[str, Any]:
        calls.append((name, arguments.get("pod")))
        if name == "list_resources":
            return {"text": {"pods": CACHE_PODS}.get(arguments["kinds"], CACHE_ENDPOINTS if "endpointslices" in arguments["kinds"] else "")}
        return {"text": error if name == "search_logs" else ""}

    _survey(look, TASK, "Shop")
    assert (("check_cache_login", "first-1") in calls) is asked
