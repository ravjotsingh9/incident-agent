"""Small JSON HTTP helpers built on the standard library.

Shared rules: bounded bodies, bounded read time, no cross-origin access, and generic
errors that carry a reference id. The detail stays in the service log.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import socket
import sys
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional, cast
from urllib.parse import parse_qs, urlparse

from incident_agent.shared.lifecycle import STOP_WAIT_SECONDS, stop_on_signals
from incident_agent.shared.tracing import finish_server_span, start_server_span
from incident_agent.storage.store import Store

LOG = logging.getLogger(__name__)
HandlerFn = Callable[["JsonHandler"], None]

MAX_BODY_BYTES = 1024 * 1024
READ_TIMEOUT_SECONDS = 10.0
# An oversized body is discarded up to this size, so the client can still read the 413.
DISCARD_LIMIT_BYTES = 8 * MAX_BODY_BYTES
# A browser opens connections that it may never use. A stop waits only this long for one to send its request.
UNUSED_CONNECTION_SECONDS = 0.5


class RequestError(Exception):
    """A client error. Its message is safe to return."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class JsonHandler(BaseHTTPRequestHandler):
    server: "_Server"
    routes: dict[tuple[str, str], HandlerFn] = {}
    server_version = "incident-agent"
    sys_version = ""
    trace_service = "incident-agent"
    response_status = 200
    # Applies to one read. The receive timer below bounds the whole request.
    timeout = READ_TIMEOUT_SECONDS
    _receive_timer: Optional[threading.Timer] = None
    # Set on browser-facing services. Those require the page's own origin and JSON.
    same_origin_writes = False
    # Set on services that only programs call. Those refuse what a web page can send.
    refuse_browsers = False
    security_headers: dict[str, str] = {"X-Content-Type-Options": "nosniff"}

    @property
    def store(self) -> Store:
        """The store that this server was started with."""
        store = self.server.state.get("store")
        if store is None:
            raise RequestError(503, "store unavailable")
        return store

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return None

    def handle(self) -> None:
        self._receive_timer = threading.Timer(READ_TIMEOUT_SECONDS, self._drop_connection)
        self._receive_timer.daemon = True
        self._receive_timer.start()
        try:
            super().handle()
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        finally:
            self._received()

    def _drop_connection(self) -> None:
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            return

    def _received(self) -> None:
        if self._receive_timer:
            self._receive_timer.cancel()

    def _discard_body(self, length: int) -> None:
        remaining = min(length, DISCARD_LIMIT_BYTES)
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                return
            remaining -= len(chunk)

    def read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise RequestError(400, "Content-Length is not a number") from None
        if self.headers.get("Transfer-Encoding"):
            raise RequestError(411, "send a Content-Length")
        if length < 0:
            raise RequestError(400, "Content-Length is negative")
        if length > MAX_BODY_BYTES:
            self.close_connection = True
            self._discard_body(length)
            raise RequestError(413, f"body is over {MAX_BODY_BYTES} bytes")
        try:
            raw = self.rfile.read(length) if length else b""
        except TimeoutError:
            self.close_connection = True
            raise RequestError(408, "body was not received in time") from None
        if len(raw) < length:
            raise RequestError(400, "body is incomplete")
        self._received()
        return raw

    def read_json(self) -> dict[str, Any]:
        raw = self.read_body()
        if not raw:
            return {}
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            raise RequestError(400, "body is not valid JSON") from None
        if not isinstance(payload, dict):
            raise RequestError(400, "body must be a JSON object")
        return payload

    def send_json(self, status: int, payload: Any) -> None:
        self._send(status, json.dumps(payload, default=str).encode("utf-8"), "application/json")

    def send_text(self, status: int, body: str, content_type: str = "text/plain") -> None:
        self._send(status, body.encode("utf-8"), content_type)

    def send_failure(self, status: int, exc: BaseException, message: str = "internal error") -> None:
        """Log the detail and return only a generic message with the same reference id."""
        reference = uuid.uuid4().hex[:12]
        detail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        print(f"{self.trace_service} error reference={reference}\n{detail}", file=sys.stderr, flush=True)
        self.send_json(status, {"error": message, "reference": reference})

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.response_status = status
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in self.security_headers.items():
            self.send_header(name, value)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def _require_same_origin(self) -> None:
        origin = self.headers.get("Origin")
        host = self.headers.get("Host") or ""
        if not origin or urlparse(origin).netloc != host or not _is_local_host(host):
            raise RequestError(403, "request must come from the console page")
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise RequestError(415, "send application/json")

    def _route(self, method: str, path: str) -> Optional[HandlerFn]:
        exact = self.routes.get((method, path))
        if exact:
            return exact
        for (route_method, route_path), candidate in self.routes.items():
            if route_method == method and route_path.endswith("*") and path.startswith(route_path[:-1]):
                return candidate
        return None

    def _dispatch(self, method: str) -> None:
        self.server.request_started(self.connection)
        self.parsed = urlparse(self.path)
        self.query = {key: values[-1] for key, values in parse_qs(self.parsed.query).items()}
        self.response_status = 200
        if method == "GET":
            self._received()
        span, token, span_token = start_server_span(self.trace_service, method, self.parsed.path, self.headers)
        try:
            handler = self._route(method, self.parsed.path)
            if handler is None:
                raise RequestError(404, "not found")
            if self.same_origin_writes:
                self._require_local_host()
                if method != "GET":
                    self._require_same_origin()
            elif self.refuse_browsers:
                self._refuse_browsers()
            handler(self)
        except RequestError as exc:
            self.send_json(exc.status, {"error": exc.message})
        except ConnectionError:
            self.close_connection = True
        except Exception as exc:  # noqa: BLE001 - last-resort handler
            self.send_failure(500, exc)
        finally:
            finish_server_span(span, token, span_token, int(self.response_status or 200))

    def _require_local_host(self) -> None:
        """Refuse a foreign Host header, which blocks DNS rebinding."""
        if not _is_local_host(self.headers.get("Host") or ""):
            raise RequestError(403, "unknown host")

    def _refuse_browsers(self) -> None:
        """Refuse any Origin, `null` too, because a browser sends one with every POST. Then check the Host."""
        if self.headers.get("Origin") is not None:
            raise RequestError(403, "requests from a web page are not accepted")
        if self.parsed.path == "/health":
            return  # A Kubernetes probe sends the pod's IP address as Host, and the answer holds no stored data.
        extra = _host_names(os.environ.get("INTAKE_ALLOWED_HOSTS"))
        # A rebound page reads without an Origin. On another address the Host is a name that only the operator knows.
        host = self.headers.get("Host") or ""
        if (extra or self._on_loopback()) and not _has_host(host, extra):
            # Alertmanager drops an alert after a 403, so the log says why. The caller chose the text: cut and escape it.
            LOG.warning("refused a request with the unknown host %s, see INTAKE_ALLOWED_HOSTS", ascii(host[:100]))
            raise RequestError(403, "unknown host, add its name to INTAKE_ALLOWED_HOSTS")

    def _on_loopback(self) -> bool:
        return ipaddress.ip_address(cast(tuple[str, int], self.server.server_address)[0]).is_loopback


