"""How another package adds a panel to the console.

The program that starts the console passes its extensions. Nothing is found by itself. Routes are
served under `/api/ext/<name>/` and files under `/ext/<name>/`, behind the same checks as core's own.
An extension is trusted code in the console process.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

from incident_agent.shared.httpapi import HandlerFn, JsonHandler
from incident_agent.shared.system import ConfigurationError
from incident_agent.storage.store import Store

LOG = logging.getLogger(__name__)
_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")
_PATH = re.compile(r"(?:/[A-Za-z0-9_-]+)+")
_FILE = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+")


@dataclass(frozen=True)
class ConsoleExtension:
    # Lower-case letters, digits, and "-". It is part of every address.
    name: str
    # The heading of the panel.
    title: str
    static_dir: Path
    # File name -> content type. No other file is served.
    static_files: Mapping[str, str]
    # The declared file that exports `render(panel, data, helpers)`.
    module: str
    # ("POST", "/inject") -> function(handler). The method is GET or POST.
    routes: Mapping[tuple[str, str], HandlerFn] = field(default_factory=dict)
    # Store -> data for `render`, read with every refresh of the page.
    overview: Optional[Callable[[Store], dict[str, Any]]] = None


def _problem(extension: ConsoleExtension) -> str:
    if not _NAME.fullmatch(extension.name):
        return "its name is not valid"
    for method, path in extension.routes:
        if method not in {"GET", "POST"} or not _PATH.fullmatch(path):
            return f"its route {method} {path} is not valid"
    folder = extension.static_dir.resolve()
    for name in extension.static_files:
        if not _FILE.fullmatch(name) or (folder / name).resolve().parent != folder or not (folder / name).is_file():
            return f"its file {name} is not in its folder"
    if extension.module not in extension.static_files:
        return f"its module {extension.module} is not a declared file"
    return ""


def extension_routes(extensions: Iterable[ConsoleExtension]) -> dict[tuple[str, str], HandlerFn]:
    """The routes of every extension under its own name. A wrong or repeated one is refused."""
    routes: dict[tuple[str, str], HandlerFn] = {}
    names: set[str] = set()
    for extension in extensions:
        problem = "its name is used twice" if extension.name in names else _problem(extension)
        if problem:
            raise ConfigurationError(f"console extension {extension.name!r} is refused: {problem}")
        names.add(extension.name)
        for (method, path), handle in extension.routes.items():
            routes[(method, f"/api/ext/{extension.name}{path}")] = handle
        for name, content_type in extension.static_files.items():
            routes[("GET", f"/ext/{extension.name}/{name}")] = _file(extension.static_dir / name, content_type)
    return routes


def _file(path: Path, content_type: str) -> HandlerFn:
    def send(handler: JsonHandler) -> None:
        handler.send_text(200, path.read_text(encoding="utf-8"), content_type)

    return send


def extension_data(extensions: Iterable[ConsoleExtension], store: Store) -> list[dict[str, Any]]:
    """What the page needs for each panel. One that fails says so, and the others still work."""
    rows = []
    for extension in extensions:
        row: dict[str, Any] = {"name": extension.name, "title": extension.title, "module": f"/ext/{extension.name}/{extension.module}"}
        try:
            row.update(data=extension.overview(store) if extension.overview else {}, failed=False)
        except Exception as exc:  # noqa: BLE001 - the page must still show investigations and approvals
            LOG.error("extension %s has no page data: %r", extension.name, exc)
            row.update(data=None, failed=True)
        rows.append(row)
    return rows
