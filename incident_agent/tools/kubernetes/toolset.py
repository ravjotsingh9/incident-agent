"""Read-only tools for one Kubernetes cluster.

A cluster command is a fixed argument list whose verb is get, describe, or logs. No shell runs,
and no value can become a flag. One tool goes further: check_cache_login opens one connection to
one cache in an investigation and sends a fixed PING, which changes nothing.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from incident_agent.tools.base import ToolContext, ToolError, Toolset, degraded, reader_tools, tool_schema
from incident_agent.tools.kubernetes.cache_probe import CACHE_DEFINED, CACHE_REPLIES, Ping, ping_cache
from incident_agent.tools.kubernetes.private import Hider, as_description, can_describe
from incident_agent.tools.text import as_text, log_lines, newest_first, read_time

KUBECTL_SECONDS = 30.0
LOG_LINES = 200
MAX_CHANGES = 30
# What people and deployments edit. Pods, replica sets, and endpoints only follow from these.
CHANGED_KINDS = (
    "deployments,statefulsets,daemonsets,jobs,cronjobs,services,ingresses,networkpolicies,configmaps,secrets,"
    "serviceaccounts,roles,rolebindings,persistentvolumeclaims,resourcequotas,limitranges,"
    "horizontalpodautoscalers,poddisruptionbudgets"
)

# Read together, so that a pod can be compared with what it came from.
POD_SOURCES = "pods,replicasets,controllerrevisions,statefulsets,daemonsets,jobs,configmaps,secrets"
COMPARED_FIELDS = ("image", "command", "args", "env", "envFrom", "resources")
POD_FINDINGS = {
    "containers": "The state of each container of a pod that is not fully ready or that has restarted.",
    "differs_from_template": "The pod is not what its workload defines. Something changed it when it was created, such as an "
    "admission webhook or a LimitRange.",
    "last_rollouts": "What the newest version of a workload changed against the version before it. Everything else in that "
    "workload stayed the same. \"Before\" or \"after\" is null for a part that exists only in the other version.",
    "older_than": "The container read this object into its environment when it started. The object was edited later, and the "
    "container does not see the edit.",
}

_PASSWORD_SETTING = re.compile(r"pass|auth|acl|secret|\.conf\b", re.IGNORECASE)

MAX_ROLLOUTS = 10
MAX_ROLLOUT_CHANGES = 12
ROLLOUT_VALUE_LIMIT = 400

_TEXT = {"type": "string"}
_NAMESPACE = {**_TEXT, "description": "Namespace of the object. Leave empty for a cluster-level kind."}

CLUSTER_PARAMETERS: dict[str, dict[str, Any]] = {
    "list_resources": tool_schema(
        ["kinds"],
        kinds={**_TEXT, "description": "One or more kinds separated by commas, such as pods or services,endpointslices."},
        namespace={**_TEXT, "description": "A namespace, or all. Leave empty for cluster-level kinds."},
        selector={**_TEXT, "description": "Optional label selector, such as app=web."},
    ),
    "get_resource": tool_schema(
        ["kind", "name"], kind={**_TEXT, "description": "One kind, such as deployment."}, name=_TEXT, namespace=_NAMESPACE
    ),
    "describe_resource": tool_schema(
        ["kind", "name"], kind={**_TEXT, "description": "One kind, such as pod."}, name=_TEXT, namespace=_NAMESPACE
    ),
    "get_events": tool_schema(
        ["namespace"],
        namespace={**_TEXT, "description": "A namespace, or all."},
        warnings_only={"type": "boolean", "description": "True leaves out normal events."},
    ),
    "list_recent_changes": tool_schema(["namespace"], namespace=_TEXT),
    "check_pods": tool_schema(["namespace"], namespace=_TEXT),
    "check_cache_login": tool_schema(["pod", "namespace"], pod={**_TEXT, "description": "The pod of the cache."}, namespace=_TEXT),
    "get_pod_logs": tool_schema(
        ["pod", "namespace"],
        pod=_TEXT,
        namespace=_TEXT,
        container={**_TEXT, "description": "Optional. Empty reads every container of the pod."},
        previous={"type": "boolean", "description": "True reads the container that ran before the last restart."},
    ),
}
CLUSTER_DESCRIPTIONS = {
    "list_resources": "List Kubernetes objects as a table.",
    "get_resource": "Read the full definition and status of one Kubernetes object. Secret values are shown as fingerprints.",
    "describe_resource": "Read a summary of one Kubernetes object with its recent events.",
    "get_events": "Read Kubernetes events, newest first.",
    "list_recent_changes": "List the objects of one namespace that were created or edited last, newest first, and what uses a changed ConfigMap or Secret.",
    "check_pods": "Show what the last rollout of each workload in one namespace changed. Compare the pods with the workloads that define "
    "them, and with the ConfigMaps and Secrets they read at their start. Shows the state of each container that is not ready.",
    "check_cache_login": "Ask one Redis or Valkey pod whether it demands a password, with one PING that changes nothing. "
    "Works once in an investigation, so use it on the cache that a client cannot use.",
    "get_pod_logs": f"Read the last {LOG_LINES} log lines of one pod, newest first. A repeated line is shown once with its count.",
}
CLUSTER_SOURCES = {
    "list_resources": "kubernetes",
    "get_resource": "kubernetes",
    "describe_resource": "kubernetes",
    "get_events": "kubernetes",
    "list_recent_changes": "kubernetes",
    "check_pods": "kubernetes",
    "check_cache_login": "kubernetes",
    "get_pod_logs": "kubernetes",
}

_KIND = re.compile(r"[a-z][a-z0-9]*(?:\.[a-z0-9][a-z0-9-]*)*")
_NAME = re.compile(r"[a-z0-9](?:[a-z0-9.:-]*[a-z0-9])?")
_SELECTOR = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./=!,-]*")
_REFERENCES = {
    "configMap": "ConfigMap", "configMapRef": "ConfigMap", "configMapKeyRef": "ConfigMap",
    "secret": "Secret", "secretRef": "Secret", "secretKeyRef": "Secret",
}

Command = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def run_kubectl(arguments: list[str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        ["kubectl", *arguments], capture_output=True, text=True, timeout=KUBECTL_SECONDS, check=False, stdin=subprocess.DEVNULL
    )


@dataclass(frozen=True)
class ClusterAccess:
    """How the tools reach the cluster. The default is the `kubectl` and the access of this process."""

    command: Command = run_kubectl
    ping: Ping = ping_cache


class ClusterReader:
    def __init__(self, context: ToolContext) -> None:
        access = context.connection or ClusterAccess()
        self.command = access.command
        self.ping = access.ping
        # Taken by the first connection and never released.
        self._one_connection = threading.Lock()
        self._hider = Hider()

    def list_resources(self, kinds: str, namespace: str = "", selector: str = "") -> dict[str, Any]:
        named = ",".join(_checked(_KIND, item.strip().lower(), "kind") for item in str(kinds).split(","))
        arguments = ["get", named, *_scope(namespace), "--output=wide"]
        if selector:
            arguments.append(f"--selector={_checked(_SELECTOR, selector, 'label selector')}")
        return self._kubectl(arguments, _table)

    def get_resource(self, kind: str, name: str, namespace: str = "") -> dict[str, Any]:
        return self._kubectl(["get", *_object(kind, name), *_scope(namespace, one=True), "--output=json"], lambda text: {"object": _without_bulk(self._read(text))})

    def describe_resource(self, kind: str, name: str, namespace: str = "") -> dict[str, Any]:
        """The object is read first, to know what to hide. `kubectl` describes only the kinds that it prints in a known form."""
        target = [*_object(kind, name), *_scope(namespace, one=True)]
        found: list[tuple[str, str]] = []
        known = self._kubectl(["get", *target, "--output=json"], lambda text: {"object": _without_bulk(self._read(text, found))})
        if "object" not in known:
            return known
        item = known.pop("object")
        if can_describe(item, found):
            return self._kubectl(["describe", *target], lambda text: as_text(self._hider.hide_in_description(text, found)))
        events = self._kubectl(
            ["get", "events", *(_scope(namespace) or ["--all-namespaces"]), f"--field-selector=involvedObject.name={name},involvedObject.kind={item.get('kind')}"],
            as_text,
        )
        return {**known, **as_text(as_description(item, events.get("text") or f"They could not be read: {events['error']}"))}

    def get_events(self, namespace: str, warnings_only: bool = False) -> dict[str, Any]:
        arguments = ["get", "events", *_scope(namespace), "--sort-by=.metadata.creationTimestamp"]
        if warnings_only is True:
            arguments.append("--field-selector=type=Warning")
        return self._kubectl(arguments, lambda text: _table(newest_first(text, header=True)))

    def list_recent_changes(self, namespace: str) -> dict[str, Any]:
        arguments = ["get", CHANGED_KINDS, *_scope(namespace, one=True), "--output=json", "--show-managed-fields"]
        return self._kubectl(arguments, lambda text: {"read_at": read_time(), **_changes(text)})

    def check_pods(self, namespace: str) -> dict[str, Any]:
        arguments = ["get", POD_SOURCES, *_scope(namespace, one=True), "--output=json", "--show-managed-fields"]
        return self._kubectl(arguments, lambda text: {"read_at": read_time(), **_pod_findings(self._read(text))})

    def check_cache_login(self, pod: str, namespace: str) -> dict[str, Any]:
        pod, namespace = _checked(_NAME, pod, "pod name"), _checked(_NAME, namespace, "namespace")
        if not self._one_connection.acquire(blocking=False):
            return {"source": "kubernetes", "error": "The one connection of this investigation is used. Read its result in the evidence."}
        try:
            reply = self.ping(pod, namespace)
        except Exception as exc:  # noqa: BLE001 - an outage is a result the model must see
            return _failure(f"cannot connect: {type(exc).__name__}: {exc}")
        result = {"source": "kubernetes", "read_at": read_time(), "pod": pod, "sent": "PING without a password", "reply": reply or "no reply"}
        for start, (demanded, meaning) in CACHE_REPLIES.items():
            if reply.startswith(start):
                result = {**result, "password_demanded": demanded, "meaning": meaning}
        defined = self._defines_password(pod, namespace) if result.get("password_demanded") else None
        return result if defined is None else {**result, "definition_can_set_password": defined, "which_side": CACHE_DEFINED[defined]}

    def _defines_password(self, pod: str, namespace: str) -> bool | None:
        """Whether the pod has a setting or a mounted file that can hold a password. None when it cannot be read."""
        try:
            spec = json.loads(self.command(["get", "pod", pod, f"--namespace={namespace}", "--output=json"]).stdout)["spec"]
        except Exception:  # noqa: BLE001 - the reply of the cache is worth more than this comparison
            return None
        settings = [[each.get(field) for field in ("command", "args", "env")] for each in spec.get("containers") or []]
        files = any(set(volume) & {"configMap", "secret"} for volume in spec.get("volumes") or [])
        whole = any(each.get("envFrom") for each in spec.get("containers") or [])
        return files or whole or _PASSWORD_SETTING.search(json.dumps(settings)) is not None

    def get_pod_logs(self, pod: str, namespace: str, container: str = "", previous: bool = False) -> dict[str, Any]:
        arguments = ["logs", _checked(_NAME, pod, "pod name"), *_scope(namespace, one=True), f"--tail={LOG_LINES}", "--timestamps"]
        if container:
            arguments.append(f"--container={_checked(_NAME, container, 'container name')}")
        elif previous is not True:
            # With an earlier container this fails as soon as one container of the pod never restarted.
            arguments.append("--all-containers")
        if previous is True:
            arguments.append("--previous")
        now = datetime.now(timezone.utc)
        result = self._kubectl(arguments, lambda text: {**as_text(log_lines(newest_first(text), now)), "read_at": read_time()})
        if str(result.get("text") or "").startswith("unable to retrieve container logs"):
            # kubectl reports success although the earlier container is gone.
            return {"not_found": True, "source": "kubernetes", "error": result["text"][:300]}
        return result

    def _read(self, text: str, found: "list[tuple[str, str]] | None" = None) -> dict[str, Any]:
        return self._hider.hide(json.loads(text), found)

    def _kubectl(self, arguments: list[str], read: Callable[[str], dict[str, Any]]) -> dict[str, Any]:
        try:
            done = self.command(arguments)
            if done.returncode != 0 and not done.stdout.strip():
                return _failure(done.stderr)
            result = {"source": "kubernetes", **read(done.stdout)}
        except Exception as exc:  # noqa: BLE001 - an outage is a result the model must see
            return degraded("kubernetes", type(exc).__name__)
        if done.returncode != 0:
            result["note"] = f"Part of this lookup failed: {done.stderr.strip()[:300]}"
        return result


def _checked(pattern: "re.Pattern[str]", value: Any, what: str) -> str:
    text = str(value)
    if len(text) > 253 or not pattern.fullmatch(text):
        raise ToolError(f"{text[:80]!r} is not a valid {what}")
    return text


def _object(kind: str, name: str) -> list[str]:
    return [_checked(_KIND, str(kind).strip().lower(), "kind"), _checked(_NAME, name, "name")]


def _scope(namespace: str, one: bool = False) -> list[str]:
    if not namespace:
        return []
    if namespace == "all" and not one:
        return ["--all-namespaces"]
    return [f"--namespace={_checked(_NAME, namespace, 'namespace')}"]


def _without_bulk(item: dict[str, Any]) -> dict[str, Any]:
    (item.get("metadata") or {}).pop("managedFields", None)
    for webhook in item.get("webhooks") or []:
        (webhook.get("clientConfig") or {}).pop("caBundle", None)
    return item


def _failure(error: str) -> dict[str, Any]:
    text = error.strip()[:500]
    if "NotFound" in text or "not found" in text:
        return {"not_found": True, "source": "kubernetes", "error": text}
    if re.search(r"connect|timeout|timed out|EOF|refused|TLS|no such host", text, re.IGNORECASE):
        return degraded("kubernetes", text)
    return {"source": "kubernetes", "error": text or "the command failed without a message"}


def _table(text: str) -> dict[str, Any]:
    """Column padding costs tokens and carries nothing."""
    return as_text(re.sub(r" {3,}", "  ", text))


def _references(value: Any) -> set[tuple[str, str]]:
    """The ConfigMaps and Secrets that a workload names in its containers and volumes."""
    found: set[tuple[str, str]] = set()
    if isinstance(value, list):
        for item in value:
            found |= _references(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key in _REFERENCES and isinstance(item, dict):
                found.add((_REFERENCES[key], str(item.get("name") or item.get("secretName") or "")))
            found |= _references(item)
    return found


def _edited(metadata: dict[str, Any]) -> str:
    """When someone last edited the object. An update of the status is not such an edit."""
    edits = [str(entry.get("time") or "") for entry in metadata.get("managedFields") or [] if not entry.get("subresource")]
    return max([str(metadata.get("creationTimestamp") or ""), *edits])


def _pod_findings(listed: dict[str, Any]) -> dict[str, Any]:
    items = listed.get("items") or []
    objects = {(item.get("kind"), (item.get("metadata") or {}).get("name")): item for item in items}
    pods = [item for item in items if item.get("kind") == "Pod"]
    findings = [row for row in (_pod_finding(pod, objects) for pod in pods) if len(row) > 2]
    rollouts = _last_rollouts(items)
    seen = {key for row in findings for key in row} | ({"last_rollouts"} if rollouts else set())
    return {"pods_checked": len(pods), "last_rollouts": rollouts, "findings": findings, "meaning": {key: text for key, text in POD_FINDINGS.items() if key in seen}}


def _last_rollouts(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The newest version of each workload against the one before it, newest rollout first."""
    versions: dict[str, list[tuple[int, str, dict[str, Any]]]] = {}
    for item in items:
        metadata = item.get("metadata") or {}
        owner = next((each for each in metadata.get("ownerReferences") or [] if each.get("controller")), None)
        if owner is None or item.get("kind") not in ("ReplicaSet", "ControllerRevision"):
            continue
        number = item.get("revision") or (metadata.get("annotations") or {}).get("deployment.kubernetes.io/revision") or 0
        body = item.get("spec") if item["kind"] == "ReplicaSet" else (item.get("data") or {}).get("spec")
        version = (int(number), str(metadata.get("creationTimestamp") or ""), (body or {}).get("template") or {})
        versions.setdefault(f"{owner.get('kind')}/{owner.get('name')}", []).append(version)
    rollouts = []
    for workload, known in versions.items():
        if len(known) < 2:
            continue
        before, after = sorted(known, key=lambda version: version[:2])[-2:]
        changes = _differences(before[2].get("spec"), after[2].get("spec"))
        if changes:
            row = {"workload": workload, "version_created": after[1], "changes": changes[:MAX_ROLLOUT_CHANGES]}
            rollouts.append({**row, "changes_left_out": len(changes) - MAX_ROLLOUT_CHANGES} if len(changes) > MAX_ROLLOUT_CHANGES else row)
    return sorted(rollouts, key=lambda row: str(row["version_created"]), reverse=True)[:MAX_ROLLOUTS]


