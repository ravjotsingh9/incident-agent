"""Read-only Kubernetes and telemetry tools: arguments, Secrets, and sources that fail."""

from __future__ import annotations

import base64
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from incident_agent.tools.base import MutationRejected, ToolError
from incident_agent.tools.kubernetes.cache_probe import ping_cache
from incident_agent.tools.kubernetes.environment import KUBERNETES
from tests.tools.cluster import cluster_tools


class Cluster:
    """Records each command and answers with fixed output."""

    def __init__(self, stdout: str = "", stderr: str = "", code: int = 0, telemetry: Any = "ok") -> None:
        self.reply = (stdout, stderr, code)
        self.answer = telemetry
        self.commands: list[list[str]] = []
        self.asked: list[tuple[str, str, dict[str, Any]]] = []
        self.pinged: list[tuple[str, str]] = []
        self.pong: Any = "+PONG"
        self.tools = cluster_tools(self.command, self.telemetry, self.ping)

    def ping(self, pod: str, namespace: str) -> str:
        self.pinged.append((pod, namespace))
        if isinstance(self.pong, Exception):
            raise self.pong
        return self.pong

    def command(self, arguments: list[str]) -> "subprocess.CompletedProcess[str]":
        self.commands.append(arguments)
        stdout, stderr, code = self.reply
        return subprocess.CompletedProcess(arguments, code, stdout, stderr)

    def telemetry(self, server: str, tool: str, arguments: dict[str, Any]) -> str:
        self.asked.append((server, tool, arguments))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def run(self, name: str, /, **arguments: Any) -> Any:
        return self.tools.run({"name": name, "arguments": arguments})


VALID = {
    "list_resources": {"kinds": "Services, endpointslices", "namespace": "shop", "selector": "app=web"},
    "get_resource": {"kind": "deployments.apps", "name": "web", "namespace": "shop"},
    "describe_resource": {"kind": "pod", "name": "web-1", "namespace": "shop"},
    "get_events": {"namespace": "all", "warnings_only": True},
    "get_pod_logs": {"pod": "web-1", "namespace": "shop", "container": "app", "previous": True},
    "list_recent_changes": {"namespace": "shop"},
    "check_pods": {"namespace": "shop"},
    "check_cache_login": {"pod": "cache-1", "namespace": "shop"},
}


def test_every_cluster_command_only_reads() -> None:
    kubernetes = {name for name, source in KUBERNETES.sources.items() if source == "kubernetes"}
    assert set(VALID) == kubernetes
    cluster = Cluster(stdout='{"apiVersion": "v1", "kind": "Pod"}')
    for name, arguments in VALID.items():
        cluster.run(name, **arguments)
    assert [command[0] for command in cluster.commands] == ["get", "get", "get", "describe", "get", "logs", "get", "get"]
    assert cluster.commands[0] == ["get", "services,endpointslices", "--namespace=shop", "--output=wide", "--selector=app=web"]
    assert "--all-namespaces" in cluster.commands[4] and "--previous" in cluster.commands[5]


@pytest.mark.parametrize("bad", ["-o", "--raw=/api", "web; rm -rf /", "web $(id)", "a b", "pod/web", "web\n--raw", "x" * 300, "@file"])
def test_a_value_cannot_become_a_flag_or_a_command(bad: str) -> None:
    cluster = Cluster(stdout="{}")
    for name, arguments in VALID.items():
        for field, value in arguments.items():
            if isinstance(value, str) and not (field == "selector" and bad == "pod/web"):
                with pytest.raises(ToolError):
                    cluster.run(name, **{**arguments, field: bad})
    assert cluster.commands == [] and cluster.pinged == []


@pytest.mark.parametrize("name", ["delete_resource", "exec_kubectl_cmd_safely", "run_shell", "get_recent_changes", "_kubectl", "run"])
def test_a_tool_outside_the_list_is_refused(name: str) -> None:
    cluster = Cluster()
    with pytest.raises(MutationRejected):
        cluster.run(name, cmd="kubectl delete pod web")
    assert cluster.commands == [] and cluster.asked == []


