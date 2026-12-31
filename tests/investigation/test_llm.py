"""Provider adapter: payloads, normalization, retries, limits, and defaults."""

from __future__ import annotations

import io
import json
import socket
import threading
import time
import urllib.error
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from opentelemetry.sdk.trace import TracerProvider

from incident_agent.investigation import llm as module
from incident_agent.investigation.budget import BudgetExceeded
from incident_agent.investigation.investigation import InvestigationRuntime, local_task
from incident_agent.investigation.llm import LiveLLMAdapter, MissingCredentials, ModelDeadline, ProviderFailed, RequestRateLimiter, TransportError
from incident_agent.shared.config import DEFAULT_MODELS, ROLE_MODELS, cost_cap_state, missing_credentials
from incident_agent.shared.tracing import inject_headers
from incident_agent.storage.model import LeaseLost
from incident_agent.storage.store import MemoryStore
from tests.sample_system import LIBRARY_APP

MESSAGES = [
    {"role": "system", "content": "rules"},
    {"role": "user", "content": "alert"},
    {"role": "assistant", "content": None, "tool_calls": [{"id": "a", "name": "search_logs", "arguments": {"service": "records"}}, {"id": "b", "name": "get_exceptions", "arguments": {}}]},
    {"role": "tool", "tool_call_id": "a", "name": "search_logs", "content": {"records": []}},
    {"role": "tool", "tool_call_id": "b", "name": "get_exceptions", "content": {"records": []}},
    {"role": "user", "content": "now answer"},
]


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_MODEL_REQUEST_LIMITER", RequestRateLimiter(limit=10_000))
    monkeypatch.setattr(module.time, "sleep", lambda _: None)


def adapter(monkeypatch: pytest.MonkeyPatch, provider: str, reply: Any, role: str = "lead") -> tuple[LiveLLMAdapter, list[Any]]:
    for name in ("OPENAI", "ANTHROPIC", "XAI", "GEMINI"):
        monkeypatch.setenv(f"{name}_API_KEY", "test-only")
    sent: list[Any] = []

    def transport(url: str, headers: Any, payload: Any, timeout: float) -> Any:
        sent.append({"url": url, "headers": headers, "payload": payload, "timeout": timeout})
        answer = reply[min(len(sent), len(reply)) - 1] if isinstance(reply, list) else reply
        if isinstance(answer, Exception):
            raise answer
        return answer

    return LiveLLMAdapter(role, provider=provider, transport=transport), sent


def openai(message: Any, finish: str = "stop") -> dict[str, Any]:
    return {"choices": [{"message": message, "finish_reason": finish}], "usage": {"prompt_tokens": 7, "completion_tokens": 3}}


def error(status: int, retry_after: Any = None) -> Exception:
    return TransportError(f"provider HTTP {status}", status, retry_after)


def test_a_model_that_thinks_gets_more_than_a_minute(monkeypatch: pytest.MonkeyPatch) -> None:
    model, sent = adapter(monkeypatch, "gemini", openai({"content": "ok"}), role="verifier")
    model.chat(MESSAGES)
    # The verifier of a live run did not answer within 45 seconds, three times in a row.
    assert sent[0]["timeout"] == 180
    model.chat(MESSAGES, time_limit=20)
    assert sent[1]["timeout"] <= 20, "the time limit of a phase still counts"


