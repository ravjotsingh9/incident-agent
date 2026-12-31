"""The web console, and panels that another package adds to it."""

from incident_agent.console.console_app import close_open_work, serve_console, wait_until_clear
from incident_agent.console.extension import ConsoleExtension

__all__ = ["ConsoleExtension", "close_open_work", "serve_console", "wait_until_clear"]
