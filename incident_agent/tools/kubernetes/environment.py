"""An unfamiliar application on Kubernetes, as the investigation loop sees it."""

from __future__ import annotations

import json
import re
from typing import Any

from incident_agent.investigation.environment import UNTRUSTED_RULE, Environment, Look
from incident_agent.shared.system import UNKNOWN_CAUSE
from incident_agent.tools.kubernetes.objects import namespaces_read

LEAD_TURNS = 8
CONTEXT_CHARS = 160000
MAX_SURVEYED_NAMESPACES = 3
# Definitions of the newest changes in a namespace that are read before the first model call.
MAX_FIRST_DEFINITIONS = 6
# Workloads read after a diagnosis names an object, besides that object.
MAX_RELATED = 4
# Pods that restart or are not ready, whose logs are read before the first model call.
MAX_FAILING_PODS = 3
# Workloads that changed last, whose logs are read too. A process can be stuck while its pod looks healthy.
MAX_CHANGED_LOGS = 3
ERROR_LINES = '{namespace="%s"} |~ "(?i)(error|exception|fail|denied|refused|timeout|timed out)"'
ERROR_MINUTES = 5
# Late enough after the survey to show only what still fails.
CURRENT_ERROR_MINUTES = 1

# The survey covers each group of Kubernetes objects. It does not follow a list of known problems.
NAMESPACE_SURVEY = (
    "pods",
    "deployments,statefulsets,daemonsets,jobs,cronjobs",
    "services,endpointslices,ingresses,networkpolicies",
    "persistentvolumeclaims,resourcequotas,limitranges,horizontalpodautoscalers,poddisruptionbudgets",
)
MAX_WEBHOOKS = 6
# A lookup of a name that failed, in the words of common clients. The cause can be the cluster's own name service.
NAME_FAILURE = re.compile(
    r"name or service not known|could not resolve|no such host|nxdomain|servfail|enotfound|name resolution|getaddrinfo|unknown host",
    re.IGNORECASE,
)
# The name service itself fails, whatever the name is.
NAME_SERVER_FAILURE = re.compile(r"servfail|server misbehaving|temporary failure|try again", re.IGNORECASE)
MAX_NAME_SERVERS = 2
# A server refused who the client is, in the words of common servers of any kind.
LOGIN_FAILURE = re.compile(
    r"authenticat(?:e|ion) (?:was |is )?(?:failed|failure|required|error)|(?:failed|unable) to (?:authenticate|log ?in)|"
    r"log ?in (?:was |has )?(?:failed|refused)|access denied for|not authenticated|unauthorized|password authentication|"
    r"(?:invalid|wrong|incorrect|bad) (?:credentials?|password|user ?name)",
    re.IGNORECASE,
)
_SERVICE_ROW = re.compile(r"^service/(\S+)", re.MULTILINE)
CLUSTER_SURVEY = ("nodes", "mutatingwebhookconfigurations,validatingwebhookconfigurations")

LEAD_SYSTEM = (
    "You are the lead incident investigator for an application on Kubernetes. Find the root cause. "
    "A survey of the cluster is already collected. It lists objects and shows the definitions of the newest changes only. "
    "Read the definitions, events, and logs of the objects you suspect before you decide. "
    "The logs hold old errors too, such as those from startup. Compare their time with read_at. "
    "A failing component can be a victim, so follow the failure to the object where it starts. "
    "check_pods shows what the last rollout of each workload changed. Decide whether each of those changes can cause a failure "
    "before you blame something that did not change. It also compares pods with their definitions. A difference is a lead and not a fault: many clusters change pods on purpose. "
    "When it causes the failure, the fault is in what changed the pod. "
    "When only some clients of a service fail, compare a client that works with one that does not. "
    "Healthy pods do not rule out a fault. Then read what connects, configures, and limits the components, "
    "and ask whether each recent change could cause a failure. "
    "A lookup that failed shows only that the tool could not read its source. It is never evidence of the fault. "
    f"You have at most {LEAD_TURNS} turns with read-only tools, so request every lookup you need in one turn. "
    "Do not repeat a lookup. Cite evidence handles, such as ev-1, only from earlier evidence. "
    "A long result is truncated. Read the rest with get_evidence and an offset." + UNTRUSTED_RULE
)


