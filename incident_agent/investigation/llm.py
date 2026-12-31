"""Live LLM provider adapter. A replay never calls it."""

from __future__ import annotations

import http.client
import json
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from typing import Any, Callable, Optional

from incident_agent.investigation.environment import Environment, environment_of
from incident_agent.shared.config import (
    ROLE_MODELS,
    check_number_settings,
    missing_credentials,
    provider_settings,
    role_model,
    whole_setting,
)
from incident_agent.shared.system import load_system


class MissingCredentials(RuntimeError):
    """Hosted provider credentials are absent; fail closed before any model call."""


class ProviderFailed(RuntimeError):
    """Rate limit, timeout, or provider error after retries."""

    def __init__(self, message: str, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


class TransportError(RuntimeError):
    """The provider answered with an HTTP error, or gave no complete reply (`status` is None)."""

    def __init__(self, message: str, status: Optional[int] = None, retry_after: Optional[str] = None) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class ModelDeadline(RuntimeError):
    """The caller's time limit ended before the provider answered."""


Transport = Callable[[str, dict[str, str], dict[str, Any], float], dict[str, Any]]

# One shared window for every role, unless LLM_REQUESTS_PER_MINUTE is set. A request is counted when it is allowed to leave.
MODEL_REQUESTS_PER_MINUTE = 10
_REQUEST_WINDOW_SECONDS = 60.0
# A model that thinks before it answers can need more than a minute for a long prompt. Nothing arrives until it is done.
REQUEST_SECONDS = 180.0
RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 504, 529})
# Anthropic counts thinking as output, so a small limit can end a reply before any text.
ANTHROPIC_MAX_TOKENS = 8000


class RequestRateLimiter:
    """Sliding window that caps model API requests across all roles in this process.

    `total` also ends the process's requests for good, retries included.
    """

    def __init__(
        self,
        limit: int = MODEL_REQUESTS_PER_MINUTE,
        window_seconds: float = _REQUEST_WINDOW_SECONDS,
        total: Optional[int] = None,
    ) -> None:
        self.limit = limit
        self.total = total
        self.sent = 0
        self.window_seconds = window_seconds
        self._sent_at: deque[float] = deque()
        self._lock = threading.Lock()

    def acquire(self, deadline: Optional[float] = None) -> None:
        while True:
            wait = 0.0
            with self._lock:
                if self.total is not None and self.sent >= self.total:
                    raise ProviderFailed(f"the limit of {self.total} model requests is used up", retryable=False)
                now = time.monotonic()
                cutoff = now - self.window_seconds
                while self._sent_at and self._sent_at[0] <= cutoff:
                    self._sent_at.popleft()
                if len(self._sent_at) < self.limit:
                    self._sent_at.append(now)
                    self.sent += 1
                    return
                wait = self.window_seconds - (now - self._sent_at[0])
            _sleep_within(max(wait, 0.001), deadline)


def _sleep_within(seconds: float, deadline: Optional[float]) -> None:
    if deadline is not None and time.monotonic() + seconds > deadline:
        raise ModelDeadline("the time limit ends before the next model request can be sent")
    time.sleep(seconds)


def requests_per_minute() -> int:
    return whole_setting("LLM_REQUESTS_PER_MINUTE", MODEL_REQUESTS_PER_MINUTE, least=1)


def check_limits() -> None:
    """Read every number that a run uses, so a wrong one ends the start and not each attempt of an investigation."""
    check_number_settings()
    requests_per_minute()


# Built at the first request, because a service reads its `.env` file after this import.
_MODEL_REQUEST_LIMITER: Optional[RequestRateLimiter] = None
_LIMITER_LOCK = threading.Lock()


def shared_limiter() -> RequestRateLimiter:
    """The one limiter of this process. Two would let twice as many requests leave."""
    global _MODEL_REQUEST_LIMITER
    with _LIMITER_LOCK:
        if _MODEL_REQUEST_LIMITER is None:
            _MODEL_REQUEST_LIMITER = RequestRateLimiter(limit=requests_per_minute())
        return _MODEL_REQUEST_LIMITER


