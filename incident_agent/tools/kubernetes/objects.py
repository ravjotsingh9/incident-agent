"""Which namespaces the evidence shows an object in. A repair depends on it, so every doubt counts as not shown.

Only the structure of an answer counts: the call, the row of a table, and the fields of an object. A name in a log, an
event, or an error proves nothing, because whoever writes that text decides it.
"""

from __future__ import annotations

from typing import Any, Iterable, Iterator

# The API groups of Kubernetes itself. A kind of another group is another kind, also when its name is the same.
_OWN_GROUPS = (
    "", "apps", "autoscaling", "batch", "extensions", "policy",
    "discovery.k8s.io", "networking.k8s.io", "rbac.authorization.k8s.io", "storage.k8s.io",
)
_SHORT = {
    "cj": "cronjob", "cm": "configmap", "deploy": "deployment", "ds": "daemonset", "ep": "endpoint", "hpa": "horizontalpodautoscaler",
    "ing": "ingress", "netpol": "networkpolicy", "pdb": "poddisruptionbudget", "po": "pod", "pvc": "persistentvolumeclaim",
    "rs": "replicaset", "sa": "serviceaccount", "sts": "statefulset", "svc": "service",
}


def namespaces_read(service: str, evidence: Iterable[dict[str, Any]]) -> set[str]:
    """The namespaces in which a list, a get, or a describe showed exactly this object, given as kind/name."""
    kind, _, name = service.partition("/")
    wanted = (_kind(kind), name)
    if not all(wanted) or "/" in name:
        return set()
    return {
        str(row["args"]["namespace"])
        for row in evidence
        if (row.get("args") or {}).get("namespace") not in (None, "", "all") and wanted in _shown(row)
    }


def _shown(row: dict[str, Any]) -> Iterator[tuple[str, str]]:
    """The objects that one answer shows, as kind and name."""
    tool, arguments, payload = row.get("tool_name"), row["args"], row.get("payload")
    if not isinstance(payload, dict) or any(payload.get(name) for name in ("degraded", "error", "not_found")):
        return
    if tool == "list_resources":
        yield from _listed(str(arguments.get("kinds") or ""), str(payload.get("text") or ""))
    elif tool == "get_resource" and isinstance(payload.get("object"), dict):
        found = payload["object"]
        metadata = found.get("metadata") or {}
        if metadata.get("namespace") == arguments["namespace"]:
            group = str(found.get("apiVersion") or "").rpartition("/")[0]
            yield _kind(".".join(filter(None, [str(found.get("kind") or ""), group]))), str(metadata.get("name") or "")
    elif tool == "describe_resource":
        # `kubectl describe` also takes the start of a name, so the answer says which object it is.
        head = [line.split() for line in str(payload.get("text") or "").split("\n")[:2]]
        name = str(arguments.get("name") or "")
        if head == [["Name:", name], ["Namespace:", arguments["namespace"]]]:
            yield _kind(str(arguments.get("kind") or "")), name


def _listed(kinds: str, table: str) -> Iterator[tuple[str, str]]:
    """The rows of `kubectl get`. A row holds its kind when the answer has several, and only the name otherwise."""
    is_object_table = False
    # Not `splitlines`: it also splits at characters that kubectl prints inside a cell, so a cell could add a row.
    for line in table.split("\n"):
        first = next(iter(line.split()), "")
        if first == "NAME" or not first:
            is_object_table = bool(first)
        elif is_object_table and "/" in first:
            kind, _, name = first.partition("/")
            yield _kind(kind), name
        elif is_object_table and "," not in kinds:
            # With several kinds asked and none given, nobody can tell which one this is.
            yield _kind(kinds), first


def _kind(text: str) -> str:
    """One spelling for a kind: `deployments`, `deploy`, `Deployment`, and `deployment.apps` are the same."""
    name, _, group = text.strip().lower().partition(".")
    if name.endswith("ies"):
        name = name[:-3] + "y"
    elif name.endswith("sses"):
        name = name[:-2]
    elif name.endswith("s") and not name.endswith("ss") and name not in _SHORT:
        name = name[:-1]
    name = _SHORT.get(name, name)
    return name if group in _OWN_GROUPS else f"{name}.{group}"