def _diagnosis_prompts(categories: tuple[str, ...]) -> tuple[str, str]:
    """The question for the diagnosis, and the one after an unusable answer. No category is asked for when none exists."""
    category = (
        f'"cause_category" (one of: {', '.join(categories)}. Use {UNKNOWN_CAUSE} when the evidence shows none of the other causes), '
        if categories
        else ""
    )
    prompt = (
        "Give the diagnosis now, without calling tools. Reply with one JSON object and nothing else. "
        'Its first key is "candidates", a list with one short sentence for each abnormal thing in the evidence: what it is, its '
        "handle, whether it still happens, and whether it starts there or follows from something else. Include recent changes "
        'and the logs of changed workloads. Its other keys are "service" (the object at fault, as kind/name), "namespace" (the one namespace of that object, or "" when it has none), "symptom", '
        f'{category}"evidence" '
        '(a list of the evidence handles that show the cause), and "diagnosis" (one to four sentences that name '
        "the object at fault, its namespace, what exactly is wrong with it, and how that causes the symptom). "
        "Quote the exact settings and log lines that matter, and say what each does in effect. Name every setting that contributes. "
        "State only what the evidence shows. Do not present an affected component as a cause."
    )
    return prompt, f"That was not a complete JSON object with all {'seven' if categories else 'six'} keys. " + prompt


def _hypotheses(application: str) -> list[str]:
    ideas = (
        "the definition or the code of one workload is wrong, such as its image, command, settings, or resources",
        "something between components is wrong, such as naming, routing, network access, or credentials",
        "the platform around the workloads causes it, such as scheduling, storage, limits, or admission",
    )
    return [f"The application is {application}. Hypothesis: {idea}." for idea in ideas]


def _failing_pods(table: str) -> list[tuple[str, bool]]:
    """Pods that are not ready or have restarted, and whether an earlier container exists."""
    failing = []
    for line in table.splitlines()[1:]:
        match = re.match(r"(\S+)\s+(\d+)/(\d+)\s+(\S+)\s+(\d+)", line)
        if match and match[4] != "Completed" and (match[2] != match[3] or int(match[5]) > 0):
            failing.append((match[1], int(match[5]) > 0))
    return failing


def _name_service_fails(failures: str, services: list[str]) -> bool:
    """Whether the cluster fails to resolve names that it should know. It is right to deny a name that no service has."""
    lines = [line for line in failures.splitlines() if NAME_FAILURE.search(line)]
    return any(NAME_SERVER_FAILURE.search(line) or any(_names(service, line) for service in services) for line in lines)


def _read_name_service(look: Look) -> None:
    """The name servers of this cluster and their settings, found by what they do and not by their names."""
    for server in (look("find_name_servers").get("name_servers") or [])[:MAX_NAME_SERVERS]:
        if not server["selector"]:
            continue
        table = str(look("list_resources", kinds="pods", namespace=server["namespace"], selector=server["selector"]).get("text") or "")
        pod = next((line.split()[0] for line in table.splitlines()[1:] if line.strip()), "")
        if pod:
            spec = (look("get_resource", kind="pod", name=pod, namespace=server["namespace"]).get("object") or {}).get("spec") or {}
            for name in [each["configMap"]["name"] for each in spec.get("volumes") or [] if (each.get("configMap") or {}).get("name")]:
                look("get_resource", kind="configmap", name=name, namespace=server["namespace"])