def test_only_structured_calls_become_tool_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    text = json.dumps({"tool_calls": [{"name": "search_logs", "arguments": {"service": "records"}}]})
    model, _ = adapter(monkeypatch, "openai", openai({"content": text}))
    message = model.chat(MESSAGES)["message"]
    assert message["tool_calls"] == [] and message["content"] == text
    call = {"id": "c", "function": {"name": "search_logs", "arguments": '{"service": "records"}'}, "extra_content": {"google": {"thought_signature": "s"}}}
    model, _ = adapter(monkeypatch, "gemini", openai({"content": None, "tool_calls": [call]}))
    reply = model.chat(MESSAGES)
    assert reply["message"]["tool_calls"][0]["arguments"] == {"service": "records"}
    assert reply["message"]["tool_calls"][0]["extra_content"] == call["extra_content"]
    assert reply["usage"] == {"input_tokens": 7, "output_tokens": 3}


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
def test_length_stop_is_incomplete_and_drops_its_calls(monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    raw = (
        openai({"content": "The cause", "tool_calls": [{"id": "c", "function": {"name": "search_logs", "arguments": '{"ser'}}]}, "length")
        if provider == "openai"
        else {"content": [{"type": "text", "text": "The cause"}, {"type": "tool_use", "id": "t", "name": "search_logs", "input": {}}], "stop_reason": "max_tokens"}
    )
    message = adapter(monkeypatch, provider, raw)[0].chat(MESSAGES)["message"]
    assert (message["incomplete"], message["tool_calls"]) == ("length", [])


def test_no_tools_turn_keeps_the_tool_list(monkeypatch: pytest.MonkeyPatch) -> None:
    for provider, choice in (("openai", "none"), ("anthropic", {"type": "none"})):
        reply = openai({"content": "ok"}) if provider == "openai" else {"content": [{"type": "text", "text": "ok"}]}
        model, sent = adapter(monkeypatch, provider, reply)
        model.chat(MESSAGES)
        model.chat(MESSAGES, use_tools=False)
        assert sent[0]["payload"]["tools"] == sent[1]["payload"]["tools"]
        assert "tool_choice" not in sent[0]["payload"] and sent[1]["payload"]["tool_choice"] == choice


def test_verifier_is_offered_only_get_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    model, sent = adapter(monkeypatch, "openai", openai({"content": "ok"}), role="verifier")
    model.chat(MESSAGES)
    [tool] = sent[0]["payload"]["tools"]
    assert tool["function"]["name"] == "get_evidence" and tool["function"]["parameters"]["required"] == ["handle"]


def test_anthropic_payload_merges_results_and_returns_thinking(monkeypatch: pytest.MonkeyPatch) -> None:
    blocks = [{"type": "thinking", "thinking": "t", "signature": "s"}, {"type": "tool_use", "id": "x", "name": "search_logs", "input": {"service": "records"}}]
    model, sent = adapter(monkeypatch, "anthropic", {"content": blocks, "stop_reason": "tool_use", "usage": {"input_tokens": 5, "output_tokens": 6}})
    message = model.chat(MESSAGES)["message"]
    payload = sent[0]["payload"]
    assert payload["system"] == "rules" and payload["max_tokens"] >= 4000
    assert [row["role"] for row in payload["messages"]] == ["user", "assistant", "user"]
    assert [block["type"] for block in payload["messages"][2]["content"]] == ["tool_result", "tool_result", "text"]
    model.chat([*MESSAGES, message, {"role": "tool", "tool_call_id": "x", "content": {}}])
    assert sent[1]["payload"]["messages"][-2]["content"] == blocks


def test_transient_errors_are_retried_then_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    model, sent = adapter(monkeypatch, "gemini", [error(429, "2"), error(503), openai({"content": "ok"})])
    assert model.chat(MESSAGES)["message"]["content"] == "ok" and len(sent) == 3
    model, sent = adapter(monkeypatch, "gemini", error(429))
    with pytest.raises(ProviderFailed, match="gemini model .*429") as failure:
        model.chat(MESSAGES)
    assert failure.value.retryable and len(sent) == 3


def test_unavailable_model_is_named_and_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_LEAD_MODEL", "retired-model")
    model, sent = adapter(monkeypatch, "anthropic", error(404))
    with pytest.raises(ProviderFailed, match="retired-model") as failure:
        model.chat(MESSAGES)
    assert not failure.value.retryable and len(sent) == 1


GOOD_BODY = json.dumps(openai({"content": "ok"})).encode()
# Each one is (status, declared length, body).
BROKEN_REPLIES = {
    "closed in the middle": (200, len(GOOD_BODY), GOOD_BODY[:20]),
    "empty": (200, 0, b""),
    "cut-off JSON": (200, 20, GOOD_BODY[:20]),
    "not UTF-8": (200, 2, b"\xff\xfe"),
}


@pytest.fixture
def provider_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[LiveLLMAdapter, list[Any], list[int]]]:
    """An adapter with the real transport, the replies its server gives (the last one repeats), and the requests it got."""
    replies: list[Any] = []
    received: list[int] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            received.append(1)
            status, length, body = replies[min(len(received), len(replies)) - 1]
            self.send_response(status)
            self.send_header("Content-Length", str(length))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    model, _ = adapter(monkeypatch, "openai", None)
    model.transport = module.default_transport
    model.settings = {**model.settings, "base_url": f"http://127.0.0.1:{server.server_port}"}
    yield model, replies, received
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("broken", BROKEN_REPLIES.values(), ids=BROKEN_REPLIES)
def test_a_broken_success_reply_is_retried_then_reported(provider_server: Any, broken: Any) -> None:
    model, replies, received = provider_server
    replies.append(broken)
    with pytest.raises(ProviderFailed) as failure:
        model.chat(MESSAGES)
    assert failure.value.retryable and len(received) == model.max_retries + 1


