"""Stored tool results, read again by handle. Every run has this toolset, and the verifier has only this one."""

from __future__ import annotations

import json
from typing import Any, Optional

from incident_agent.storage.store import Store
from incident_agent.tools.base import Tool, ToolContext, ToolError, Toolset, tool_schema

# Characters of one tool result that the model receives. get_evidence pages the rest.
RESULT_LIMIT = 4000
SUMMARY_LIMIT = 300

# get_evidence cannot be called without a handle.
EVIDENCE_PARAMETERS = tool_schema(
    ["handle"],
    handle={
        "type": "string",
        "description": "Evidence handle already returned by a prior tool result, such as ev-1.",
    },
    offset={"type": "integer", "description": "First character to read. Use next_offset from a truncated result."},
)


def read_evidence(store: Optional[Store], investigation_id: Optional[str], handle: str, offset: Any = 0) -> dict[str, Any]:
    """One page of a stored result. Every environment reads evidence the same way."""
    if store is None or not investigation_id:
        raise ToolError("evidence store is not available")
    if isinstance(offset, bool) or not isinstance(offset, (int, float)) or offset < 0:
        raise ToolError("offset must be a number from 0")
    row = store.get_evidence(investigation_id, str(handle))
    if row is None:
        raise ToolError(f"missing evidence handle {handle}")
    return {
        "handle": row["id"],
        "tool": row["tool_name"],
        "arguments": row.get("args") or {},
        **page(row.get("payload"), int(offset)),
    }


def result_text(result: Any) -> str:
    return json.dumps(result, sort_keys=True, default=str)


def summarize(result: Any) -> str:
    text = result_text(result)
    return text if len(text) <= SUMMARY_LIMIT else text[:SUMMARY_LIMIT] + "… (summary)"


def page(result: Any, offset: int = 0) -> dict[str, Any]:
    """One readable page of a result. A cut page says so and says where the next one starts."""
    text = result_text(result)
    if offset == 0 and len(text) <= RESULT_LIMIT:
        return {"result": result}
    end = min(offset + RESULT_LIMIT, len(text))
    body = {"result": text[offset:end], "offset": offset, "total_chars": len(text), "truncated": end < len(text)}
    if end < len(text):
        body["next_offset"] = end
        body["note"] = f"Truncated. Call get_evidence with this handle and offset {end} for the rest."
    return body


def _get_evidence(context: ToolContext, handle: str, offset: Any = 0) -> dict[str, Any]:
    return read_evidence(context.store, context.investigation_id, handle, offset)


GET_EVIDENCE = Tool(
    name="get_evidence",
    description="Read a stored tool result again by handle. Use offset to read past a truncated page.",
    parameters=EVIDENCE_PARAMETERS,
    source="",
    run=_get_evidence,
)
TOOLSET = Toolset("evidence", "Tool results that this investigation stored.", (GET_EVIDENCE,))
