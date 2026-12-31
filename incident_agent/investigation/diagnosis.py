"""Pure rules for reading model output: diagnosis shape, citations, and confidence."""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Iterable, Optional

from incident_agent.shared.system import UNKNOWN_CAUSE

VERDICTS = ("supported", "contradicted", "unresolved")
FINDING_TOOL = "subagent"
_HANDLE = re.compile(r"\bev-\d+\b")
_WORD = re.compile(r"[A-Za-z]{2,}")
# An object at fault that is no object, such as none, n/a, or deployment/unknown.
_NO_OBJECT = re.compile(r"(?:[a-z]+/)?(?:none|null|nil|nothing|unknown|n/?a|no(?: \w+)? (?:object|fault|component|service|issue)\b.*)")
_NOT_IDENTIFIED = re.compile(r"(?:[a-z]+/)?(?:null|nil|unknown|n/?a)")

# Confidence weights. They are a rule about recorded facts, not a model score.
BASE_CONFIDENCE = 0.5
FETCHED_WEIGHT = 0.3
SOURCES_WEIGHT = 0.2
SOURCES_FOR_FULL_WEIGHT = 3
DEGRADED_PENALTY = 0.2


def usable_text(message: dict[str, Any]) -> str:
    """Return the reply text, or an empty string for a fragment or a cut-off reply."""
    if message.get("incomplete"):
        return ""
    text = str(message.get("content") or "").strip()
    if not text or text[0] in ",}]:;" or len(_WORD.findall(text)) < 3:
        return ""
    return text


def _json_object(text: str) -> Optional[dict[str, Any]]:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        payload = json.loads(text[start : end + 1])
    except (json.JSONDecodeError, RecursionError):
        return None
    return payload if isinstance(payload, dict) else None


def parse_diagnosis(
    message: dict[str, Any], categories: tuple[str, ...], namespaces_of: Optional[Callable[[str], set[str]]] = None
) -> Optional[dict[str, Any]]:
    """Read the lead's structured diagnosis. Returns None when it is not usable.

    An environment without categories stores `unknown`, which selects no playbook. `namespaces_of` is given when
    objects have a namespace, and returns those in which an object was read. Any other is stored as empty, and
    selects no playbook.
    """
    payload = _json_object(usable_text(message))
    if payload is None:
        return None
    if not categories:
        payload["cause_category"] = UNKNOWN_CAUSE
    fields = {name: payload.get(name) for name in ("service", "symptom", "cause_category", "diagnosis")}
    if not all(isinstance(value, str) and value.strip() for value in fields.values()):
        return None
    detail: dict[str, Any] = {name: str(value).strip() for name, value in fields.items()}
    detail["service"] = detail["service"].lower()
    detail["cause_category"] = detail["cause_category"].lower()
    if detail["cause_category"] not in (categories or (UNKNOWN_CAUSE,)) or not usable_text({"content": detail["diagnosis"]}):
        return None
    named = payload.get("evidence")
    listed = [str(item) for item in named] if isinstance(named, list) else []
    text = " ".join([*listed, detail["diagnosis"], detail["symptom"]])
    detail["evidence"] = list(dict.fromkeys(_HANDLE.findall(text)))
    if namespaces_of is not None:
        namespace = payload.get("namespace")
        namespace = namespace.strip().lower() if isinstance(namespace, str) else ""
        detail["namespace"] = namespace if namespace in namespaces_of(detail["service"]) else ""
    return detail


def cited_handles(detail: Optional[dict[str, Any]], stored: Iterable[str]) -> list[str]:
    """Only handles that the diagnosis names and the store holds."""
    known = set(stored)
    return [handle for handle in (detail or {}).get("evidence") or [] if handle in known]


def names_no_fault(detail: dict[str, Any]) -> bool:
    """Whether the diagnosis says that nothing is at fault, or names no object."""
    return bool(_NO_OBJECT.fullmatch(detail["service"].strip(" .")))


def claims_no_fault(detail: dict[str, Any]) -> bool:
    """Whether the diagnosis says that nothing is at fault. An unknown object is not that claim."""
    return names_no_fault(detail) and not _NOT_IDENTIFIED.fullmatch(detail["service"].strip(" ."))


