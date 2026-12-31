"""Only an answer that shows the object itself proves that it was read in a namespace."""

from __future__ import annotations

from typing import Any

import pytest

from incident_agent.tools.kubernetes.objects import namespaces_read


def row(tool: str, payload: Any, **arguments: Any) -> dict[str, Any]:
    return {"tool_name": tool, "args": {"namespace": "production", **arguments}, "payload": payload}


def listed(*names: str, kinds: str = "deployments", **arguments: Any) -> dict[str, Any]:
    return row("list_resources", {"text": "\n".join(["NAME  READY", *(f"{name}  1/1" for name in names)])}, kinds=kinds, **arguments)


def got(name: str = "web", kind: str = "Deployment", version: str = "apps/v1", namespace: str = "production") -> dict[str, Any]:
    found = {"kind": kind, "apiVersion": version, "metadata": {"name": name, "namespace": namespace}}
    return row("get_resource", {"object": found}, kind="deployment", name="web")


def described(text: str, **arguments: Any) -> dict[str, Any]:
    return row("describe_resource", {"text": text}, **{"kind": "deployment", "name": "web", **arguments})


SHOWN = [
    listed("web"),
    listed("api", "web", "web-api"),
    listed("web", kinds="deployment"),
    listed("web", kinds="deploy"),
    listed("service/web", "deployment.apps/web", kinds="deployments,services"),
    row("list_resources", {"text": "NAME  TYPE\nservice/x  ClusterIP\n\nNAME  READY\ndeployment.apps/web  1/1"}, kinds="services,deployments"),
    got(),
    described("Name:                   web\nNamespace:              production\nLabels: app=web"),
]
NOT_SHOWN = {
    "the start of another word": listed("webhook-1", kinds="pods"),
    "the start of another object": listed("web-api"),
    "the end of another object": listed("my-web"),
    "both with a kind": listed("deployment.apps/web-api", "deployment.apps/my-web", kinds="deployments,services"),
    "another kind in the row": listed("service/web", kinds="deployments,services"),
    "another kind in the call": listed("web", kinds="services"),
    "a row that can be one of two kinds": listed("web", kinds="deployments,services"),
    "the kind of another API group": listed("deployment.example.com/web", kinds="deployments,services"),
    "a list across namespaces": listed("web", namespace="all"),
    "a list with the namespace in front": row("list_resources", {"text": "NAMESPACE  NAME\nproduction  web"}, kinds="deployments", namespace="all"),
    "no namespace": listed("web", namespace=""),
    "an empty list": row("list_resources", {"text": "No resources found in production namespace."}, kinds="deployments"),
    "a table of events": row("list_resources", {"text": "LAST SEEN  TYPE  OBJECT\nweb  Warning  deployment/web"}, kinds="deployments"),
    **{
        f"a cell with the line separator {ord(mark):#06x}": row(
            "list_resources", {"text": f"NAME  READY  IMAGES\napi  1/1  x{mark}NAME{mark}deployment.apps/web{mark}web"}, kinds="deployments"
        )
        for mark in "\u2028\u2029\x85\x0b\x0c\x1c\x1d\x1e\r"
    },
    "an event message with a line separator": row(
        "list_resources", {"text": "LAST SEEN  TYPE  MESSAGE\n1m  Warning  x\u2028NAME\u2028deployment.apps/web"}, kinds="events"
    ),
    "a search without a result": row("search_logs", {"text": "Nothing found."}, name="web"),
    "a log of another pod": row("get_pod_logs", {"text": "NAME\ndeployment.apps/web\nGET http://website/"}, pod="api-1"),
    "an event": row("get_events", {"text": "NAME\ndeployment.apps/web  failed"}),
    "a get of nothing": row("get_resource", {"not_found": True, "error": 'deployments "web" not found'}, kind="deployment", name="web"),
    "an error": row("get_resource", {"error": "deployment/web is forbidden"}, kind="deployment", name="web"),
    "an outage": row("get_resource", {"degraded": True}, kind="deployment", name="web"),
    "a get without an object": row("get_resource", {"object": {"items": []}}, kind="deployment", name="web"),
    "a get of another object": got("web-api"),
    "a get of another kind": got(kind="Service", version="v1"),
    "a get of another API group": got(version="example.com/v1"),
    "a get from another namespace": got(namespace="staging"),
    "a describe of a longer name": described("Name:  web-api\nNamespace:  production"),
    "a describe from another namespace": described("Name:  web\nNamespace:  staging"),
    "a describe with the name further down": described("Error\nName:  web\nNamespace:  production"),
    "a describe of another kind": described("Name:  web\nNamespace:  production", kind="service"),
    "no arguments": {"tool_name": "list_resources", "args": None, "payload": {"text": "NAME\nweb"}},
    "no answer": row("list_resources", None, kinds="deployments"),
}


@pytest.mark.parametrize("evidence", SHOWN)
def test_an_answer_that_shows_the_object_counts(evidence: dict[str, Any]) -> None:
    assert namespaces_read("deployment/web", [evidence]) == {"production"}


@pytest.mark.parametrize("evidence", NOT_SHOWN.values(), ids=NOT_SHOWN)
def test_an_answer_that_does_not_show_the_object_counts_for_nothing(evidence: dict[str, Any]) -> None:
    assert namespaces_read("deployment/web", [evidence]) == set()


@pytest.mark.parametrize("service", ["web", "deployment/", "/web", "/", "", "production/deployment/web", "deployment/web in production"])
def test_a_name_that_is_not_one_kind_and_name_matches_nothing(service: str) -> None:
    assert namespaces_read(service, SHOWN) == set()


@pytest.mark.parametrize(("kinds", "kind"), [
    ("networkpolicies", "networkpolicy"), ("ingresses", "ingress"), ("statefulsets.apps", "sts"), ("ingresses.networking.k8s.io", "ing"), ("ds", "daemonset"),
])
def test_the_spellings_of_a_kind_are_equal(kinds: str, kind: str) -> None:
    assert namespaces_read(f"{kind}/web", [listed("web", kinds=kinds)]) == {"production"}