def _survey(look: Look, task: dict[str, Any], application: str) -> None:
    changed_at_admission = names_fail = False
    for namespace in (task.get("namespaces") or [])[:MAX_SURVEYED_NAMESPACES]:
        tables = {
            kinds: str(look("list_resources", kinds=kinds, namespace=namespace).get("text") or "") for kinds in NAMESPACE_SURVEY
        }
        pods = tables[NAMESPACE_SURVEY[0]]
        failed = []
        failing = _failing_pods(pods)[:MAX_FAILING_PODS]
        for pod, restarted in failing:
            # A container that just restarted has not failed yet, so the one before it holds the error.
            logs = look("get_pod_logs", pod=pod, namespace=namespace, **({"previous": True} if restarted else {}))
            if restarted and "text" not in logs:
                logs = look("get_pod_logs", pod=pod, namespace=namespace)
            failed.append(str(logs.get("text") or ""))
        findings = look("check_pods", namespace=namespace).get("findings") or []
        changed_at_admission |= any({"differs_from_template", "added_containers"} & set(row) for row in findings)
        look("get_events", namespace=namespace, warnings_only=True)
        changes = look("list_recent_changes", namespace=namespace).get("changes") or []
        for change in changes[:MAX_FIRST_DEFINITIONS]:
            look("get_resource", kind=change["kind"], name=change["name"], namespace=namespace)
        workloads = {str(change["name"]): "" for change in changes if change["kind"] in ("Deployment", "StatefulSet", "DaemonSet")}
        for workload in list(workloads)[:MAX_CHANGED_LOGS]:
            pod = _pod_of(workload, pods, workloads)
            if pod and pod not in dict(failing):
                look("get_pod_logs", pod=pod, namespace=namespace)
        failed.append(str(look("search_logs", query=ERROR_LINES % namespace, minutes=ERROR_MINUTES).get("text") or ""))
        failures = "\n".join(failed)
        names_fail |= _name_service_fails(failures, _SERVICE_ROW.findall(tables[NAMESPACE_SURVEY[2]]))
        if LOGIN_FAILURE.search(failures):
            look("check_credentials", namespace=namespace)
    listed = {kinds: str(look("list_resources", kinds=kinds).get("text") or "") for kinds in CLUSTER_SURVEY}
    if changed_at_admission:
        for name in re.findall(r"^mutatingwebhookconfiguration\S*/(\S+)", listed[CLUSTER_SURVEY[1]], re.MULTILINE)[:MAX_WEBHOOKS]:
            look("get_resource", kind="mutatingwebhookconfiguration", name=name)
    if names_fail:
        _read_name_service(look)
    look("get_firing_alerts")


VERIFIER_CHECKS = {
    "failing": "Does the evidence show a failure that is still happening, or a setting now in place that must cause one? "
    "An unusual but working setting, and an error that stopped, such as one from startup, are no.",
    "starts_here": "Is the named object itself wrong, in the namespace that the diagnosis gives? An object that fails only because something it depends on fails is no.",
    "explains": "Does the evidence show how the named object causes the symptom?",
}
_WORKLOAD_ROW = re.compile(r"^(deployment|statefulset|daemonset)\.apps/(\S+)", re.MULTILINE)