def count_tokens(payload: Any) -> int:
    return max(1, len(str(payload).split()))


class LiveLLMAdapter:
    """OpenAI-compatible and Anthropic chat adapter with retries and cost accounting."""

    # `chat` takes `before_request`. A model without this mark is counted once for each `chat`.
    reports_requests = True

    def __init__(
        self,
        role: str = "lead",
        provider: Optional[str] = None,
        transport: Optional[Transport] = None,
        max_retries: int = 2,
        timeout: float = REQUEST_SECONDS,
        environment: Optional[Environment] = None,
        rate_limiter: Optional[RequestRateLimiter] = None,
    ) -> None:
        self.role = role
        self.rate_limiter = rate_limiter
        self.environment = environment or environment_of(load_system())
        self.settings = provider_settings(provider)
        self.provider = self.settings["provider"] or "openai"
        self.model_name = role_model(role, self.provider)
        self.transport = transport or default_transport
        self.max_retries = max_retries
        self.timeout = timeout
        self.calls = 0

    def ensure_credentials(self) -> None:
        reason = missing_credentials(self.provider)
        if reason:
            raise MissingCredentials(reason)

    def chat(
        self,
        messages: list[dict[str, Any]],
        use_tools: bool = True,
        time_limit: Optional[float] = None,
        before_request: Optional[Callable[[], None]] = None,
    ) -> dict[str, Any]:
        """Send one request. `use_tools=False` keeps the tool list but forbids a call.

        `before_request` runs before each request, a retry too. It raises to refuse the request.
        It belongs to one call, because several investigations can share this adapter.
        """
        self.ensure_credentials()
        deadline = None if time_limit is None else time.monotonic() + time_limit
        delay = 1.0
        for attempt in range(self.max_retries + 1):
            if before_request is not None:
                before_request()
            (self.rate_limiter or shared_limiter()).acquire(deadline)
            timeout = self.timeout
            if deadline is not None:
                timeout = min(timeout, deadline - time.monotonic())
                if timeout <= 0:
                    raise ModelDeadline("the time limit ended before the model request")
            try:
                self.calls += 1
                raw = self.transport(self._url(), self._headers(), self._request_payload(messages, use_tools), timeout)
                return self._normalize(raw, messages)
            except Exception as exc:  # noqa: BLE001 - adapter maps provider failures
                if deadline is not None and time.monotonic() >= deadline:
                    raise ModelDeadline("the time limit ended during the model request") from exc
                retryable = _is_retryable(exc)
                if not retryable or attempt >= self.max_retries:
                    # Name the model, so an unavailable one is clear to the operator.
                    raise ProviderFailed(
                        f"{self.provider} model {self.model_name}: {exc}", retryable=retryable
                    ) from exc
                _sleep_within(max(delay, _seconds(getattr(exc, "retry_after", None))), deadline)
                delay *= 2
        raise ProviderFailed(f"{self.provider} model {self.model_name}: no request was sent")

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        key = self.settings.get("api_key")
        if self.provider == "anthropic":
            if key:
                headers["x-api-key"] = key
            headers["anthropic-version"] = "2023-06-01"
        elif key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _url(self) -> str:
        base = (self.settings.get("base_url") or "").rstrip("/")
        if self.provider == "anthropic":
            return f"{base}/v1/messages"
        return f"{base}/chat/completions"

    def _tools(self) -> list[dict[str, Any]]:
        return self.environment.schemas(verifier=self.role == "verifier")

    def _request_payload(self, messages: list[dict[str, Any]], use_tools: bool = True) -> dict[str, Any]:
        if self.provider == "anthropic":
            return self._anthropic_payload(messages, use_tools)
        payload: dict[str, Any] = {
            "model": self.model_name,
            "messages": [_openai_message(message) for message in messages],
            "tools": self._tools(),
        }
        if not use_tools:
            payload["tool_choice"] = "none"
        if self.provider == "openai" and self.model_name.startswith("gpt-6"):
            # Chat Completions accepts tools on these models only without reasoning.
            payload["reasoning_effort"] = "none"
        return payload

    def _anthropic_payload(self, messages: list[dict[str, Any]], use_tools: bool) -> dict[str, Any]:
        """System and tools never change inside one conversation, so thinking stays valid."""
        system = ""
        converted: list[dict[str, Any]] = []
        for message in messages:
            role = message.get("role")
            if role == "system":
                system = str(message.get("content") or "")
                continue
            if role == "assistant":
                converted.append({"role": "assistant", "content": _anthropic_assistant(message)})
                continue
            if role == "tool":
                block = {
                    "type": "tool_result",
                    "tool_use_id": message.get("tool_call_id") or "call_live",
                    "content": _message_content(message.get("content")) or "",
                }
            else:
                block = {"type": "text", "text": str(message.get("content") or "")}
            # Every tool result for one assistant turn must arrive in the next user turn.
            if converted and converted[-1]["role"] == "user":
                converted[-1]["content"].append(block)
            else:
                converted.append({"role": "user", "content": [block]})
        payload = {
            "model": self.model_name,
            "max_tokens": ANTHROPIC_MAX_TOKENS,
            "system": system,
            "messages": converted,
            "tools": [
                {
                    "name": tool["function"]["name"],
                    "description": tool["function"]["description"],
                    "input_schema": tool["function"]["parameters"],
                }
                for tool in self._tools()
            ],
        }
        if not use_tools:
            payload["tool_choice"] = {"type": "none"}
        return payload

    def _normalize(self, raw: dict[str, Any], messages: list[dict[str, Any]]) -> dict[str, Any]:
        usage = raw.get("usage") or {}
        message = _anthropic_reply(raw) if self.provider == "anthropic" else _openai_reply(raw)
        if message.get("incomplete"):
            # A cut-off reply can hold a cut-off tool call.
            message["tool_calls"] = []
        incoming = _reported(usage, "prompt_tokens", "input_tokens")
        outgoing = _reported(usage, "completion_tokens", "output_tokens")
        counted = {
            "input_tokens": count_tokens(messages) if incoming is None else int(incoming),
            "output_tokens": count_tokens([message]) if outgoing is None else int(outgoing),
        }
        return {"message": message, "usage": counted}