@pytest.mark.parametrize("broken", BROKEN_REPLIES.values(), ids=BROKEN_REPLIES)
def test_a_good_reply_after_a_broken_one_is_used_and_both_are_counted(provider_server: Any, broken: Any) -> None:
    model, replies, received = provider_server
    replies.extend([broken, (200, len(GOOD_BODY), GOOD_BODY)])
    model.rate_limiter = RequestRateLimiter(limit=10)
    runtime = runtime_on(model, "inv-1")
    assert ask(runtime, "question")["content"] == "ok"
    assert len(received) == runtime.budget.calls == model.rate_limiter.sent == 2
    assert runtime.budget.tokens == 10, "only the good reply reports tokens"


def test_the_call_cap_stops_the_retries_of_a_broken_reply(provider_server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INVESTIGATION_CALL_CAP", "2")
    model, replies, received = provider_server
    replies.append(BROKEN_REPLIES["empty"])
    with pytest.raises(BudgetExceeded, match="model call cap of 2"):
        ask(runtime_on(model, "inv-1"), "question")
    assert len(received) == 2


@pytest.mark.parametrize("status", [400, 401])
def test_a_refused_request_with_an_empty_body_is_not_retried(provider_server: Any, status: int) -> None:
    model, replies, received = provider_server
    replies.append((status, 0, b""))
    with pytest.raises(ProviderFailed, match=f"HTTP {status}") as failure:
        model.chat(MESSAGES)
    assert not failure.value.retryable and len(received) == 1


@pytest.mark.parametrize("base_url", ["http://127.0.0.1:port", "127.0.0.1"])
def test_a_wrong_provider_url_is_not_retried(monkeypatch: pytest.MonkeyPatch, base_url: str) -> None:
    model, _ = adapter(monkeypatch, "openai", None)
    model.transport = module.default_transport
    model.settings = {**model.settings, "base_url": base_url}
    with pytest.raises(ProviderFailed) as failure:
        model.chat(MESSAGES)
    assert not failure.value.retryable and model.calls == 1


@pytest.mark.parametrize(
    ("reason", "kind", "text"),
    [
        (socket.gaierror(8, "name not known"), TransportError, "provider unreachable: .*name not known"),
        (TimeoutError("timed out"), TimeoutError, "provider timeout: timed out"),
    ],
)
def test_only_a_timeout_is_called_one_and_both_are_retried(monkeypatch: pytest.MonkeyPatch, reason: Exception, kind: type, text: str) -> None:
    def unreachable(*_: Any, **__: Any) -> None:
        raise urllib.error.URLError(reason)

    monkeypatch.setattr(module.urllib.request, "urlopen", unreachable)
    with pytest.raises(kind, match=text) as failure:
        module.default_transport("http://provider.test", {}, {}, 1.0)
    model, sent = adapter(monkeypatch, "openai", [failure.value, openai({"content": "ok"})])
    assert model.chat(MESSAGES)["message"]["content"] == "ok" and len(sent) == 2


@pytest.mark.parametrize(("provider", "names"), [("openai", ("prompt_tokens", "completion_tokens")), ("anthropic", ("input_tokens", "output_tokens"))])
def test_a_reported_zero_is_kept_and_a_missing_count_is_estimated(monkeypatch: pytest.MonkeyPatch, provider: str, names: tuple[str, str]) -> None:
    model, _ = adapter(monkeypatch, provider, {"usage": dict.fromkeys(names, 0)})
    assert model.chat(MESSAGES)["usage"] == {"input_tokens": 0, "output_tokens": 0}
    model, _ = adapter(monkeypatch, provider, {"usage": dict.fromkeys(names)})
    assert min(model.chat(MESSAGES)["usage"].values()) > 0


@pytest.mark.parametrize(
    ("base", "needs_key"),
    [
        ("http://127.0.0.1:11434/v1", False),
        ("http://evil/api.openai.com/v1", False),
        ("https://api.openai.com/v1", True),
        ("https://API.OpenAI.com/v1", True),
        ("api.openai.com/v1", True),
    ],
)
def test_only_the_host_decides_whether_openai_needs_a_key(monkeypatch: pytest.MonkeyPatch, base: str, needs_key: bool) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", base)
    assert (missing_credentials("openai") is not None) is needs_key


def test_missing_key_fails_before_any_request(monkeypatch: pytest.MonkeyPatch) -> None:
    for provider in ("openai", "anthropic", "xai", "gemini"):
        model, sent = adapter(monkeypatch, provider, openai({"content": "ok"}))
        monkeypatch.delenv(f"{provider.upper()}_API_KEY")
        model = LiveLLMAdapter("lead", provider=provider, transport=model.transport)
        with pytest.raises(MissingCredentials, match=f"{provider.upper()}_API_KEY"):
            model.chat(MESSAGES)
        assert sent == []


def test_time_limit_bounds_the_request_and_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    model, sent = adapter(monkeypatch, "openai", openai({"content": "ok"}))
    model.chat(MESSAGES, time_limit=3)
    assert 0 < sent[0]["timeout"] <= 3
    with pytest.raises(ModelDeadline):
        model.chat(MESSAGES, time_limit=0)
    monkeypatch.setattr(module, "_MODEL_REQUEST_LIMITER", RequestRateLimiter(limit=1, window_seconds=60))
    model.chat(MESSAGES, time_limit=5)
    started = time.monotonic()
    with pytest.raises(ModelDeadline):
        model.chat(MESSAGES, time_limit=5)
    assert time.monotonic() - started < 1


def test_an_injected_limiter_is_used_in_place_of_the_shared_one(monkeypatch: pytest.MonkeyPatch) -> None:
    assert module.MODEL_REQUESTS_PER_MINUTE == 10
    first, second = RequestRateLimiter(limit=5), RequestRateLimiter(limit=5)
    for limiter, requests in ((first, 1), (second, 2), (None, 1)):
        model, _ = adapter(monkeypatch, "openai", openai({"content": "ok"}))
        model.rate_limiter = module.live_models(rate_limiter=limiter).for_role("lead").rate_limiter
        for _ in range(requests):
            model.chat(MESSAGES)
    assert (first.sent, second.sent, module._MODEL_REQUEST_LIMITER.sent) == (1, 2, 1)


def test_the_setting_changes_the_limit_that_all_requests_of_the_process_share(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_MODEL_REQUEST_LIMITER", None)
    # Set after the import, as the worker does with its `.env` file.
    monkeypatch.setenv("LLM_REQUESTS_PER_MINUTE", "2")
    for role in ("lead", "verifier"):
        model, _ = adapter(monkeypatch, "openai", openai({"content": "ok"}), role=role)
        model.chat(MESSAGES, time_limit=5)
    with pytest.raises(ModelDeadline):
        model.chat(MESSAGES, time_limit=5)
    assert module.shared_limiter().sent == 2


def test_the_shared_limit_is_ten_without_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_MODEL_REQUEST_LIMITER", None)
    assert module.shared_limiter().limit == 10 and module.shared_limiter() is module.shared_limiter()


def test_a_total_limit_ends_the_requests_for_good(monkeypatch: pytest.MonkeyPatch) -> None:
    model, sent = adapter(monkeypatch, "openai", openai({"content": "ok"}))
    model.rate_limiter = RequestRateLimiter(limit=5, total=1)
    model.chat(MESSAGES)
    with pytest.raises(ProviderFailed, match="limit of 1 model requests") as failure:
        model.chat(MESSAGES)
    assert len(sent) == 1 and failure.value.retryable is False


def test_a_provider_request_carries_no_trace_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[Any] = []

    def urlopen(request: Any, timeout: float) -> Any:
        sent.append({name.lower() for name in request.headers})
        return io.BytesIO(b"{}")

    monkeypatch.setattr(module.urllib.request, "urlopen", urlopen)
    with TracerProvider().get_tracer("test").start_as_current_span("chat"):
        assert "traceparent" in inject_headers()
        module.default_transport("http://provider.test", {"X-Api-Key": "test-only"}, {}, 1.0)
    assert sent == [{"x-api-key"}]


def test_every_role_has_a_default() -> None:
    assert set(DEFAULT_MODELS) == {"openai", "anthropic", "xai", "gemini"}
    for defaults in DEFAULT_MODELS.values():
        assert set(defaults) == set(ROLE_MODELS) and all(defaults.values())
    assert "claude-3" not in json.dumps(DEFAULT_MODELS)


def test_cost_cap_state_says_when_it_cannot_act(monkeypatch: pytest.MonkeyPatch) -> None:
    assert cost_cap_state()["cost_cap_active"] is False and "token cap still applies" in cost_cap_state()["cost_cap_note"]
    monkeypatch.setenv("LLM_COST_PER_1K_INPUT", "0.001")
    assert cost_cap_state()["cost_cap_active"] is True and "cost_cap_note" not in cost_cap_state()


def runtime_on(model: Any, name: str, **options: Any) -> InvestigationRuntime:
    task = local_task("sample-stale-index-after-release", LIBRARY_APP)
    return InvestigationRuntime(task, llm=model, store=MemoryStore(), investigation_id=name, replay=False, offline=True, **options)


def ask(runtime: InvestigationRuntime, words: str) -> Any:
    return runtime._chat([{"role": "user", "content": words}], "lead", use_tools=False)


def test_investigations_that_share_an_adapter_keep_their_own_budgets(monkeypatch: pytest.MonkeyPatch) -> None:
    model, _ = adapter(monkeypatch, "openai", None)
    first_sent, second_done, failed = threading.Event(), threading.Event(), []

    def transport(url: str, headers: Any, payload: Any, timeout: float) -> Any:
        if payload["messages"][-1]["content"] == "first" and not failed:
            failed.append(1)
            first_sent.set()
            assert second_done.wait(10)
            raise error(503)
        return openai({"content": "ok"})

    model.transport = transport
    first, second = runtime_on(model, "inv-1"), runtime_on(model, "inv-2")
    waiting = threading.Thread(target=ask, args=(first, "first"))
    waiting.start()
    assert first_sent.wait(10)
    ask(second, "second")
    second_done.set()
    waiting.join(10)
    # The first one sent a request and a retry. The second one sent a request in between.
    assert (first.budget.calls, second.budget.calls) == (2, 1)


def test_a_lost_lease_stops_the_retries_of_a_request(monkeypatch: pytest.MonkeyPatch) -> None:
    model, sent = adapter(monkeypatch, "openai", error(503))

    def still_owned() -> None:
        if sent:
            raise LeaseLost("another worker owns it")

    with pytest.raises(LeaseLost):
        ask(runtime_on(model, "inv-1", still_owned=still_owned), "question")
    assert len(sent) == 1


def test_anthropic_joins_the_evidence_and_the_prompt_into_one_user_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    model, sent = adapter(monkeypatch, "anthropic", {"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn", "usage": {"input_tokens": 1, "output_tokens": 1}})
    model.chat([{"role": "system", "content": "rules"}, {"role": "user", "content": "Evidence:\nrows"}, {"role": "user", "content": "prompt"}])
    assert sent[0]["payload"]["messages"] == [{"role": "user", "content": [{"type": "text", "text": "Evidence:\nrows"}, {"type": "text", "text": "prompt"}]}]


@pytest.mark.parametrize("provider", ["openai", "gemini"])
def test_openai_and_gemini_keep_consecutive_user_messages_in_order(monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    model, sent = adapter(monkeypatch, provider, {"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
    model.chat([{"role": "system", "content": "rules"}, {"role": "user", "content": "Evidence:\nrows"}, {"role": "user", "content": "prompt"}])
    assert sent[0]["payload"]["messages"] == [
        {"role": "system", "content": "rules"},
        {"role": "user", "content": "Evidence:\nrows"},
        {"role": "user", "content": "prompt"},
    ]
