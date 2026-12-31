"""Which containers of a namespace get the same credential, to compare a client with its server.

It works on objects whose values are hidden already, and it names no product: a database, a queue, and a cache are the same.
"""

from __future__ import annotations

from typing import Any, Callable, Iterator

from incident_agent.tools.kubernetes.private import looks_like_credential

# What can hold a credential, and what gets it. A job of a cron job repeats the template of that cron job.
CREDENTIAL_KINDS = "deployments,statefulsets,daemonsets,cronjobs,secrets,configmaps"
MAX_SETTINGS = 200
MEANING = (
    "Each entry is one value, and held_by lists the settings that hold it now. Settings of a client and its server with different "
    "values can be the reason for a failed login. A program can also get a credential from its arguments, a file on a volume, or a "
    "command at run time, so a setting that is absent here proves nothing. A container keeps the environment from its start: "
    "check_pods shows what was edited later."
)
NOT_FOUND = "These settings name an object or a key that is not in the answer. It does not exist, or this account cannot read it."


def credentials(items: list[dict[str, Any]], fingerprint: Callable[[Any], dict[str, Any]]) -> dict[str, Any]:
    """The settings of each workload that hold a credential, grouped by their value."""
    stored = {
        (str(item.get("kind")), str((item.get("metadata") or {}).get("name"))): {**(item.get("data") or {}), **(item.get("stringData") or {})}
        for item in items
        if item.get("kind") in ("Secret", "ConfigMap")
    }
    settings = [setting for item in items for setting in _settings(item, stored)]
    values: dict[str, dict[str, Any]] = {}
    missing = []
    for label, value, optional in settings[:MAX_SETTINGS]:
        if value is None:
            missing += [] if optional else [label]
            continue
        shown = value if isinstance(value, dict) and "fingerprint" in value else fingerprint(value)
        values.setdefault(shown["fingerprint"], {**shown, "held_by": []})["held_by"].append(label)
    result: dict[str, Any] = {"credentials": list(values.values()), "meaning": MEANING}
    if missing:
        result |= {"not_found": missing, "not_found_meaning": NOT_FOUND}
    if len(settings) > MAX_SETTINGS:
        result["settings_left_out"] = len(settings) - MAX_SETTINGS
    return result


def _settings(item: dict[str, Any], stored: dict[tuple[str, str], dict[str, Any]]) -> Iterator[tuple[str, Any, bool]]:
    """Each setting as its label, its value or None when that is not found, and whether it may be missing."""
    spec = item.get("spec") or {}
    if item.get("kind") == "CronJob":
        spec = (spec.get("jobTemplate") or {}).get("spec") or {}
    pod = (spec.get("template") or {}).get("spec") or {}
    workload = f"{item.get('kind')}/{(item.get('metadata') or {}).get('name')}"
    for container in [*(pod.get("initContainers") or []), *(pod.get("containers") or [])]:
        place = f"{workload}, container {container.get('name')}"
        for entry in container.get("env") or []:
            name, source = str(entry.get("name")), entry.get("valueFrom") or {}
            for field, kind in (("secretKeyRef", "Secret"), ("configMapKeyRef", "ConfigMap")):
                named = source.get(field)
                if named and (kind == "Secret" or looks_like_credential(name)):
                    value = stored.get((kind, str(named.get("name"))), {}).get(str(named.get("key")))
                    yield f"{place}: {name} from {kind}/{named.get('name')} {named.get('key')}", value, bool(named.get("optional"))
            if not source and looks_like_credential(name):
                yield f"{place}: {name}", entry.get("value") or "", False
        for whole in container.get("envFrom") or []:
            for field, kind in (("secretRef", "Secret"), ("configMapRef", "ConfigMap")):
                if whole.get(field):
                    yield from _whole(f"{place}: {whole.get('prefix') or ''}", kind, whole[field].get("name"), whole[field], stored)
    for volume in pod.get("volumes") or []:
        sources = [volume, *((volume.get("projected") or {}).get("sources") or [])]
        for secret in [each["secret"] for each in sources if each.get("secret")]:
            yield from _whole(f"{workload}, file ", "Secret", secret.get("secretName") or secret.get("name"), secret, stored)


def _whole(place: str, kind: str, name: Any, reference: dict[str, Any], stored: dict[tuple[str, str], dict[str, Any]]) -> Iterator[tuple[str, Any, bool]]:
    """Every key of an object that a container gets as a whole, or the ones that a volume picks."""
    found = stored.get((kind, str(name)))
    picked = [str(each.get("key")) for each in reference.get("items") or []]
    if found is None:
        yield f"{place}all of {kind}/{name}", None, bool(reference.get("optional"))
        return
    for key in picked or found:
        if kind == "Secret" or looks_like_credential(key):
            yield f"{place}{key} from {kind}/{name}", found.get(key), bool(reference.get("optional"))