def _reported(usage: dict[str, Any], *names: str) -> Any:
    """The first count the provider gave. Zero is a count; only a missing one is estimated."""
    return next((usage[name] for name in names if usage.get(name) is not None), None)


def _is_retryable(exc: Exception) -> bool:
    if isinstance(exc, TransportError):
        return exc.status is None or exc.status in RETRYABLE_STATUSES
    return isinstance(exc, (TimeoutError, ConnectionError))


def _seconds(value: Any) -> float:
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return 0.0


def _anthropic_reply(raw: dict[str, Any]) -> dict[str, Any]:
    blocks = raw.get("content") or []
    message: dict[str, Any] = {
        "role": "assistant",
        "content": "".join(block.get("text") or "" for block in blocks if block.get("type") == "text"),
        "tool_calls": [
            {"id": block.get("id") or "call_live", "name": block.get("name"), "arguments": block.get("input") or {}}
            for block in blocks
            if block.get("type") == "tool_use"
        ],
    }
    if any(block.get("type") in {"thinking", "redacted_thinking"} for block in blocks):
        # Thinking blocks must go back exactly as they came.
        message["provider_content"] = blocks
    if raw.get("stop_reason") == "max_tokens":
        message["incomplete"] = "length"
    return message


def _anthropic_assistant(message: dict[str, Any]) -> list[dict[str, Any]]:
    if message.get("provider_content") and not message.get("incomplete"):
        return message["provider_content"]
    blocks: list[dict[str, Any]] = []
    calls = message.get("tool_calls") or []
    if message.get("content") or not calls:
        blocks.append({"type": "text", "text": str(message.get("content") or "(no reply)")})
    for call in calls:
        blocks.append(
            {
                "type": "tool_use",
                "id": call.get("id") or "call_live",
                "name": call.get("name"),
                "input": call.get("arguments") or {},
            }
        )
    return blocks


