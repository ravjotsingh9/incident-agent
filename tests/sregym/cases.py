"""The incidents that the agent can be recorded on: the 17 problems of SREGym Lite. Each one is described only here.

Three have an alert of their own, and a diagnosis that does not name their cause is refused. The others have the words that
SREGym gives to every agent, and only its judge says whether the diagnosis is right.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

# https://github.com/SREGym/SREGym, MIT license. The same commit as the HolmesGPT example of FreezeReplay.
SREGYM_COMMIT = "87b637ffd9f0e7c2ed23c206179675cbcebef6ac"
NAMESPACE = "hotel-reservation"


@dataclass(frozen=True)
class Case:
    task_id: str
    """Also the name of the recording in `frozen/`. The model never sees it."""
    alert: str
    """Only what an engineer on call would see. It names neither the fault nor the tools."""
    cause: str
    """What the diagnosis has to name, in words for a person."""
    problem: str
    """The SREGym problem that makes the incident."""
    namespace: str = NAMESPACE
    profile: str = "full"
    """How much SREGym installs. `full` is its standard, and `svelte` leaves out what the agent does not read."""
    answer: tuple[str, ...] = ()
    """Patterns that are all in a right diagnosis. They find the usual words, not their meaning, so a person still has
    to read the diagnosis. Without them, every diagnosis is accepted, and the grade says whether it is right."""
    symptom: tuple[str, ...] = ()
    """The `kubectl` command that shows the fault. Without it, SREGym's word that it made the fault is enough."""
    symptom_pattern: str = ""
    """What the command prints when the fault can be seen."""

    @property
    def task(self) -> dict[str, Any]:
        """The task in the form that the worker gives to the agent."""
        return {"id": self.task_id, "prompt": self.alert, "service": self.namespace, "namespaces": [self.namespace]}

    def accepts(self, diagnosis: str) -> bool:
        return all(re.search(pattern, diagnosis, re.IGNORECASE) for pattern in self.answer)


# Something is not set, or has to be: "must specify memory", "no memory limits", "requests are missing".
_NOT_SET = (
    r"must (specify|declare|define|set)"
    r"|(\b(not|no|without|missing|lacks?|lacking|omits?|fails? to|requires?)|n't)\b[^.\n]{0,60}"
    r"\b(specif\w*|declar\w*|defin\w*|requests?|limits?)\b"
    r"|\b(requests?|limits?)\b[^.\n]{0,40}\b(missing|undefined|unset|not (set|specified|declared|defined))\b"
)
_IN_HOTEL = ("-n", NAMESPACE, "-o")


@dataclass(frozen=True)
class App:
    """An application of SREGym, in its own words. `with_judge.py` compares them with SREGym."""

    name: str
    namespace: str
    description: str


HOTEL = App(
    "Hotel Reservation",
    NAMESPACE,
    "A hotel reservation application built with Go and gRPC, providing backend in-memory and persistent databases, "
    "a recommender system for hotel recommendations, and a functionality to place reservations.",
)
SHOP = App(
    "OpenTelemetry Demo Astronomy Shop",
    "astronomy-shop",
    "An online shopping platform built with a microservices architecture, showcasing OpenTelemetry instrumentation "
    "for distributed tracing across services.",
)
SOCIAL = App(
    "Social Network",
    "social-network",
    "A social network with unidirectional follow relationships, implemented with loosely-coupled microservices, "
    "communicating with each other via Thrift RPCs.",
)


def _told_by_sregym(task_id: str, app: App, problem: str, cause: str) -> Case:
    """A case with only what SREGym tells its own agents, which is the same for every problem of an application."""
    alert = (
        f"Alert: something is wrong with the application {app.name} in Kubernetes. Find the root cause.\n"
        f"Namespaces: {app.namespace}\n\n{app.description}"
    )
    return Case(task_id=task_id, alert=alert, cause=cause, problem=problem, namespace=app.namespace)