def _follow_up(look: Look, task: dict[str, Any], detail: dict[str, Any], evidence: list[dict[str, Any]]) -> None:
    """Read the named object now, then the definition and logs of the workloads it names or depends on."""
    kind, _, name = detail["service"].partition("/")
    kind, name = (kind, name.split()[0].strip(",.")) if name.strip() else ("", kind)
    workloads: dict[str, dict[str, str]] = {}
    for row in evidence:
        if row["tool_name"] == "list_resources":
            found = _WORKLOAD_ROW.findall(str((row.get("payload") or {}).get("text") or ""))
            workloads.setdefault(row["args"].get("namespace") or "", {}).update({each: owner for owner, each in found})
    namespaces = [*(task.get("namespaces") or [])] or [""]
    # The diagnosis holds a namespace only when that one was read.
    namespace = detail.get("namespace") or next((each for each in namespaces if _owner(name, workloads.get(each, {}))), namespaces[0])
    known = workloads.get(namespace, {})
    read = {(row["tool_name"], row["args"].get("name") or row["args"].get("pod")) for row in evidence}
    pods = str(look("list_resources", kinds="pods", namespace=namespace).get("text") or "")
    look("search_logs", query=ERROR_LINES % namespace, minutes=CURRENT_ERROR_MINUTES)
    subject = _owner(name, known) or name
    if kind and (subject not in known or kind == "service") and _OBJECT_NAME.fullmatch(name):
        target = look("get_resource", kind=kind, name=name, namespace=namespace).get("object")
        selector = ((target or {}).get("spec") or {}).get("selector") if kind == "service" else None
        if isinstance(selector, dict) and selector:
            # What a selector really matches. A model guesses this from names.
            look("list_resources", kinds="pods", namespace=namespace, selector=",".join(f"{key}={value}" for key, value in selector.items()))
    definition: Any = next((row["payload"] for row in evidence if row["tool_name"] == "get_resource" and row["args"].get("name") == subject), None)
    if definition is None and subject in known:
        definition = look("get_resource", kind=known[subject], name=subject, namespace=namespace)
    text = f"{detail['symptom']} {detail['diagnosis']}".lower()
    related = [each for each in _related(subject, known, text.replace(namespace, " "), json.dumps(definition, default=str)) if each != subject][:MAX_RELATED]
    for workload in [subject] * (subject in known) + related:
        if workload != subject and ("get_resource", workload) not in read:
            look("get_resource", kind=known[workload], name=workload, namespace=namespace)
        pod = _pod_of(workload, pods, known)
        if pod and ("get_pod_logs", pod) not in read:
            look("get_pod_logs", pod=pod, namespace=namespace)


_OBJECT_NAME = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?")


def _owner(name: str, workloads: dict[str, str]) -> str:
    """The workload that has this name or owns a pod of this name. The longest match is the closest."""
    return max((each for each in workloads if name == each or name.startswith(each + "-")), key=len, default="")


def _pod_of(workload: str, table: str, workloads: dict[str, str]) -> str:
    names = [line.split()[0] for line in table.splitlines()[1:] if line.strip()]
    return next((name for name in names if _owner(name, workloads) == workload), "")


def _names(name: str, text: str) -> bool:
    """Whether the text holds this name as a whole, and not as a part of a longer one."""
    return re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text) is not None


def _related(subject: str, workloads: dict[str, str], text: str, definition: str) -> list[str]:
    """What the subject depends on, then the other workloads that the diagnosis names.

    Dependencies come first, because a caller that the diagnosis names is a victim of the subject.
    """
    words = set(re.findall(r"[a-z0-9]+", text)) - set(subject.split("-"))
    whole = [name for name in workloads if _names(name, text)]
    part = [name for name in workloads if any(len(word) > 3 and word in words for word in name.split("-"))]
    used = [name for name in workloads if _names(name, definition)]
    return list(dict.fromkeys([*(name for name in used if name in whole or name in part), *used, *whole, *part]))


def kubernetes_environment(cause_categories: tuple[str, ...] = (), name: str = "kubernetes") -> Environment:
    """The environment of a cluster whose diagnoses have one of these categories, which with the object select a playbook.

    `unknown` is always one of them. Without categories, every cause is `unknown`.
    """
    categories = tuple(dict.fromkeys([*cause_categories, UNKNOWN_CAUSE])) if cause_categories else ()
    prompt, reprompt = _diagnosis_prompts(categories)
    return Environment(
        name=name,
        toolsets=("kubernetes", "telemetry-mcp"),
        lead_system=LEAD_SYSTEM,
        diagnosis_prompt=prompt,
        diagnosis_reprompt=reprompt,
        cause_categories=categories,
        namespaces_read=namespaces_read,
        hypotheses=_hypotheses,
        first_lookups=_survey,
        lead_turns=LEAD_TURNS,
        compaction_chars=CONTEXT_CHARS,
        verifier_checks=VERIFIER_CHECKS,
        follow_up=_follow_up,
        no_fault_checks=("list_recent_changes", "get_firing_alerts", "get_pod_logs"),
    )


KUBERNETES = kubernetes_environment()
