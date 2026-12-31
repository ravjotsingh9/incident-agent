"""HTTP services, trace headers, settings, and files, as core's own services use them."""

from incident_agent.shared.config import load_dotenv
from incident_agent.shared.httpapi import JsonHandler, RequestError, require_str, serve, server_url, start_in_thread
from incident_agent.shared.paths import atomic_write_json
from incident_agent.shared.tracing import client_span, inject_headers, setup_service_tracing
from incident_agent.shared.yamlutil import load_simple_yaml

__all__ = [
    "JsonHandler",
    "RequestError",
    "atomic_write_json",
    "client_span",
    "inject_headers",
    "load_dotenv",
    "load_simple_yaml",
    "require_str",
    "serve",
    "server_url",
    "setup_service_tracing",
    "start_in_thread",
]
