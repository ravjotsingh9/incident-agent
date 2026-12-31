"""Local web console: incident view, approvals, and notification feed.

The console reads the store and proxies decisions to the remediator. It holds no
remediation code, and its database role cannot write actions, approvals, or checks.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterable, Optional, cast
from urllib.parse import quote, urlparse

from incident_agent.console.extension import ConsoleExtension, extension_data, extension_routes
from incident_agent.shared.config import check_number_settings, configure_logging, service_port
from incident_agent.shared.httpapi import JsonHandler, RequestError, int_query, require_str, serve, serve_until_stopped
from incident_agent.shared.system import ConfigurationError, action_target, expected_effect, load_system
from incident_agent.shared.tracing import attached_context, inject_headers, setup_service_tracing
from incident_agent.storage.queries import investigation_detail, public_investigation
from incident_agent.storage.store import Store, build_store

LOG = logging.getLogger(__name__)
ACTOR = "console"
RATINGS = ("helpful", "unhelpful")
FEED_LIMIT = 50
CLOSE_SECONDS = 3.0
# Together these stay below the 10-second request limit of the page.
CLEAR_SECONDS = 6.0
ARCHIVE_LIMIT = 25
STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


# Reads ------------------------------------------------------------------------------


def _static(handler: JsonHandler) -> None:
    name, content_type = STATIC_FILES[handler.parsed.path]
    handler.send_text(200, (STATIC_DIR / name).read_text(encoding="utf-8"), content_type)


def _health(handler: JsonHandler) -> None:
    handler.send_json(200, {"ok": True, "service": "console"})


def trace_url(investigation_id: Optional[str] = None) -> str:
    base = (os.environ.get("TRACE_VIEWER_URL") or "http://localhost:16686").rstrip("/")
    if urlparse(base).scheme not in {"http", "https"}:
        base = "http://localhost:16686"
    url = f"{base}/search?service=incident-investigation-agent"
    if investigation_id:
        url += "&tags=" + quote(json.dumps({"freezereplay.investigation.id": investigation_id}))
    return url


def _with_effect(action: dict[str, Any], investigation: dict[str, Any]) -> dict[str, Any]:
    system = load_system()
    return {
        **action,
        "namespace": (investigation.get("diagnosis_detail") or {}).get("namespace") or "",
        "target": action_target(system, action["action"], action["service"]),
        "effect": expected_effect(system, action["action"], action["service"]),
    }


def _overview(handler: JsonHandler) -> None:
    store = handler.store
    recent = store.list_investigations(limit=1)
    actions = store.list_actions(status="awaiting_approval")
    # Read after the actions, so each action finds its investigation at least as new as itself.
    open_rows = store.list_investigations(open_only=True)
    checks = store.list_policy_checks([action["id"] for action in actions]) if actions else []
    known = {row["id"]: row for row in open_rows}
    handler.send_json(
        200,
        {
            "extensions": extension_data(cast(ConsoleHandler, handler).extensions, store),
            "open": [public_investigation(row) for row in open_rows],
            "latest": public_investigation(recent[0]) if recent else None,
            "approvals": [_approval(store, action, known, checks) for action in actions],
        },
    )


def _approval(
    store: Store, action: dict[str, Any], known: dict[str, dict[str, Any]], checks: list[dict[str, Any]]
) -> dict[str, Any]:
    """Everything the operator needs beside the Approve control. `known` holds the rows already read."""
    investigation_id = action["investigation_id"]
    investigation = known.get(investigation_id) or store.get_investigation(investigation_id) or {}
    cited = set(investigation.get("cited_handles") or [])
    evidence = [
        {key: row[key] for key in ("id", "tool_name", "summary", "payload")}
        for row in store.list_evidence(investigation_id)
        if row["id"] in cited
    ]
    return {
        "action": _with_effect(action, investigation),
        "investigation": public_investigation(investigation),
        "evidence": evidence,
        "policy_checks": [check for check in checks if check["action_id"] == action["id"]],
    }


def _investigation(handler: JsonHandler) -> None:
    investigation_id = handler.parsed.path.rsplit("/", 1)[-1]
    store = handler.store
    detail = investigation_detail(store, investigation_id)
    if detail is None:
        raise RequestError(404, "unknown investigation")
    approvals = {row["action_id"]: row for row in store.list_approvals([action["id"] for action in detail["actions"]])}
    detail["actions"] = [{**_with_effect(action, detail["investigation"]), "approval": approvals.get(action["id"])} for action in detail["actions"]]
    detail["trace_url"] = trace_url(investigation_id)
    failures = [row for row in detail["audit"] if row["event"] == "remediator_poll_failed"]
    detail["remediator_error"] = "The remediator could not start an action. It retries a few times." if failures else None
    handler.send_json(200, detail)


def _archive(handler: JsonHandler) -> None:
    offset = int_query(handler, "offset", 0, 0, 10**6)
    rows = handler.store.list_investigations(limit=ARCHIVE_LIMIT + 1, offset=offset)
    more = len(rows) > ARCHIVE_LIMIT
    handler.send_json(
        200,
        {
            "investigations": [public_investigation(row) for row in rows[:ARCHIVE_LIMIT]],
            "next_offset": offset + ARCHIVE_LIMIT if more else None,
        },
    )


def _feed(handler: JsonHandler) -> None:
    """Reading the feed never delivers a notification. The notifier service does that."""
    before = int_query(handler, "before", 0, 0, 2**62) or None
    limit = int_query(handler, "limit", FEED_LIMIT, 1, FEED_LIMIT)
    rows = handler.store.list_notifications(limit=limit, before=before)
    handler.send_json(
        200, {"notifications": rows, "next_before": rows[-1]["seq"] if len(rows) == limit else None}
    )


# Commands ---------------------------------------------------------------------------


def wait_until_clear(store: Store, investigation_ids: set[str], seconds: float = CLEAR_SECONDS) -> bool:
    """Until an alert resolves, the next fault looks like a repeat of it and is ignored."""
    deadline = time.monotonic() + seconds
    while True:
        alerts = [alert for row_id in investigation_ids for alert in store.alerts_for(row_id)]
        if all(alert.get("resolved_at") for alert in alerts):
            return True
        if time.monotonic() > deadline:
            return False
        time.sleep(0.2)


def close_open_work(store: Store, seconds: float = CLOSE_SECONDS) -> tuple[int, int]:
    """Stop running investigations and deny waiting approvals. A running remediation finishes."""
    before = {row["id"] for row in store.list_investigations(open_only=True)}
    deadline = time.monotonic() + seconds
    while True:
        rows = [row for row in store.list_investigations(open_only=True) if row["id"] in before]
        for row in rows:
            if store.stop_investigation(row["id"], ACTOR) is not None:
                continue
            for action in store.list_actions(row["id"]):
                if action["status"] != "awaiting_approval":
                    continue
                try:
                    _decide(store, action, "/deny")
                except RequestError as exc:
                    # 409 means the action was decided meanwhile. Otherwise the remediator cannot answer.
                    if exc.status != 409:
                        return _closed_count(store, before)
        # The remediator takes a diagnosed investigation within a second, so wait for that.
        waiting = [row for row in rows if row["status"] != "remediating"]
        if not waiting or time.monotonic() > deadline:
            return _closed_count(store, before)
        time.sleep(0.1)


def _closed_count(store: Store, before: set[str]) -> tuple[int, int]:
    still_open = before & {row["id"] for row in store.list_investigations(open_only=True)}
    return len(before) - len(still_open), len(still_open)


def _decide(store: Store, action: dict[str, Any], path: str) -> tuple[int, dict[str, Any]]:
    investigation = store.get_investigation(action["investigation_id"]) or {}
    stored = investigation.get("trace_context")
    with attached_context(stored if isinstance(stored, dict) else None):
        return _remediator_call(path, {"action_id": action["id"]})


def _decision(path: str) -> Any:
    def decide(handler: JsonHandler) -> None:
        action_id = require_str(handler.read_json(), "action_id")
        action = handler.store.get_action(action_id)
        if action is None:
            raise RequestError(404, "unknown action")
        status, body = _decide(handler.store, action, path)
        handler.send_json(status, body)

    return decide


def _remediator_call(path: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    base = (os.environ.get("REMEDIATOR_URL") or "").rstrip("/")
    token = os.environ.get("REMEDIATOR_TOKEN") or ""
    if not base or not token:
        raise RequestError(503, "The remediator is not configured. Set REMEDIATOR_TOKEN for both services, then restart them.")
    request = urllib.request.Request(
        base + path,
        data=json.dumps(payload).encode("utf-8"),
        headers=inject_headers({"Content-Type": "application/json", "Authorization": f"Bearer {token}"}),
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            raise RequestError(502, "The remediator refused the console's token. Give both services the same REMEDIATOR_TOKEN and restart them.") from None
        if exc.code in {400, 404, 409}:
            try:
                body = json.loads(exc.read().decode("utf-8"))
            except (OSError, ValueError, http.client.HTTPException):
                body = None
            reason = body.get("error") if isinstance(body, dict) else None
            raise RequestError(exc.code, str(reason or "The remediator refused this decision.")) from None
        raise RequestError(502, "The remediator failed. Check its log, then try again.") from None
    except (OSError, ValueError, http.client.HTTPException):
        raise RequestError(
            503, "The remediator did not answer. Check that it is running, then check the action status."
        ) from None


def _feedback(handler: JsonHandler) -> None:
    payload = handler.read_json()
    investigation_id, rating = require_str(payload, "investigation_id"), require_str(payload, "rating")
    if rating not in RATINGS:
        raise RequestError(400, "rating must be helpful or unhelpful")
    investigation = handler.store.get_investigation(investigation_id)
    if investigation is None:
        raise RequestError(404, "unknown investigation")
    if not investigation.get("diagnosis"):
        raise RequestError(409, "this investigation has no diagnosis to rate")
    handler.send_json(200, handler.store.save_feedback(investigation_id, rating, ACTOR))


def _stop(handler: JsonHandler) -> None:
    investigation_id = require_str(handler.read_json(), "investigation_id")
    if handler.store.get_investigation(investigation_id) is None:
        raise RequestError(404, "unknown investigation")
    if handler.store.stop_investigation(investigation_id, ACTOR) is None:
        raise RequestError(409, "This investigation is no longer running. Use Approve or Deny if a remediation is waiting.")
    handler.send_json(200, {"stopped": investigation_id})


class ConsoleHandler(JsonHandler):
    extensions: tuple[ConsoleExtension, ...] = ()
    trace_service = "console"
    same_origin_writes = True
    security_headers = {
        **JsonHandler.security_headers,
        "Content-Security-Policy": CONTENT_SECURITY_POLICY,
        "Referrer-Policy": "no-referrer",
    }
    routes = {
        **{("GET", path): _static for path in STATIC_FILES},
        ("GET", "/health"): _health,
        ("GET", "/api/overview"): _overview,
        ("GET", "/api/investigations"): _archive,
        ("GET", "/api/investigations/*"): _investigation,
        ("GET", "/api/feed"): _feed,
        ("POST", "/api/approve"): _decision("/approve"),
        ("POST", "/api/deny"): _decision("/deny"),
        ("POST", "/api/stop"): _stop,
        ("POST", "/api/feedback"): _feedback,
    }


def console_handler(extensions: Iterable[ConsoleExtension] = ()) -> type[ConsoleHandler]:
    """The handler of a console with these extensions. Core's own routes come first and stay as they are."""
    chosen = tuple(extensions)
    routes = {**extension_routes(chosen), **ConsoleHandler.routes}
    return type("ExtendedConsoleHandler", (ConsoleHandler,), {"extensions": chosen, "routes": routes})


def serve_console(extensions: Iterable[ConsoleExtension] = ()) -> int:
    """Run the console until it is stopped. Only the extensions given here are part of it."""
    configure_logging("console")
    try:
        load_system()
        check_number_settings()
        port = service_port(8080)
        handler = console_handler(extensions)
    except ConfigurationError as exc:
        LOG.error("%s", exc)
        return 2
    host = os.environ.get("HOST") or "127.0.0.1"
    store = build_store(dsn=os.environ.get("DATABASE_URL"), persist_path=os.environ.get("STORE_PATH"))
    setup_service_tracing("console")
    serve_until_stopped(serve(handler, host, port, {"store": store}))
    return 0


if __name__ == "__main__":
    raise SystemExit(serve_console())
