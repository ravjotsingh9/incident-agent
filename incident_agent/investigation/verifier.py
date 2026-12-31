"""The verifier: a second model that must read the cited evidence before it can support a diagnosis."""

from __future__ import annotations

import json
from typing import Any, Callable, Iterable

from incident_agent.investigation.diagnosis import (
    answered_handles,
    cited_handles,
    claims_no_fault,
    parse_checks,
    parse_verdict,
    readable_handles,
)
from incident_agent.investigation.environment import UNTRUSTED_RULE
from incident_agent.storage.model import evidence_order

VERIFIER_MAX_TURNS = 8

VERIFIER_SYSTEM = (
    "You are the verifier. You receive a proposed diagnosis and a frozen list of evidence. "
    "First fetch every handle the diagnosis cites with get_evidence, all in one turn. "
    "Then return exactly one word: supported when the evidence shows that cause, contradicted "
    "when it conflicts with that cause, or unresolved when it is not enough." + UNTRUSTED_RULE
)
VERIFIER_REPROMPT = "Return exactly one word: supported, contradicted, or unresolved."
VERIFIER_FETCH_PROMPT = "Read these handles with get_evidence before you answer: "
VERIFIER_CHECKS_SYSTEM = (
    "You are the verifier. You receive a proposed diagnosis and a frozen list of evidence. The diagnosis can be wrong. "
    "First fetch every handle the diagnosis cites and every handle in must_read with get_evidence, all in one turn. "
    'Then reply with one JSON object and nothing else. Its first key is "reason", one or two sentences on what the '
    "evidence shows for or against the diagnosis. Its other keys are the checks below, each answered yes or no. "
    "Answer no when the evidence does not show it." + UNTRUSTED_RULE
)
VERIFIER_NO_FAULT_RULE = (
    " This diagnosis claims that nothing is wrong. Return supported only when the metrics, logs, and recent changes are "
    "all normal. Return contradicted when any of them is abnormal or could explain the alert."
)


def verify_diagnosis(
    detail: dict[str, Any],
    evidence: list[dict[str, Any]],
    followed: Iterable[str],
    checks: dict[str, str],
    chat: Callable[[list[dict[str, Any]]], dict[str, Any]],
    run_tools: Callable[[list[dict[str, Any]], dict[str, Any], set[str]], Iterable[tuple[Any, dict[str, Any]]]],
    calls_left: Callable[[], int],
) -> tuple[str, set[str], str]:
    """Return the verdict, the handles that the verifier read, and its objection.

    `followed` holds handles it must read besides the cited ones. `chat` and `run_tools` append to
    the messages they get. A verdict of `supported` stands only after every required handle was read.
    """
    frozen = {row["id"] for row in evidence}
    cited = [*cited_handles(detail, frozen), *followed]
    required = readable_handles(cited, evidence)
    answered = answered_handles(cited, evidence)
    checks = {} if claims_no_fault(detail) else checks
    objection = ""
    pack = {
        "diagnosis": detail,
        "evidence": [{"handle": row["id"], "tool": row["tool_name"], "summary": row["summary"]} for row in evidence],
    }
    if checks:
        pack["must_read"] = sorted(required, key=evidence_order)
    system = VERIFIER_SYSTEM + (VERIFIER_NO_FAULT_RULE if claims_no_fault(detail) else "")
    if checks:
        system = VERIFIER_CHECKS_SYSTEM + "\nChecks:\n" + "\n".join(f'"{name}": {text}' for name, text in checks.items())
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(pack, sort_keys=True)},
    ]
    fetched: set[str] = set()
    reprompted = False
    for _ in range(VERIFIER_MAX_TURNS):
        if calls_left() < 1:
            # Keep the diagnosis, but never as a verified one.
            break
        reply = chat(messages)
        calls = reply.get("tool_calls") or []
        if calls:
            for _call, result in run_tools(messages, reply, frozen):
                if not result.get("refused"):
                    fetched.add(result["handle"])
            continue
        verdict = None
        if not reply.get("incomplete"):
            if checks:
                verdict, objection = parse_checks(reply.get("content"), checks)
            else:
                verdict = parse_verdict(reply.get("content"))
        unread = sorted(required - fetched, key=evidence_order) if verdict == "supported" else []
        uncited = verdict == "supported" and not answered
        if verdict and not unread and not uncited:
            return verdict, fetched, objection
        if reprompted:
            break
        reprompted = True
        again = "Reply with the JSON object that answers every check with yes or no." if checks else VERIFIER_REPROMPT
        messages.append({"role": "user", "content": VERIFIER_FETCH_PROMPT + ", ".join(unread) if unread else again})
    return "unresolved", fetched, objection