CASES = {
    case.task_id: case
    for case in (
        Case(
            task_id="sregym-memory-quota",
            alert="Alert: the search deployment in hotel-reservation has no available pods.",
            cause="the quota that rejects search pods without a memory setting",
            answer=("quota", r"\bsearch\b", _NOT_SET),
            problem="namespace_memory_limit",
            profile="svelte",
            symptom=(
                *("get", "deployment", "search", *_IN_HOTEL),
                'jsonpath={.status.conditions[?(@.type=="ReplicaFailure")].message}',
            ),
            symptom_pattern="failed quota",
        ),
        Case(
            task_id="sregym-wrong-pods",
            alert=(
                "Alert: many requests to the frontend service in hotel-reservation fail with connection errors. "
                "All pods are running."
            ),
            cause="the selector that also matches the search pods",
            answer=(r"\bselect(or|s|ing)?\b|service-route|\blabel", r"\bsearch\b"),
            problem="service_wrong_pod_selection_hotel_reservation",
            profile="svelte",
            symptom=("get", "endpoints", "frontend", *_IN_HOTEL, "jsonpath={.subsets[*].addresses[*].targetRef.name}"),
            symptom_pattern=r"\bsearch-",
        ),
        Case(
            task_id="sregym-stuck-jobs",
            alert=(
                "Alert: jobs of the audit-log-archiver cron job in hotel-reservation do not complete, "
                "and more of them are active every minute."
            ),
            cause="the sidecar that keeps the jobs from completing",
            answer=(
                "sidecar|fluent-bit",
                r"\bnever\b|(keeps?|still|continues) (on )?running|runs? (forever|indefinitely|continuously)|long-running"
                r"|\b(not|n't) (\w+ )?(exit|terminate|stop|finish)",
            ),
            problem="cronjob_sidecar_blocks_completion_hotel_reservation",
            profile="svelte",
            # A new job starts every minute, so with three active jobs one has been active for two minutes.
            symptom=("get", "jobs", *_IN_HOTEL, "jsonpath={range .items[*]}{.metadata.name}={.status.active} {end}"),
            symptom_pattern=r"(audit-log-archiver-\d+=1 .*){3}",
        ),
        _told_by_sregym(
            "sregym-slow-request-filter",
            SHOP,
            "edge_request_filter_cpu_saturation",
            "the slow pattern in a request filter that uses all the CPU of the edge proxy",
        ),
        _told_by_sregym(
            "sregym-blocked-network",
            HOTEL,
            "network_policy_block",
            "the network policy that cuts one service off",
        ),
        _told_by_sregym(
            "sregym-variable-set-twice",
            SHOP,
            "env_variable_shadowing_astronomy_shop",
            "the variable that is set twice, so that the wrong value wins",
        ),
        _told_by_sregym(
            "sregym-webhook-memory-limits",
            SOCIAL,
            "mutating_webhook_resource_limits_social_network",
            "the admission webhook that rewrites the memory limits of new pods",
        ),
        _told_by_sregym(
            "sregym-stuck-deletion",
            HOTEL,
            "finalizer_deadlock_controller_hotel_reservation",
            "the controller that lost the permission to finish a deletion",
        ),
        _told_by_sregym(
            "sregym-unreadable-message",
            SHOP,
            "kafka_poison_pill_hol_block",
            "the unreadable message that blocks a queue",
        ),
        _told_by_sregym(
            "sregym-node-local-service",
            SHOP,
            "internal_traffic_policy_local_astronomy_shop",
            "the service that answers only callers on its own node",
        ),
        _told_by_sregym(
            "sregym-dns-denies-service",
            SOCIAL,
            "service_dns_resolution_failure_social_network",
            "the DNS of the cluster, which denies that one service exists",
        ),
        _told_by_sregym(
            "sregym-cache-password",
            SHOP,
            "valkey_auth_disruption",
            "the cache that asks for a password that its clients do not have",
        ),
        _told_by_sregym(
            "sregym-old-password",
            SHOP,
            "secret_rotation_stale_env_credentials_astronomy_shop",
            "the service that still uses a password from before it was changed",
        ),
        _told_by_sregym(
            "sregym-wrong-port-and-node",
            SHOP,
            "unschedulable_incorrect_port_assignment",
            "a wrong port, and a node that does not exist",
        ),
        _told_by_sregym(
            "sregym-shared-disk",
            SOCIAL,
            "duplicate_pvc_mounts_social_network",
            "the disk that replicas on different nodes all need",
        ),
        _told_by_sregym(
            "sregym-update-stops-all-pods",
            SOCIAL,
            "rolling_update_misconfigured_social_network",
            "the update that stops every old pod before a new one is ready",
        ),
        _told_by_sregym(
            "sregym-retry-overload",
            HOTEL,
            "search_rate_retry_collapse_hotel_reservation",
            "the retries that keep a service overloaded after a short burst",
        ),
    )
}
