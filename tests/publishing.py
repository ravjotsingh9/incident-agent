"""What must not be in a folder that becomes public: credentials, local paths, private addresses, and leftovers."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable

SKIPPED = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".build", "build", "dist", "capture"}
# `svc.cluster.local` is the same in every Kubernetes cluster, so it names no private host.
FORBIDDEN = {
    "a credential": r"\b(?:gh[pousr]_[A-Za-z0-9]{36}|github_pat_\w{22,}|AKIA[0-9A-Z]{16}|AIza[\w-]{35}|sk-[A-Za-z0-9_-]{32,}|xox[abpr]-[\w-]{10,})\b"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----|hooks\.slack\.com/services/T\w+/B\w+",
    "a local path": r"(?<![\w.])(?:/home/(?!user\b|app\b)\w+|/Users/\w+|[A-Z]:\\Users\\)",
    "a private address": r"https?://(?!(?:[\w-]+\.)+svc\.cluster\.local\b)(?:[\w-]+\.)+(?:corp|internal|intranet|lan|local)\b",
    "an internal document": r"docs/reviews/|REFACTOR-ROADMAP|Implementation prompt",
}


def published(root: Path) -> Iterable[tuple[str, str]]:
    """The name and text of every file that would be published."""
    for path in sorted(root.rglob("*")):
        name = path.relative_to(root)
        if path.is_file() and not SKIPPED & set(name.parts) and name.name != ".env" and not name.name.endswith(".pyc"):
            yield name.as_posix(), path.read_text(encoding="utf-8", errors="replace")


def problems(files: Iterable[tuple[str, str]]) -> list[str]:
    return [
        f"{name}:{number}: {reason}"
        for name, text in files
        if not name.endswith(("tests/publishing.py", "tests/test_docs.py"))
        for number, line in enumerate(text.splitlines(), 1)
        for reason, pattern in FORBIDDEN.items()
        if re.search(pattern, line)
    ]