def test_every_advertised_tool_is_defined_and_reads_a_known_source() -> None:
    names = [
        "list_resources", "get_resource", "describe_resource", "get_events", "list_recent_changes", "check_pods",
        "check_cache_login", "get_pod_logs", "query_metrics", "get_firing_alerts", "search_logs", "list_traced_services",
        "get_traces", "get_service_dependencies", "get_evidence",
    ]
    assert [row["function"]["name"] for row in KUBERNETES.schemas()] == names == [*KUBERNETES.sources, "get_evidence"]
    assert set(KUBERNETES.sources.values()) == {"kubernetes", "metrics", "logs", "traces"}
    assert [row["function"]["name"] for row in KUBERNETES.schemas(verifier=True)] == ["get_evidence"]


def test_secret_values_are_replaced_by_comparable_fingerprints() -> None:
    encoded = base64.b64encode(b"hunter2-password").decode()
    secret = {
        "kind": "Secret",
        "metadata": {
            "name": "db",
            "managedFields": [{"manager": "x"}],
            "annotations": {"kubectl.kubernetes.io/last-applied-configuration": json.dumps({"data": {"a": encoded}}), "team": "shop"},
        },
        "data": {"a": encoded, "b": encoded, "c": base64.b64encode(b"other").decode()},
        "stringData": {"d": "hunter2-password"},
    }
    result = Cluster(stdout=json.dumps(secret)).run("get_resource", kind="secret", name="db", namespace="shop")
    shown = json.dumps(result)
    assert "hunter2" not in shown and encoded not in shown
    data = result["object"]["data"]
    assert data["a"] == data["b"] == result["object"]["stringData"]["d"] != data["c"]
    assert data["a"]["length"] == 16 and result["object"]["metadata"]["annotations"] == {"team": "shop"}
    again = Cluster(stdout=json.dumps(secret)).run("get_resource", kind="secret", name="db", namespace="shop")
    assert again["object"]["data"]["a"]["fingerprint"] != data["a"]["fingerprint"]


def test_kubernetes_failures_are_told_apart() -> None:
    call = {"kind": "pod", "name": "web", "namespace": "shop"}
    assert Cluster(stderr='pods "web" not found', code=1).run("get_resource", **call)["not_found"] is True
    assert Cluster(stderr="The connection to the server was refused", code=1).run("get_resource", **call)["degraded"] is True
    unknown = Cluster(stderr='the server doesn\'t have a resource type "gremlins"', code=1).run("list_resources", kinds="gremlins")
    assert "gremlins" in unknown["error"] and "degraded" not in unknown
    assert Cluster(stdout="not json").run("get_resource", **call)["degraded"] is True
    partial = Cluster(stdout="NAME\nweb", stderr="forbidden", code=1).run("list_resources", kinds="pods", namespace="shop")
    assert "web" in partial["text"] and "forbidden" in partial["note"]


def test_a_command_that_hangs_is_degraded() -> None:
    def hang(arguments: list[str]) -> Any:
        raise subprocess.TimeoutExpired(arguments, 30)

    tools = cluster_tools(hang, lambda *_: "")
    assert tools.run({"name": "list_resources", "arguments": {"kinds": "pods"}})["degraded"] is True


def test_logs_and_events_show_the_newest_first_and_long_text_is_cut() -> None:
    logs = Cluster(stdout="old\nmiddle\nnew\n").run("get_pod_logs", pod="web", namespace="shop")
    assert logs["text"] == "new\nmiddle\nold"
    events = Cluster(stdout="LAST    TYPE\n1m      old\n2s      new\n").run("get_events", namespace="shop")
    assert events["text"].splitlines() == ["LAST  TYPE", "2s  new", "1m  old"]
    many = "\n".join(letter * 9000 for letter in "abcdef")
    assert "Only the first" in Cluster(stdout=many).run("get_pod_logs", pod="web", namespace="shop")["cut"]


