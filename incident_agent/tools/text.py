"""Shortens text from commands and servers, so that a model reads what matters first."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Optional

# Characters of one result that are stored. The model reads them in pages.
STORED_LIMIT = 40000
# Distinct log lines shown for each pod when a search finds several pods.
LINES_PER_POD = 6
LINE_LIMIT = 600
# Characters of one log line that are read at all. Whoever writes a log decides how long its lines are.
READ_LIMIT = 10000
# Long words and numbers. A lookahead for a digit here would read a long word again from each of its characters.
_WORD = re.compile(r"[0-9a-zA-Z-]{8,}|\d+")
_DIGIT = re.compile(r"\d")
# Runs on the whole text. It takes linear time, because no match can start inside another attempt.
_COLOR = re.compile(r"\x1b\[[0-9;]*m")


def as_text(text: str) -> dict[str, Any]:
    text = text.strip()
    if len(text) <= STORED_LIMIT:
        return {"text": text or "Nothing found."}
    return {"text": text[:STORED_LIMIT], "cut": f"Only the first {STORED_LIMIT} of {len(text)} characters are kept."}


def read_time() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def newest_first(text: str, header: bool = False) -> str:
    lines = text.strip().splitlines()
    kept = lines[:1] if header else []
    return "\n".join(kept + lines[len(kept):][::-1])


def _message(line: str) -> str:
    """The line without its numbers and long identifiers, which make repeats of one message look different."""
    return _WORD.sub(lambda word: "#" if _DIGIT.search(word[0]) else word[0], line)


def _cut(line: str) -> str:
    if len(line) <= READ_LIMIT:
        return line
    return f"{line[:READ_LIMIT]}… (only the first {READ_LIMIT} of {len(line)} characters of this line are kept)"


def log_lines(text: str, now: datetime, labelled: "Optional[re.Pattern[str]]" = None) -> str:
    """One line for each pod and message. The labels and the repeats hide the few lines that matter.

    `labelled` matches the time, the labels, and the message of a line from a log server.
    """
    kept: dict[tuple[str, str], list[Any]] = {}
    for line in map(_cut, _COLOR.sub("", text).splitlines()):
        found = labelled.match(line) if labelled else None
        if found is None:
            kept.setdefault(("", _message(line)), [line, 0])[1] += 1
            continue
        when, labels, message = found.groups()
        named = re.search(r"\bpod=([^,\]]+)", labels)
        source = f"[{when}] [pod={named[1] if named else 'unknown'}]"
        kept.setdefault((named[1] if named else "", _message(message)), [f"{source} {message}", 0])[1] += 1
    # One loud pod must not push the others off the first page.
    several = len({pod for pod, _ in kept}) > 1
    shown: dict[str, int] = {}
    lines = []
    for (pod, _), (line, count) in kept.items():
        shown[pod] = shown.get(pod, 0) + 1
        if several and pod and shown[pod] > LINES_PER_POD:
            continue
        short = line[:LINE_LIMIT] + "…" if several and len(line) > LINE_LIMIT else line
        lines.append(short + _repeats(line, count, now))
    left_out = [f"{pod} ({count - LINES_PER_POD})" for pod, count in shown.items() if several and pod and count > LINES_PER_POD]
    if left_out:
        lines.append(f"Further lines were left out. Search for the pod to read them: {', '.join(left_out)}")
    return "\n".join(lines)


def _repeats(line: str, count: int, now: datetime) -> str:
    """How often and how long ago, because a model compares times badly."""
    notes = [f"x{count}"] if count > 1 else []
    try:
        seen = datetime.fromisoformat(line.lstrip("[")[:19]).replace(tzinfo=timezone.utc)
        notes.append(f"last seen {max(0, round((now - seen).total_seconds()))} s ago")
    except ValueError:
        pass
    return f" ({', '.join(notes)})" if notes else ""
