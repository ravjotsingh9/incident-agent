"""Log lines of any length are read in linear time, and a line that is too long says that it was cut."""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone

import pytest

from incident_agent.tools.text import READ_LIMIT, log_lines

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
LABELLED = re.compile(r"\[([^\]]+)\] \[([^\]]*=[^\]]*)\] (.*)")


def seconds(line: str) -> float:
    """The least processor time of a few runs, so that other processes hardly count."""
    found = []
    for _ in range(3):
        started = time.thread_time()
        for _ in range(10):
            log_lines(line, NOW)
        found.append(time.thread_time() - started)
    return min(found)


@pytest.mark.parametrize("part", ["x", "-", "7", "x7", "xxxxxxx ", "\x1b[", "\x1b[1;"])
def test_the_time_does_not_grow_with_the_square_of_the_length(part: str) -> None:
    # 16 times the length takes at most 16 times as long, or 256 times when it grows with the square.
    # Both lines are below the limit, so the patterns read all of each.
    short = part * (500 // len(part))
    assert len(short * 16) <= READ_LIMIT
    assert seconds(short * 16) < 64 * seconds(short)


@pytest.mark.parametrize("start", ["", "[2026-01-01 10:00:00] [pod=web-1] "])
def test_a_line_of_a_million_letters_takes_less_than_a_second(start: str) -> None:
    started = time.monotonic()
    shown = log_lines(start + "x" * 1_000_000, NOW, LABELLED)
    assert time.monotonic() - started < 1
    assert len(shown) < READ_LIMIT + 200
    assert f"only the first {READ_LIMIT} of {len(start) + 1_000_000} characters" in shown


def test_a_line_at_the_limit_is_kept_whole() -> None:
    line = "x" * READ_LIMIT
    assert log_lines(line, NOW) == line


@pytest.mark.parametrize(("first", "second", "grouped"), [
    ("abcdef12", "ghijkl34", True),
    ("abcde12", "ghijk34", False),
    ("abcdefgh", "ijklmnop", False),
])
def test_a_word_with_a_digit_is_an_identifier_from_eight_characters(first: str, second: str, grouped: bool) -> None:
    shown = log_lines(f"job {first} failed\njob {second} failed", NOW)
    assert len(shown.splitlines()) == (1 if grouped else 2), shown