def test_telemetry_calls_and_their_failures() -> None:
    cluster = Cluster(telemetry="[2026] error")
    assert cluster.run("search_logs", query="{}", minutes=9999).items() >= {"source": "logs", "text": "[2026] error"}.items()
    assert cluster.asked == [("log-server", "search", {"query": "{}", "minutes": 180})]
    with pytest.raises(ToolError):
        cluster.run("search_logs", query="{}", minutes="soon")
    assert Cluster(telemetry=ConnectionError("down")).run("query_metrics", query="up")["degraded"] is True
    assert Cluster(telemetry="server error 503").run("query_metrics", query="up")["degraded"] is True
    rejected = Cluster(telemetry="server error 400 Client Error").run("query_metrics", query="up{")
    assert "query rejected" in rejected["error"] and "degraded" not in rejected


def test_log_lines_keep_the_pod_and_count_repeats() -> None:
    labels = "app=web, filename=/var/log/web/0.log, namespace=shop, pod=web-1, stream=stderr"
    lines = [f"[2026-01-01 10:00:0{n}] [{labels}] \x1b[31mfailed\x1b[0m after {n} ms" for n in (3, 2, 1)]
    other = "[2026-01-01 10:00:00] [app=db, pod=db-0] failed after 9 ms"
    text = Cluster(telemetry="\n".join([*lines, other, "no labels"])).run("search_logs", query="{}")["text"]
    assert [line.split(" s ago")[0].rsplit(" ", 1)[0] if " s ago" in line else line for line in text.splitlines()] == [
        "[2026-01-01 10:00:03] [pod=web-1] failed after 3 ms (x3, last seen", "[2026-01-01 10:00:00] [pod=db-0] failed after 9 ms (last seen", "no labels",
    ]


def test_a_changed_secret_names_the_workloads_that_use_it() -> None:
    env = [{"name": "PASSWORD", "valueFrom": {"secretKeyRef": {"name": "db", "key": "password"}}}]
    pod = {"containers": [{"name": "web", "env": env}], "volumes": [{"name": "v", "configMap": {"name": "settings"}}]}
    listed = [
        {"kind": "Deployment", "metadata": {"name": "web"}, "spec": {"template": {"spec": pod}}},
        {"kind": "Secret", "metadata": {"name": "db"}},
        {"kind": "ConfigMap", "metadata": {"name": "settings"}},
        {"kind": "Secret", "metadata": {"name": "unused"}},
    ]
    result = Cluster(stdout=json.dumps({"items": listed})).run("list_recent_changes", namespace="shop")
    assert {row["name"]: row.get("used_by") for row in result["changes"]} == {
        "web": None, "db": ["Deployment/web"], "settings": ["Deployment/web"], "unused": None,
    }


def test_recent_changes_show_edits_first_and_no_content() -> None:
    def item(kind: str, name: str, created: str, *edits: dict[str, Any], **extra: Any) -> dict[str, Any]:
        return {"kind": kind, "metadata": {"name": name, "creationTimestamp": created, "managedFields": list(edits)}, **extra}

    listed = [
        item("Service", "web", "2026-01-01T10:00:00Z"),
        item("Deployment", "web", "2026-01-01T09:00:00Z", {"time": "2026-01-01T12:00:00Z"}),
        item("Deployment", "idle", "2026-01-01T09:00:00Z", {"time": "2026-01-01T13:00:00Z", "subresource": "status"}),
        item("Secret", "db", "2026-01-01T11:00:00Z", data={"password": "aHVudGVyMg=="}),
    ]
    result = Cluster(stdout=json.dumps({"items": listed})).run("list_recent_changes", namespace="shop")
    assert [(row["kind"], row["name"]) for row in result["changes"]] == [
        ("Deployment", "web"), ("Secret", "db"), ("Service", "web"), ("Deployment", "idle"),
    ]
    assert result["changes"][0]["created"] < result["changes"][0]["changed"] and "aHVudGVyMg" not in json.dumps(result)
    many = [item("ConfigMap", f"c{n}", "2026-01-01T10:00:00Z") for n in range(50)]
    cut = Cluster(stdout=json.dumps({"items": many})).run("list_recent_changes", namespace="shop")
    assert len(cut["changes"]) == 30 and cut["total"] == 50


