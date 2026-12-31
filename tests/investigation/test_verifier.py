"""The rule for a supported verdict, without a runtime or a store."""

from __future__ import annotations

import json
from typing import Any

import pytest

from incident_agent.investigation.verifier import VERIFIER_FETCH_PROMPT, VERIFIER_MAX_TURNS, verify_diagnosis

EVIDENCE = [{"id": f"ev-{number}", "tool_name": "search_logs", "summary": "s", "payload": {}} for number in (1, 2, 10)]
CHECKS = {"explains": "Does the evidence show this cause?"}


def fetch(*handles: str) -> dict[str, Any]:
    return {"tool_calls": [{"handle": handle} for handle in handles]}


def say(content: str) -> dict[str, Any]:
    return {"content": content}


def verify(*replies: Any, cited: tuple[str, ...] = ("ev-10", "ev-2"), calls: int = 99, **options: Any) -> tuple[Any, list[str]]:
    sent: list[str] = []
    waiting = list(replies)

    def chat(messages: list[dict[str, Any]]) -> dict[str, Any]:
        sent.append(messages[-1]["content"])
        return waiting.pop(0) if len(waiting) > 1 else waiting[0]

    def run_tools(messages: Any, reply: dict[str, Any], frozen: set[str]) -> list[tuple[Any, dict[str, Any]]]:
        return [(call, {**call, "refused": call["handle"] not in frozen}) for call in reply["tool_calls"]]

    detail = {"service": "catalog", "diagnosis": "d", "evidence": list(cited)}
    arguments = {"evidence": EVIDENCE, "followed": [], "checks": {}, **options}
    return verify_diagnosis(detail, chat=chat, run_tools=run_tools, calls_left=lambda: calls - len(sent), **arguments), sent


def test_support_needs_every_required_handle() -> None:
    assert verify(fetch("ev-2", "ev-10"), say("supported"))[0] == ("supported", {"ev-2", "ev-10"}, "")
    result, sent = verify(say("supported"), say("supported"))
    assert result == ("unresolved", set(), "") and sent[1] == VERIFIER_FETCH_PROMPT + "ev-2, ev-10"
    assert verify(fetch("ev-2", "ev-10"), say("supported"), followed=["ev-1"])[0][0] == "unresolved"
    assert verify(fetch("ev-99"), say("supported"), cited=("ev-99",))[0] == ("unresolved", set(), "")


REJECTED = {"source": "metrics", "error": "query rejected: parse error"}


@pytest.mark.parametrize("payload", [REJECTED, {"refused": True, "error": "not allowed"}, {"degraded": True, "error": "down"}])
def test_support_needs_an_answer_among_what_was_read(payload: dict[str, Any]) -> None:
    evidence = [{**EVIDENCE[0], "payload": payload}, EVIDENCE[1]]
    assert verify(fetch("ev-1"), say("supported"), cited=("ev-1",), evidence=evidence)[0] == ("unresolved", {"ev-1"}, "")
    assert verify(fetch("ev-1", "ev-2"), say("supported"), cited=("ev-1", "ev-2"), evidence=evidence)[0][0] == "supported"


def test_the_verifier_still_reads_a_failed_query_and_a_missing_object() -> None:
    evidence = [{**EVIDENCE[0], "payload": REJECTED}, {**EVIDENCE[1], "payload": {"not_found": True, "error": "no such pod"}}]
    cited = ("ev-1", "ev-2")
    assert verify(fetch("ev-2"), say("supported"), cited=cited, evidence=evidence)[0][0] == "unresolved"
    assert verify(fetch("ev-1"), say("supported"), cited=cited, evidence=evidence)[0][0] == "unresolved"
    assert verify(fetch("ev-1", "ev-2"), say("supported"), cited=cited, evidence=evidence)[0][0] == "supported"


def test_other_verdicts_need_no_reading() -> None:
    assert verify(say("contradicted"))[0] == ("contradicted", set(), "")


@pytest.mark.parametrize(("calls", "expected"), [(2, 2), (99, VERIFIER_MAX_TURNS)])
def test_the_loop_ends_at_the_call_cap_or_the_turn_cap(calls: int, expected: int) -> None:
    result, sent = verify(fetch("ev-2", "ev-10"), calls=calls)
    assert result[0] == "unresolved" and len(sent) == expected


def test_a_failed_check_returns_its_objection() -> None:
    answer = json.dumps({"reason": "The logs show another cause.", "explains": "no"})
    result, sent = verify(fetch("ev-2", "ev-10"), say(answer), checks=CHECKS)
    assert result[0] == "contradicted" and "another cause" in result[2]
    assert json.loads(sent[0])["must_read"] == ["ev-2", "ev-10"]