def _openai_reply(raw: dict[str, Any]) -> dict[str, Any]:
    """Only the structured tool_calls field makes a tool call. Text stays text."""
    choice = (raw.get("choices") or [{}])[0]
    reply = choice.get("message") or {}
    tool_calls = []
    for call in reply.get("tool_calls") or []:
        function = call.get("function") or {}
        arguments = function.get("arguments") or "{}"
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except json.JSONDecodeError:
                arguments = {"invalid_json": arguments}
        normalized = {"id": call.get("id") or "call_live", "name": function.get("name"), "arguments": arguments}
        if call.get("extra_content"):
            normalized["extra_content"] = call["extra_content"]
        tool_calls.append(normalized)
    message = {"role": "assistant", "content": reply.get("content"), "tool_calls": tool_calls}
    if reply.get("extra_content"):
        message["extra_content"] = reply["extra_content"]
    if choice.get("finish_reason") == "length":
        message["incomplete"] = "length"
    return message


def default_transport(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace").strip()
        except Exception:  # noqa: BLE001
            detail = ""
        message = f"provider HTTP {exc.code}"
        if detail:
            message = f"{message}: {detail[:300]}"
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
        raise TransportError(message, exc.code, retry_after) from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise TimeoutError(f"provider timeout: {exc.reason}") from exc
        raise TransportError(f"provider unreachable: {exc.reason}") from exc
    except http.client.InvalidURL:
        # A wrong setting, which a retry cannot repair.
        raise
    except http.client.HTTPException as exc:
        raise TransportError(f"provider reply was cut off or malformed: {type(exc).__name__}") from exc
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TransportError(f"provider reply of {len(body)} bytes is not valid JSON") from exc


def _openai_message(message: dict[str, Any]) -> dict[str, Any]:
    item = {"role": message.get("role") or "user", "content": _message_content(message.get("content"))}
    if message.get("tool_calls"):
        item["tool_calls"] = [_openai_tool_call(call) for call in message["tool_calls"]]
    elif item["role"] == "assistant" and not item["content"]:
        item["content"] = "(no reply)"
    if message.get("tool_call_id"):
        item["tool_call_id"] = message["tool_call_id"]
    if message.get("extra_content"):
        item["extra_content"] = message["extra_content"]
    return item


def _message_content(content: Any) -> Any:
    if content is None or isinstance(content, str):
        return content
    return json.dumps(content, default=str)


def _openai_tool_call(call: dict[str, Any]) -> dict[str, Any]:
    arguments = call.get("arguments", {})
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments or {}, default=str)
    item = {
        "id": call.get("id") or "call_live",
        "type": "function",
        "function": {
            "name": call.get("name"),
            "arguments": arguments,
        },
    }
    if call.get("extra_content"):
        item["extra_content"] = call["extra_content"]
    return item


class RoleModels:
    """One adapter for each role. There is no shared current role to change."""

    def __init__(self, adapters: dict[str, Any]) -> None:
        self.adapters = adapters

    def for_role(self, role: str) -> Any:
        return self.adapters[role]


def live_models(
    environment: Optional[Environment] = None, rate_limiter: Optional[RequestRateLimiter] = None
) -> RoleModels:
    """One live adapter for each role. They share the process limiter unless another is given.

    Without an environment, they use the one of the configured system.
    """
    environment = environment or environment_of(load_system())
    return RoleModels(
        {role: LiveLLMAdapter(role, environment=environment, rate_limiter=rate_limiter) for role in ROLE_MODELS}
    )