def _differences(before: Any, after: Any, path: str = "") -> list[dict[str, Any]]:
    """The smallest parts that differ. Containers are matched by name, and other lists by equal items."""
    if before == after:
        return []
    if isinstance(before, dict) and isinstance(after, dict):
        keys = sorted({*before, *after})
        return [row for key in keys for row in _differences(before.get(key), after.get(key), f"{path}.{key}".lstrip("."))]
    if isinstance(before, list) and isinstance(after, list):
        if path in ("containers", "initContainers"):
            old, new = ({each.get("name"): each for each in side} for side in (before, after))
            return [row for name in dict.fromkeys([*old, *new]) for row in _differences(old.get(name), new.get(name), f"{path}[{name}]")]
        gone, added = [each for each in before if each not in after], [each for each in after if each not in before]
        if gone or added:
            return [{"field": path, "before": _short(gone or None), "after": _short(added or None)}]
    return [{"field": path, "before": _short(before), "after": _short(after)}]


def _short(value: Any) -> Any:
    text = json.dumps(value, default=str)
    return value if len(text) <= ROLLOUT_VALUE_LIMIT else text[:ROLLOUT_VALUE_LIMIT] + "…"


def _pod_finding(pod: dict[str, Any], objects: dict[tuple[Any, Any], dict[str, Any]]) -> dict[str, Any]:
    metadata, status = pod.get("metadata") or {}, pod.get("status") or {}
    owner: dict[str, Any] = next((each for each in metadata.get("ownerReferences") or [] if each.get("controller")), {})
    row: dict[str, Any] = {"pod": metadata.get("name"), "owner": f"{owner.get('kind')}/{owner.get('name')}" if owner else ""}
    states = status.get("containerStatuses") or []
    if status.get("phase") != "Succeeded" and any(not each.get("ready") or each.get("restartCount") for each in states):
        row["containers"] = [
            {"name": each.get("name"), "restarts": each.get("restartCount"), "state": _state(each.get("state")), "earlier": _state(each.get("lastState"))}
            for each in states
        ]
    containers = {each.get("name"): each for each in (pod.get("spec") or {}).get("containers") or []}
    source = objects.get((owner.get("kind"), owner.get("name")))
    template = (((source or {}).get("spec") or {}).get("template") or {}).get("spec") or {}
    defined = {each.get("name"): each for each in template.get("containers") or []}
    if defined:
        differences = [
            {"container": name, "field": field, "pod": containers[name].get(field), "template": defined[name].get(field)}
            for name in containers if name in defined for field in COMPARED_FIELDS
            if _with_defaults(field, containers[name].get(field)) != _with_defaults(field, defined[name].get(field))
        ]
        differences += [{"container": name, "field": "container", "pod": "present", "template": "absent"} for name in containers if name not in defined]
        if differences:
            row["differs_from_template"] = differences
    older = []
    for each in states:
        started = str(((each.get("state") or {}).get("running") or {}).get("startedAt") or "")
        container = containers.get(each.get("name")) or {}
        for kind, name in sorted(_references([container.get("env"), container.get("envFrom")])):
            changed = _edited((objects.get((kind, name)) or {}).get("metadata") or {})
            if started and changed > started:
                older.append({"container": each.get("name"), "started": started, "object": f"{kind}/{name}", "edited": changed})
    if older:
        row["older_than"] = older
    return row


