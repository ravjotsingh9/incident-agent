"""A local HTTP server that answers like the Gemini API, for tests that must not call a live model.

It names the quota only when the evidence shows it, so a diagnosis that does shows that the tools read the cluster.
"""

from __future__ import annotations

import json
import re
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterator

from tests.sregym.cases import NAMESPACE

QUOTA = re.compile(r"failed quota: ([\w-]+): must specify memory")


def _evidence(messages: list[dict[str, Any]]) -> Iterator[tuple[str, str]]:
    """The handle and the text of each stored result that these messages show."""
    for message in messages:
        for line in str(message.get("content") or "").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and "handle" in row:
                yield row["handle"], line


def _diagnosis(messages: list[dict[str, Any]]) -> str:
    handle, quota = next(((handle, found[1]) for handle, text in _evidence(messages) if (found := QUOTA.search(text))), ("", "nothing"))
    return json.dumps(
        {
            "candidates": [],
            "service": f"resourcequota/{quota}",
            "namespace": NAMESPACE,
            "symptom": "search has no available pods",
            "evidence": [handle],
            "diagnosis": f"Stand-in answer, not written by a model. The quota {quota} rejects the search pods, which must specify memory ({handle}).",
        }
    )


def _calls(*calls: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    listed = [
        {"id": f"call_{number}", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}
        for number, (name, arguments) in enumerate(calls)
    ]
    return {"role": "assistant", "content": None, "tool_calls": listed}


def _checklist(prompt: str) -> str:
    """The judge's answers: yes to everything when the diagnosis names the part that SREGym broke, and else no."""
    [component] = re.findall(r"^\[fault_spec\] component=(?:[^;\n]*/)?([^;\n]+);", prompt, re.MULTILINE)
    [diagnosis] = re.findall(r"^<agent_diagnosis-(\w+)>\n(.*)\n</agent_diagnosis-\1>$", prompt, re.MULTILINE)
    said = "Yes" if component in diagnosis[1] else "No"
    questions = dict.fromkeys(re.findall(r"^(D\d-Q\d): ", prompt, re.MULTILINE))
    return json.dumps([{"id": each, "answer": said, "evidence": "Stand-in answer.", "confidence": "Low"} for each in questions])


def answer(request: dict[str, Any]) -> dict[str, Any]:
    """The next message of the model."""
    messages = request["messages"]
    if messages[0]["content"].startswith("You are an expert SRE evaluator"):
        return {"role": "assistant", "content": _checklist(messages[1]["content"])}
    looked = any(message["role"] == "tool" for message in messages)
    if messages[0]["content"].startswith("You are the verifier."):
        # A diagnosis that names no evidence leaves nothing to read.
        handles = json.loads(messages[1]["content"]).get("must_read")
        if handles and not looked:
            return _calls(*(("get_evidence", {"handle": handle}) for handle in handles))
        text = json.dumps({"reason": "Stand-in answer.", "failing": "yes", "starts_here": "yes", "explains": "yes"})
    elif not messages[0]["content"].startswith("You are the lead"):
        text = "Stand-in answer: the search pods are missing."
    elif request.get("tool_choice") == "none":
        text = _diagnosis(messages)
    elif not looked:
        return _calls(("get_events", {"namespace": NAMESPACE}))
    else:
        text = "I have enough evidence."
    return {"role": "assistant", "content": text}


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        reply = {
            "choices": [{"index": 0, "finish_reason": "stop", "message": answer(request)}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10},
        }
        body = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_: Any) -> None:
        pass


@contextmanager
def model_stand_in() -> Iterator[dict[str, str]]:
    """Run the server, and give the settings that send the agent to it."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield {
            "GEMINI_BASE_URL": f"http://127.0.0.1:{server.server_port}",
            "GEMINI_API_KEY": "key-for-the-stand-in",
            "LLM_REQUESTS_PER_MINUTE": "1000",
        }
    finally:
        server.shutdown()
        server.server_close()