def unread_checks(
    checks: Iterable[str], read: set[str], evidence: Iterable[dict[str, Any]], service: str
) -> list[str]:
    """The tools with no complete answer about the service among the handles that were read.

    A filtered lookup is not complete, because the filter can hide the fault.
    """
    answered = {
        row["tool_name"]
        for row in evidence
        if row["id"] in read
        and isinstance(row.get("payload"), dict)
        and not _is_empty(row["payload"])
        and not (row.get("args") or {}).get("query")
        and (row.get("args") or {}).get("service", service) == service
    }
    return [name for name in checks if name not in answered]


def answered_handles(cited: Iterable[str], evidence: Iterable[dict[str, Any]]) -> set[str]:
    """The cited handles whose source answered. An outage, a rejected query, or a refused call shows nothing about the cause.

    An object that is not found is an answer, because a missing object can be the cause.
    """
    return set(cited) & {row["id"] for row in evidence if not _is_empty(row.get("payload")) or _is_missing(row["payload"])}


def readable_handles(cited: Iterable[str], evidence: Iterable[dict[str, Any]]) -> set[str]:
    """The cited handles that the verifier must read: all but outages. So it also sees that a cited query failed."""
    return set(cited) & {row["id"] for row in evidence if not (isinstance(row.get("payload"), dict) and row["payload"].get("degraded"))}


def parse_verdict(content: Any) -> Optional[str]:
    text = str(content or "").strip().lower().strip(" .!?:;*\"'`")
    if text in {"not supported", "unsupported"}:
        return "unresolved"
    return text if text in VERDICTS else None


def parse_checks(content: Any, checks: Iterable[str]) -> tuple[Optional[str], str]:
    """The verdict that follows from the answer to each check, and the reason given.

    The model answers the checks. It never states the verdict, so one failed check cannot be talked away.
    """
    payload = _json_object(str(content or ""))
    if payload is None:
        return None, ""
    answers = [str(payload.get(name)).strip().lower().strip(".") for name in checks]
    reason = " ".join(str(payload.get("reason") or "").split())[:500]
    if any(answer in {"no", "false"} for answer in answers):
        return "contradicted", reason
    return ("supported", reason) if all(answer in {"yes", "true"} for answer in answers) else (None, reason)


def confidence_from(
    cited: list[str],
    fetched: Iterable[str],
    evidence: list[dict[str, Any]],
    degraded: Iterable[str],
) -> tuple[float, dict[str, Any]]:
    """Compute the evidence score from facts the runtime recorded. The model never supplies it. It is no probability."""
    seen = set(fetched) & set(cited)
    by_handle = {row["id"]: row for row in evidence}
    # A finding is model text about other evidence, so it is not another source.
    sources = {
        by_handle[handle]["tool_name"]
        for handle in cited
        if handle in by_handle
        and by_handle[handle]["tool_name"] != FINDING_TOOL
        and not _is_empty(by_handle[handle].get("payload"))
    }
    missing = sorted(set(degraded))
    facts = {
        "cited": len(cited),
        "cited_fetched_by_verifier": len(seen),
        "sources": sorted(sources),
        "degraded_sources": missing,
    }
    if not cited:
        return 0.0, facts
    score = BASE_CONFIDENCE + FETCHED_WEIGHT * len(seen) / len(cited)
    score += SOURCES_WEIGHT * min(len(sources), SOURCES_FOR_FULL_WEIGHT) / SOURCES_FOR_FULL_WEIGHT
    score -= DEGRADED_PENALTY if missing else 0.0
    return round(max(0.0, min(score, 1.0)), 2), facts


def _is_empty(payload: Any) -> bool:
    """Whether a lookup brought no data: its source was down, it failed, it was refused, or it found nothing by that name."""
    return isinstance(payload, dict) and any(payload.get(name) for name in ("degraded", "error", "not_found"))


def _is_missing(payload: dict[str, Any]) -> bool:
    return bool(payload.get("not_found")) and not payload.get("degraded")


def diagnosis_text(detail: dict[str, Any], degraded: Iterable[str]) -> str:
    missing = sorted(set(degraded))
    suffix = f" Missing source: {', '.join(missing)}." if missing else ""
    return detail["diagnosis"] + suffix
