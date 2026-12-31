"""Where the answers to model and tool calls come from: a live model and real tools, or a recording."""

from __future__ import annotations

import sys
import time
from typing import Any, Callable, Optional

from incident_agent.investigation.budget import BudgetExceeded, BudgetTracker
from incident_agent.investigation.llm import ModelDeadline
from incident_agent.investigation.spans import model_name


class Answers:
    """With a session, FreezeReplay answers every call. With `replay` alone, the given model and tools answer without a clock."""

    def __init__(self, session: Any, replay: bool, budget: BudgetTracker, before_request: Callable[[], None]) -> None:
        self.session = session
        self.replay = replay
        self.budget = budget
        self.before_request = before_request

    def reply(
        self, model: Any, messages: list[dict[str, Any]], use_tools: bool, deadline: Optional[float]
    ) -> dict[str, Any]:
        if self.session is not None:
            return self._recorded_reply(model, messages)
        if self.replay:
            # Any model run with `replay=True` takes only the messages.
            return model.chat(messages)
        overall = self.budget.deadline()
        limit = overall if deadline is None else min(deadline, overall)
        options: dict[str, Any] = {"use_tools": use_tools, "time_limit": max(limit - time.monotonic(), 0.0)}
        if self.reports_requests(model):
            options["before_request"] = self.before_request
        try:
            return model.chat(messages, **options)
        except ModelDeadline as exc:
            if limit == overall:
                raise BudgetExceeded(self.budget.time_cap_reason()) from exc
            raise

    def _recorded_reply(self, model: Any, messages: list[dict[str, Any]]) -> dict[str, Any]:
        """The recorded reply. The model only gives its name, so a changed model fails the replay."""
        fixture = self.session.serve("llm", {"model": model_name(model), "input_messages": messages})
        output = fixture.get("output_messages")
        if not isinstance(output, list) or not output:
            self.session.fail("frozen-run miss: the recorded model call has no output")
        return {"message": output[0], "usage": fixture.get("usage") or {}}

    def reports_requests(self, model: Any) -> bool:
        """A live adapter reports each request, so a retry counts too. Replay passes only the messages."""
        return not self.replay and getattr(model, "reports_requests", False)

    def tool_result(self, call: dict[str, Any], run: Callable[[dict[str, Any]], Any]) -> Any:
        if self.session is not None:
            return self.session.serve_tool(call["name"], call["arguments"])
        return run(call)

    def skip_recorded(self, name: str, arguments: Any) -> None:
        """Step a frozen run past a call that this code refuses. A live runner never sees it."""
        if self.session is not None:
            self.session.serve_tool(name, arguments)


def active_session() -> Optional[Any]:
    """The FreezeReplay session of this context. None is active unless the caller loaded FreezeReplay."""
    replay = sys.modules.get("freezereplay.replay")
    return replay.active_session() if replay else None
