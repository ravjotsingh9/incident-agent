"""investigation-api process entrypoint."""

import logging
import os

from incident_agent.intake.control_plane import serve_control_plane
from incident_agent.shared.config import check_number_settings, configure_logging, service_port
from incident_agent.shared.httpapi import serve_until_stopped
from incident_agent.shared.system import ConfigurationError

LOG = logging.getLogger(__name__)


def main() -> int:
    configure_logging("investigation-api")
    host = os.environ.get("HOST") or "127.0.0.1"
    try:
        check_number_settings()
        port = service_port(8081)
    except ConfigurationError as exc:
        LOG.error("%s", exc)
        return 2
    serve_until_stopped(serve_control_plane(host, port))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