def test_one_loud_pod_does_not_hide_the_others() -> None:
    words = "alpha beta gamma delta epsilon zeta eta theta iota kappa".split()
    loud = [f"[2026-01-01 10:00:01] [pod=loud-1] {word} failed" for word in words]
    quiet = "[2026-01-01 10:00:00] [pod=quiet-1] password refused"
    text = Cluster(telemetry="\n".join([*loud, quiet])).run("search_logs", query="{}")["text"]
    assert "password refused" in text and "epsilon" in text and "theta" not in text and "loud-1 (4)" in text
    # A search that finds one pod keeps every line.
    assert "kappa" in Cluster(telemetry="\n".join(loud)).run("search_logs", query="{}")["text"]


def test_repeats_differ_only_in_numbers_and_identifiers() -> None:
    logs = "\n".join(["2026-01-01T10:00:01.5Z order ORD-3F2A99B1C0DE done", "2026-01-01T10:00:02.5Z order ORD-77AA01B2C3D4 done",
                      "2026-01-01T10:00:03.5Z order unreachable"])
    lines = Cluster(stdout=logs).run("get_pod_logs", pod="web", namespace="shop")["text"].splitlines()
    assert len(lines) == 2 and "unreachable" in lines[0] and "x2, last seen" in lines[1]


def _pod(name: str, owner: str, container: dict[str, Any], status: dict[str, Any], phase: str = "Running") -> dict[str, Any]:
    return {
        "kind": "Pod", "metadata": {"name": name, "ownerReferences": [{"kind": "ReplicaSet", "name": owner, "controller": True}]},
        "spec": {"containers": [{"name": "app", **container}]}, "status": {"phase": phase, "containerStatuses": [{"name": "app", **status}]},
    }


def _pod_check(*items: dict[str, Any]) -> dict[str, Any]:
    template = {"spec": {"containers": [{"name": "app", "image": "a:1", "resources": {}}]}}
    owner = {"kind": "ReplicaSet", "metadata": {"name": "web"}, "spec": {"template": template}}
    return Cluster(stdout=json.dumps({"items": [owner, *items]})).run("check_pods", namespace="shop")


READY = {"ready": True, "restartCount": 0, "state": {"running": {"startedAt": "2026-01-01T10:00:00Z"}}}


def test_a_healthy_pod_that_matches_its_definition_is_no_finding() -> None:
    result = _pod_check(_pod("web-1", "web", {"image": "a:1"}, READY))
    assert result["pods_checked"] == 1 and result["findings"] == [] and result["meaning"] == {}


def test_a_pod_that_was_changed_when_it_was_created_is_found() -> None:
    limits = {"limits": {"cpu": "1m"}}
    [row] = _pod_check(_pod("web-1", "web", {"image": "a:1", "resources": limits}, READY))["findings"]
    assert row["differs_from_template"] == [{"container": "app", "field": "resources", "pod": limits, "template": {}}]


@pytest.mark.parametrize("edited, stale", [("2026-01-01T09:59:00Z", False), ("2026-01-01T10:01:00Z", True)])
def test_a_container_that_started_before_an_edit_is_found_without_the_value(edited: str, stale: bool) -> None:
    env = [{"name": "TOKEN", "valueFrom": {"secretKeyRef": {"name": "login", "key": "token"}}}]
    template = {"spec": {"containers": [{"name": "app", "env": env}]}}
    owner = {"kind": "ReplicaSet", "metadata": {"name": "api"}, "spec": {"template": template}}
    secret = {
        "kind": "Secret", "data": {"token": "c2VjcmV0"},
        "metadata": {"name": "login", "creationTimestamp": "2026-01-01T09:00:00Z", "managedFields": [{"time": edited}]},
    }
    result = _pod_check(owner, secret, _pod("api-1", "api", {"env": env}, READY))
    assert "c2VjcmV0" not in json.dumps(result)
    assert [row["older_than"][0]["object"] for row in result["findings"]] == (["Secret/login"] if stale else [])


def test_the_state_of_a_container_that_is_not_ready_is_shown() -> None:
    ended = {"ready": False, "restartCount": 0, "state": {"terminated": {"reason": "Completed", "exitCode": 0}}}
    [row] = _pod_check(_pod("web-1", "web", {"image": "a:1"}, ended))["findings"]
    assert row["containers"][0]["state"] == "terminated, Completed, exit code 0"
    assert _pod_check(_pod("web-1", "web", {"image": "a:1"}, ended, "Succeeded"))["findings"] == []


