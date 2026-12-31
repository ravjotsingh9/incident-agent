"""Alert webhook, idempotency, correlation, and durable investigation queue."""

from __future__ import annotations

import os
from typing import Any, Optional

from incident_agent.shared.config import alert_group_seconds
from incident_agent.shared.httpapi import JsonHandler, RequestError, int_query, serve
from incident_agent.shared.tracing import setup_service_tracing
from incident_agent.storage.model import clean_text
from incident_agent.storage.queries import investigation_detail, public_investigation
from incident_agent.storage.store import Store, build_store

UNKNOWN_SERVICE = "unknown"
# Alertmanager drops a group after a 400. MAX_BODY_BYTES bounds a request too, and real alerts reach it first.
MAX_ALERTS_PER_WEBHOOK = 2000


class InvalidAlert(ValueError):
    """The payload cannot be accepted. Its message is safe to return."""


def normalize_alerts(payload: Any) -> list[dict[str, Any]]:
    """Validate the whole payload before anything is stored."""
    if not isinstance(payload, dict):
        raise InvalidAlert("body must be a JSON object")
    if "alerts" not in payload:
        return [_direct_alert(payload)]
    items = payload["alerts"]
    if not isinstance(items, list) or not items:
        raise InvalidAlert("alerts must be a non-empty list")
    if len(items) > MAX_ALERTS_PER_WEBHOOK:
        raise InvalidAlert(f"alerts is limited to {MAX_ALERTS_PER_WEBHOOK} entries")
    return [_alertmanager_alert(item, payload) for item in items]


def _object(value: Any, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise InvalidAlert(f"{name} must be an object")
    return value


def _text(value: Any, name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        raise InvalidAlert(f"{name} must be text")
    text = str(value)
    if "\x00" in text:
        raise InvalidAlert(f"{name} contains a null character")
    if clean_text(text) != text:
        # A changed name could join this alert to another one.
        raise InvalidAlert(f"{name} contains a lone surrogate")
    return text


def _alertmanager_alert(item: Any, payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise InvalidAlert("each alerts entry must be an object")
    labels = _object(item.get("labels"), "labels")
    _object(item.get("annotations"), "annotations")
    name = _text(labels.get("alertname"), "alertname")
    fingerprint = _text(item.get("fingerprint"), "fingerprint") or name
    if not fingerprint:
        raise InvalidAlert("an alert needs a fingerprint or an alertname")
    starts_at = _text(item.get("startsAt"), "startsAt")
    alert_id = _text(item.get("alert_id"), "alert_id") or (
        f"{fingerprint}:{starts_at}" if starts_at else fingerprint
    )
    service = _text(labels.get("service") or labels.get("job"), "service") or UNKNOWN_SERVICE
    status = _text(item.get("status") or payload.get("status"), "status").lower()
    return {
        "alert_id": alert_id,
        "fingerprint": fingerprint,
        "correlation_key": _correlation_key(service, fingerprint),
        "service": service,
        "alert_name": name or None,
        "resolved": status == "resolved",
        "payload": item,
    }


def _correlation_key(service: str, fingerprint: str) -> str:
    """One open investigation for each service. Alerts that name no service stay apart."""
    return fingerprint if service == UNKNOWN_SERVICE else f"service:{service}"


def _direct_alert(payload: dict[str, Any]) -> dict[str, Any]:
    alert_id = _text(payload.get("alert_id"), "alert_id")
    if not alert_id:
        raise InvalidAlert("alert_id is required")
    fingerprint = _text(payload.get("fingerprint"), "fingerprint") or alert_id
    service = _text(payload.get("service"), "service") or UNKNOWN_SERVICE
    return {
        "alert_id": alert_id,
        "fingerprint": fingerprint,
        "correlation_key": _correlation_key(service, fingerprint),
        "service": service,
        "alert_name": _text(payload.get("alert_name"), "alert_name") or None,
        "resolved": _text(payload.get("status"), "status").lower() == "resolved",
        "payload": _object(payload.get("payload"), "payload") or payload,
    }


class ControlPlaneHandler(JsonHandler):
    trace_service = "investigation-api"
    refuse_browsers = True


def _health(handler: JsonHandler) -> None:
    handler.send_json(200, {"ok": True, "service": "investigation-api"})


def _webhook(handler: JsonHandler) -> None:
    payload = handler.read_json()
    try:
        alerts = normalize_alerts(payload)
    except InvalidAlert as exc:
        raise RequestError(400, str(exc)) from None
    store = handler.store
    try:
        results = store.accept_alerts(alerts, delay_seconds=alert_group_seconds())
    except Exception as exc:  # noqa: BLE001 - Alertmanager retries a 503
        handler.send_failure(503, exc, "store unavailable")
        return
    opened = [result["investigation"]["id"] for result in results if result["investigation"]]
    handler.send_json(
        202,
        {
            "status": "accepted",
            "duplicate": all(result["duplicate"] for result in results),
            "investigation_id": opened[0] if opened else None,
            "investigation_ids": list(dict.fromkeys(opened)),
        },
    )


def _last_segment(handler: JsonHandler) -> str:
    return handler.parsed.path.rsplit("/", 1)[-1]


def _investigation(handler: JsonHandler) -> None:
    detail = investigation_detail(handler.store, _last_segment(handler))
    if detail is None:
        raise RequestError(404, "unknown investigation")
    handler.send_json(200, detail)


def _dependencies(handler: JsonHandler) -> None:
    service = _last_segment(handler)
    handler.send_json(
        200,
        {
            "service": service,
            "dependencies": handler.store.get_dependencies(service),
            "dependents": handler.store.get_dependents(service),
            "notes": handler.store.get_notes(service),
        },
    )


def _list_investigations(handler: JsonHandler) -> None:
    rows = handler.store.list_investigations(
        open_only=handler.query.get("open") == "1",
        limit=int_query(handler, "limit", 50, 1, 100),
        offset=int_query(handler, "offset", 0, 0, 10**6),
    )
    handler.send_json(200, {"investigations": [public_investigation(row) for row in rows]})


ControlPlaneHandler.routes = {
    ("GET", "/health"): _health,
    ("POST", "/webhooks/alerts"): _webhook,
    ("GET", "/investigations"): _list_investigations,
    ("GET", "/investigations/*"): _investigation,
    ("GET", "/dependencies/*"): _dependencies,
}


def serve_control_plane(host: str = "127.0.0.1", port: int = 8081, store: Optional[Store] = None) -> Any:
    store = store or build_store(dsn=os.environ.get("DATABASE_URL"), persist_path=os.environ.get("STORE_PATH"))
    setup_service_tracing("investigation-api")
    return serve(ControlPlaneHandler, host, port, {"store": store})