def _is_local_host(host: str) -> bool:
    return _has_host(host, _host_names(os.environ.get("CONSOLE_ALLOWED_HOSTS")))


def _host_names(setting: Optional[str]) -> set[str]:
    return {item.strip().lower() for item in (setting or "").split(",") if item.strip()}


def _has_host(host: str, extra: set[str]) -> bool:
    """Whether a Host header, with or without a port, names this machine or one of the extra names."""
    try:
        name = urlparse(f"//{host}").hostname or ""
    except ValueError:  # such as an open bracket
        return False
    return name in {"localhost", "127.0.0.1", "::1"} | extra


def int_query(handler: JsonHandler, name: str, default: int, low: int, high: int) -> int:
    raw = handler.query.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise RequestError(400, f"{name} must be a number") from None
    if not low <= value <= high:
        raise RequestError(400, f"{name} must be between {low} and {high}")
    return value


def require_str(payload: dict[str, Any], name: str) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not value:
        raise RequestError(400, f"{name} is required")
    return value


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], handler_cls: type[JsonHandler], state: dict[str, Any]) -> None:
        # What this server's handlers work with, such as its store. Set before the first request.
        self.state = state
        # Each open connection, and whether its request has started. A connection carries one request.
        self._open: dict[Any, bool] = {}
        self._changed = threading.Condition()
        super().__init__(address, handler_cls)

    def process_request(self, request: Any, client_address: Any) -> None:
        # Counted before its thread starts, so a stop cannot miss it.
        with self._changed:
            self._open[request] = False
        super().process_request(request, client_address)

    def request_started(self, request: Any) -> None:
        with self._changed:
            self._open[request] = True

    def shutdown_request(self, request: Any) -> None:
        try:
            super().shutdown_request(request)
        finally:
            with self._changed:
                self._open.pop(request, None)
                self._changed.notify_all()

    def finish(self, deadline: float) -> None:
        """Take no new connection, and let running requests answer until the deadline."""
        self.shutdown()
        self.server_close()
        with self._changed:
            self._changed.wait_for(lambda: not self._open, UNUSED_CONNECTION_SECONDS)
            self._changed.wait_for(lambda: not any(self._open.values()), max(0.0, deadline - time.monotonic()))


def serve(handler_cls: type[JsonHandler], host: str, port: int, state: Optional[dict[str, Any]] = None) -> _Server:
    return _Server((host, port), handler_cls, dict(state or {}))


def start_in_thread(server: ThreadingHTTPServer) -> None:
    # A short poll keeps shutdown quick when a test stops many servers.
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()


def serve_until_stopped(server: _Server) -> None:
    """Serve until SIGTERM or SIGINT. Then answer the running requests and close the store."""
    with stop_on_signals() as stop:
        start_in_thread(server)
        LOG.info("listening on %s:%s", *server.server_address[:2])
        stop.wait()
        server.finish((stop.set_at or time.monotonic()) + STOP_WAIT_SECONDS)
    server.state["store"].close()
    LOG.info("stopped")


def server_url(server: ThreadingHTTPServer) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}"
