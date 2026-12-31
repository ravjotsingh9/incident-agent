"""Request limits and generic errors shared by every local service."""

from __future__ import annotations

import os
import signal
import socket
import threading
import time
import urllib.request
from typing import Any, Callable, Iterator

import pytest

from incident_agent.shared import httpapi
from incident_agent.shared.httpapi import JsonHandler, serve, serve_until_stopped, server_url, start_in_thread
from tests.helpers import http


def _echo(handler: JsonHandler) -> None:
    handler.send_json(200, handler.read_json())


def _fail(handler: JsonHandler) -> None:
    raise RuntimeError("secret detail")


class Handler(JsonHandler):
    routes = {("POST", "/echo"): _echo, ("GET", "/fail"): _fail}


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setattr(httpapi, "READ_TIMEOUT_SECONDS", 0.4)
    monkeypatch.setattr(Handler, "timeout", 0.4)
    running = serve(Handler, "127.0.0.1", 0)
    start_in_thread(running)
    yield running
    running.shutdown()
    running.server_close()


def test_oversized_body_is_refused_without_being_read(server: Any) -> None:
    code, body, _ = http("POST", server_url(server) + "/echo", b"x" * (httpapi.MAX_BODY_BYTES + 1))
    assert code == 413 and str(httpapi.MAX_BODY_BYTES) in body["error"]


@pytest.mark.parametrize("sent", [b"", b"POST /echo HT", b"POST /echo HTTP/1.1\r\nHost: x\r\nContent-Length: 50\r\n\r\n{"])
def test_stalled_client_is_disconnected(server: Any, sent: bytes) -> None:
    with socket.create_connection(server.server_address, timeout=5) as client:
        client.sendall(sent)
        started = time.monotonic()
        while client.recv(4096):
            pass
    assert time.monotonic() - started < 3


def test_slow_drip_is_disconnected(server: Any) -> None:
    with socket.create_connection(server.server_address, timeout=5) as client:
        client.sendall(b"POST /echo HTTP/1.1\r\nHost: x\r\nContent-Length: 1000\r\n\r\n")
        started = time.monotonic()
        with pytest.raises(OSError):
            while time.monotonic() - started < 4:
                client.sendall(b" ")
                time.sleep(0.05)
    assert time.monotonic() - started < 3


@pytest.mark.parametrize("length", ["-1", "many"])
def test_bad_content_length(server: Any, length: str) -> None:
    with socket.create_connection(server.server_address, timeout=5) as client:
        client.sendall(f"POST /echo HTTP/1.1\r\nHost: x\r\nContent-Length: {length}\r\n\r\n".encode())
        assert b" 400 " in client.recv(4096)


def test_unexpected_error_is_generic_and_logged(server: Any, capsys: Any) -> None:
    code, body, headers = http("GET", server_url(server) + "/fail")
    assert (code, body["error"]) == (500, "internal error")
    log = capsys.readouterr().err
    assert body["reference"] in log and "secret detail" in log
    assert "Access-Control-Allow-Origin" not in headers


class ClosingStore:
    def __init__(self) -> None:
        self.closed = threading.Event()

    def close(self) -> None:
        self.closed.set()


def stop_while(opened: Callable[[str], None], handler: Callable[[JsonHandler], None]) -> None:
    """Serve in this thread, which gets the signals. Another thread calls `opened`, and then the signal comes."""
    store = ClosingStore()
    kind = type("Slow", (JsonHandler,), {"routes": {("GET", "/slow"): handler}})
    server = serve(kind, "127.0.0.1", 0, {"store": store})

    def client() -> None:
        try:
            opened(server_url(server))
        finally:
            os.kill(os.getpid(), signal.SIGTERM)

    # Without a handler of its own, the signal could end the test run.
    before = signal.signal(signal.SIGTERM, lambda *_: None)
    try:
        threading.Thread(target=client, daemon=True).start()
        serve_until_stopped(server)
    finally:
        signal.signal(signal.SIGTERM, before)
    assert store.closed.is_set()


def test_the_store_closes_after_the_running_request_is_answered() -> None:
    running = threading.Event()
    seen: list[bool] = []
    answers: list[bytes] = []
    threads: list[threading.Thread] = []

    def slow(handler: JsonHandler) -> None:
        running.set()
        time.sleep(0.8)  # Longer than an unused connection is given.
        seen.append(handler.store.closed.is_set())
        handler.send_json(200, {"done": True})

    def ask(url: str) -> None:
        with urllib.request.urlopen(f"{url}/slow", timeout=10) as response:
            answers.append(response.read())

    def opened(url: str) -> None:
        threads.append(threading.Thread(target=ask, args=(url,)))
        threads[0].start()
        assert running.wait(5)

    stop_while(opened, slow)
    threads[0].join(5)
    assert seen == [False] and answers == [b'{"done": true}']


def test_a_request_that_never_ends_does_not_hold_the_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(httpapi, "STOP_WAIT_SECONDS", 1.0)
    running, release = threading.Event(), threading.Event()
    clients: list[socket.socket] = []

    def stuck(_: JsonHandler) -> None:
        running.set()
        release.wait(20)

    def opened(url: str) -> None:
        clients.append(socket.create_connection(("127.0.0.1", int(url.rsplit(":", 1)[1]))))
        clients[0].sendall(b"GET /slow HTTP/1.1\r\n\r\n")
        assert running.wait(5)

    started = time.monotonic()
    try:
        stop_while(opened, stuck)
        assert time.monotonic() - started < 5
    finally:
        release.set()
        clients[0].close()