def _with_defaults(field: str, value: Any) -> Any:
    """Kubernetes itself copies a limit into a request that is not set. That is not a change that someone made."""
    if field != "resources" or not value:
        return value or None
    return {**value, "requests": {**(value.get("limits") or {}), **(value.get("requests") or {})}}


def _state(state: Any) -> str:
    """One container state as words: running since when, or why it waits or ended."""
    for name, detail in (state or {}).items():
        facts = [detail.get("reason"), f"exit code {detail['exitCode']}" if "exitCode" in detail else None]
        facts += [f"{word} {detail[key]}" for word, key in (("since", "startedAt"), ("until", "finishedAt")) if detail.get(key)]
        return ", ".join([name, *(str(fact) for fact in facts if fact)])
    return ""


def _changes(text: str) -> dict[str, Any]:
    """Names and times only. An update of the status is not a change that someone made."""
    rows = []
    users: dict[tuple[str, str], list[str]] = {}
    items = json.loads(text).get("items") or []
    for item in items:
        for used in sorted(_references(item.get("spec"))):
            users.setdefault(used, []).append(f"{item.get('kind')}/{(item.get('metadata') or {}).get('name')}")
    for item in items:
        metadata = item.get("metadata") or {}
        created = str(metadata.get("creationTimestamp") or "")
        row = {"changed": _edited(metadata), "created": created, "kind": item.get("kind"), "name": metadata.get("name")}
        used_by = users.get((str(row["kind"]), str(row["name"])))
        rows.append({**row, "used_by": used_by} if used_by else row)
    rows.sort(key=lambda row: row["changed"], reverse=True)
    return {"changes": rows[:MAX_CHANGES], "total": len(rows)}


def _check(context: ToolContext) -> str:
    return "" if context.connection or shutil.which("kubectl") else "kubectl is not installed"


TOOLSET = Toolset(
    name="kubernetes",
    description="Objects, events, logs, and recent changes of one Kubernetes cluster.",
    tools=reader_tools(ClusterReader, CLUSTER_DESCRIPTIONS, CLUSTER_PARAMETERS, CLUSTER_SOURCES),
    check=_check,
)