def test_logs_of_an_earlier_container_that_is_gone_are_not_an_answer() -> None:
    result = Cluster(stdout="unable to retrieve container logs for containerd://1").run("get_pod_logs", pod="web", namespace="shop", previous=True)
    assert result["not_found"] and "text" not in result


@pytest.mark.parametrize(("reply", "demanded"), [("-NOAUTH Authentication required.", True), ("+PONG", False), ("-LOADING", None), ("", None)])
def test_a_cache_says_whether_it_demands_a_password(reply: str, demanded: Any) -> None:
    cluster = Cluster()
    cluster.pong = reply
    result = cluster.run("check_cache_login", pod="cache-1", namespace="shop")
    assert result.get("password_demanded") is demanded and result["reply"] == (reply or "no reply")
    assert cluster.pinged == [("cache-1", "shop")]


TOKEN_VOLUME = {"name": "kube-api-access-x", "projected": {"sources": [{"configMap": {"name": "kube-root-ca.crt"}}]}}


@pytest.mark.parametrize(("spec", "defined"), [
    ({"containers": [{"ports": [{"containerPort": 6379}]}], "volumes": [TOKEN_VOLUME]}, False),
    ({"containers": [{"args": ["--requirepass", "hunter2"]}]}, True),
    ({"containers": [{"env": [{"name": "VALKEY_PASSWORD", "value": "hunter2"}]}]}, True),
    ({"containers": [{"envFrom": [{"secretRef": {"name": "cache"}}]}]}, True),
    ({"containers": [{}], "volumes": [{"name": "settings", "configMap": {"name": "cache"}}]}, True),
])
def test_the_side_that_changed_is_named(spec: dict[str, Any], defined: bool) -> None:
    cluster = Cluster(stdout=json.dumps({"spec": spec}))
    cluster.pong = "-NOAUTH Authentication required."
    result = cluster.run("check_cache_login", pod="cache-1", namespace="shop")
    assert result["definition_can_set_password"] is defined and "hunter2" not in json.dumps(result)
    assert ("the object that changed" in result["which_side"]) is not defined
    assert cluster.commands == [["get", "pod", "cache-1", "--namespace=shop", "--output=json"]]


def test_a_request_that_kubernetes_copied_from_the_limit_is_no_difference() -> None:
    def found(pod: dict[str, Any], template: dict[str, Any]) -> list[Any]:
        items = [
            {"kind": "Pod", "metadata": {"name": "web-1", "ownerReferences": [{"kind": "ReplicaSet", "name": "web", "controller": True}]},
             "spec": {"containers": [{"name": "web", "resources": pod}]}},
            {"kind": "ReplicaSet", "metadata": {"name": "web"}, "spec": {"template": {"spec": {"containers": [{"name": "web", "resources": template}]}}}},
        ]
        return Cluster(stdout=json.dumps({"items": items})).run("check_pods", namespace="shop")["findings"]

    limit = {"limits": {"memory": "20Mi"}}
    assert found({**limit, "requests": {"memory": "20Mi"}}, limit) == []
    assert found({"limits": {"memory": "16Mi"}, "requests": {"memory": "16Mi"}}, limit)
    assert found({**limit, "requests": {"memory": "20Mi"}}, {})


@pytest.mark.parametrize("first", ["+PONG", ConnectionError("forbidden")])
def test_an_investigation_opens_one_connection_even_when_it_fails(first: Any) -> None:
    cluster = Cluster()
    cluster.pong = first
    cluster.run("check_cache_login", pod="cache-1", namespace="shop")
    assert "is used" in cluster.run("check_cache_login", pod="cache-2", namespace="shop")["error"]
    assert cluster.pinged == [("cache-1", "shop")]


KUBECTL = """#!{python}
import json, pathlib, socket, sys
server = socket.create_server(("127.0.0.1", 0))
print(f"Forwarding from 127.0.0.1:{{server.getsockname()[1]}} -> 6379", flush=True)
client, _ = server.accept()
client.settimeout(5)
got = client.recv(1000)
client.sendall(b"-NOAUTH Authentication")
client.sendall(b" required.\\r\\n")
while more := client.recv(1000):
    got += more
pathlib.Path({log!r}).write_text(json.dumps([sys.argv[1:], got.decode()]))
"""


