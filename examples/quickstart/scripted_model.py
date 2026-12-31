"""Stands in for a language model, so the quickstart needs no key. It does not think: it knows the answer.

It takes the same turns as a real one: it asks for a lookup, names the evidence that it was given, and the verifier
reads that evidence. So it shows how an investigation runs, and says nothing about how good a diagnosis is.
"""

from __future__ import annotations

import json
from typing import Any, Iterator, Optional

from incident_agent.api.investigation import RoleModels, count_tokens

# What shows the cause: the tool, and what it was asked about.
SHOWS_THE_CAUSE = (("query_metrics", "orders"), ("search_logs", "orders"), ("get_recent_changes", "orders"), ("get_commit_diff", "9d4e77c"))


class ScriptedModel:
    provider = "scripted"
    model_name = "scripted-example"

    def __init__(self, role: str) -> None:
        self.role = role

    def chat(self, messages: list[dict[str, Any]], use_tools: bool = True, time_limit: Optional[float] = None) -> dict[str, Any]:
        message = {"assess": _assess, "subagent": _subagent, "lead": _lead, "verifier": _verifier}[self.role](messages, use_tools)
        return {"message": message, "usage": {"input_tokens": count_tokens(messages), "output_tokens": count_tokens([message])}}


def _assess(*_: Any) -> dict[str, Any]:
    return _say("Scripted example: web is slow and answers with errors. It depends on orders, so both are read first.")


def _subagent(*_: Any) -> dict[str, Any]:
    return _say("Scripted example: orders fails as often as web, and it was changed a few minutes before the alert.")


def _lead(messages: list[dict[str, Any]], use_tools: bool) -> dict[str, Any]:
    if use_tools:
        asked = any(message["role"] == "tool" for message in messages)
        return _say("This is enough.") if asked else _ask(("search_logs", {"service": "orders"}))
    handles = [handle for wanted in SHOWS_THE_CAUSE for tool, about, handle in _evidence(messages) if (tool, about) == wanted]
    return _say(json.dumps({
        "service": "orders",
        "symptom": "web is slow and a third of its requests fail",
        "cause_category": "bad_setting",
        "evidence": handles,
        "diagnosis": "Scripted example, not the work of a model: commit 9d4e77c lowered the database connections of orders from 20 to 2. "
        f"Orders now waits for a free connection, and web fails with it ({', '.join(handles)}).",
    }))


def _verifier(messages: list[dict[str, Any]], _: bool) -> dict[str, Any]:
    if any(message["role"] == "tool" for message in messages):
        return _say("supported")
    return _ask(*(("get_evidence", {"handle": handle}) for handle in json.loads(messages[1]["content"])["diagnosis"]["evidence"]))


def _evidence(messages: list[dict[str, Any]]) -> Iterator[tuple[str, Any, str]]:
    """The tool, the service or commit, and the handle of each result: first those of the opening, then those of its own lookups."""
    for line in messages[1]["content"].splitlines():
        if line.startswith('{"'):
            row = json.loads(line)
            yield row["tool"], row["arguments"].get("service") or row["arguments"].get("sha"), row["handle"]
    for message in messages:
        if message["role"] == "tool":
            yield message["name"], "orders", message["content"]["handle"]


def _say(content: str) -> dict[str, Any]:
    return {"role": "assistant", "content": content, "tool_calls": []}


def _ask(*calls: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    listed = [{"id": f"call_{number}", "name": name, "arguments": arguments} for number, (name, arguments) in enumerate(calls)]
    return {"role": "assistant", "content": None, "tool_calls": listed}


def models(task: dict[str, Any]) -> RoleModels:
    return RoleModels({role: ScriptedModel(role) for role in ("assess", "subagent", "lead", "verifier")})
