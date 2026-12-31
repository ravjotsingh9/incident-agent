"""The SREGym incidents that the agent can be recorded on. Each one is described only here."""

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
    """Also the name of the recording in `frozen/`."""
    alert: str
    """Only what an engineer on call would see. It names neither the fault nor the tools."""
    cause: str
    """What the diagnosis has to name, in words for a person."""
    answer: tuple[str, ...]
    """Patterns that are all in a right diagnosis. They find the usual words, not their meaning, so a person still has
    to read the diagnosis."""
    problem: str
    """The SREGym problem that makes the incident."""
    symptom: tuple[str, ...]
    """The `kubectl` command that shows the fault."""
    symptom_pattern: str
    """What the command prints when the fault can be seen."""

    @property
    def task(self) -> dict[str, Any]:
        """The task in the form that the worker gives to the agent."""
        return {"id": self.task_id, "prompt": self.alert, "service": NAMESPACE, "namespaces": [NAMESPACE]}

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

CASES = {
    case.task_id: case
    for case in (
        Case(
            task_id="sregym-memory-quota",
            alert="Alert: the search deployment in hotel-reservation has no available pods.",
            cause="the quota that rejects search pods without a memory setting",
            answer=("quota", r"\bsearch\b", _NOT_SET),
            problem="namespace_memory_limit",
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
            # A new job starts every minute, so with three active jobs one has been active for two minutes.
            symptom=("get", "jobs", *_IN_HOTEL, "jsonpath={range .items[*]}{.metadata.name}={.status.active} {end}"),
            symptom_pattern=r"(audit-log-archiver-\d+=1 .*){3}",
        ),
    )
}