def _fake_kubectl(folder: Path, script: str, monkeypatch: pytest.MonkeyPatch) -> None:
    (folder / "kubectl").write_text(script)
    (folder / "kubectl").chmod(0o755)
    monkeypatch.setenv("PATH", str(folder))


def test_the_connection_sends_only_a_ping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "log"
    _fake_kubectl(tmp_path, KUBECTL.format(python=sys.executable, log=str(log)), monkeypatch)
    # Let the stand-in finish its record before it is ended.
    kill = subprocess.Popen.kill

    def late(process: "subprocess.Popen[str]") -> None:
        process.wait(5)
        kill(process)

    monkeypatch.setattr(subprocess.Popen, "kill", late)
    assert ping_cache("cache-1", "shop") == "-NOAUTH Authentication required."
    arguments, sent = json.loads(log.read_text())
    assert arguments == ["port-forward", "--address=127.0.0.1", "--namespace=shop", "pod/cache-1", ":6379"]
    assert sent == "PING\r\n"


def test_a_refused_connection_is_a_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_kubectl(tmp_path, "#!/bin/sh\necho 'error: pods is forbidden'\nexit 1\n", monkeypatch)
    with pytest.raises(ConnectionError, match="forbidden"):
        ping_cache("cache-1", "shop")


def _version(kind: str, owner: str, number: int, spec: dict[str, Any], created: str = "2026-01-01T00:00:00Z") -> dict[str, Any]:
    template = {"template": {"metadata": {"labels": {"pod-template-hash": str(number)}}, "spec": spec}}
    metadata = {"name": f"web-{number}", "creationTimestamp": created, "ownerReferences": [{"kind": owner, "name": "web", "controller": True}]}
    if kind == "ReplicaSet":
        return {"kind": kind, "metadata": {**metadata, "annotations": {"deployment.kubernetes.io/revision": str(number)}}, "spec": template}
    return {"kind": kind, "metadata": metadata, "revision": number, "data": {"spec": template}}


def _rollouts(*items: dict[str, Any]) -> list[dict[str, Any]]:
    return Cluster(stdout=json.dumps({"items": items})).run("check_pods", namespace="shop")["last_rollouts"]


OLD = {"containers": [{"name": "web", "image": "web:1", "env": [{"name": "A", "value": "1"}, {"name": "B", "value": "2"}]}]}
NEW = {"containers": [{"name": "web", "image": "web:2", "env": [{"name": "A", "value": "1"}, {"name": "B", "value": "3"}]}], "nodeSelector": {"disk": "ssd"}}


@pytest.mark.parametrize(("kind", "owner"), [("ReplicaSet", "Deployment"), ("ControllerRevision", "StatefulSet")])
def test_the_last_rollout_shows_only_what_it_changed(kind: str, owner: str) -> None:
    # Version 10 is newer than version 9, and version 1 no longer matters.
    [row] = _rollouts(_version(kind, owner, 10, NEW), _version(kind, owner, 1, {}), _version(kind, owner, 9, OLD))
    assert row["workload"] == f"{owner}/web"
    assert row["changes"] == [
        {"field": "containers[web].env", "before": [{"name": "B", "value": "2"}], "after": [{"name": "B", "value": "3"}]},
        {"field": "containers[web].image", "before": "web:1", "after": "web:2"},
        {"field": "nodeSelector", "before": None, "after": {"disk": "ssd"}},
    ]


def test_a_first_version_and_a_plain_restart_are_no_change() -> None:
    assert _rollouts(_version("ReplicaSet", "Deployment", 1, OLD)) == []
    assert _rollouts(_version("ReplicaSet", "Deployment", 1, OLD), _version("ReplicaSet", "Deployment", 2, OLD)) == []


def test_a_large_change_is_cut() -> None:
    [row] = _rollouts(
        _version("ReplicaSet", "Deployment", 1, OLD),
        _version("ReplicaSet", "Deployment", 2, {**OLD, "note": "x" * 5000, **{f"k{number}": number for number in range(20)}}),
    )
    assert len(json.dumps(row)) < 3000 and row["changes_left_out"] == 9
