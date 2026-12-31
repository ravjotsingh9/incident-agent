"""The YAML reader: all of YAML, plain values only, and no mistake that passes unseen."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from incident_agent.api.services import load_simple_yaml


def load(tmp_path: Path, text: str) -> Any:
    path = tmp_path / "settings.yaml"
    path.write_text(text, encoding="utf-8")
    return load_simple_yaml(path)


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("allowlist: [fix, wipe]", {"allowlist": ["fix", "wipe"]}),
        ("names:\n  - 'a # b' # a comment", {"names": ["a # b"]}),
        ("floor: 7e-1\nwait: 1E3\nless: -2e+1", {"floor": 0.7, "wait": 1000.0, "less": -20.0}),
        ("commit: 7e1f\nquoted: '7e-1'", {"commit": "7e1f", "quoted": "7e-1"}),
        ("a:\n  b:\n    - c: 1", {"a": {"b": [{"c": 1}]}}),
        ("allowlist:", {"allowlist": None}),
        ("base: &base {a: 1, b: 2}\nmore:\n  <<: *base\n  a: 3", {"base": {"a": 1, "b": 2}, "more": {"a": 3, "b": 2}}),
        ("", {}),
        ("# only a comment\n", {}),
        ("---\n", {}),
        ("a: 0\nb: 10\nc: -5\nd: 1_000\ne: 0x1f\nf: 0.5\ng: +1.0", {"a": 0, "b": 10, "c": -5, "d": 1000, "e": 31, "f": 0.5, "g": 1.0}),
        ("code: '010'\ntime: '1:30'", {"code": "010", "time": "1:30"}),
    ],
)
def test_yaml_loads_as_yaml_defines_it(text: str, value: Any, tmp_path: Path) -> None:
    assert load(tmp_path, text) == value


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("a: 1\nb: [1, 2", "line 2"),
        ("a: 1\nwait: 0100", "line 2.*0100 can be read as more than one number"),
        ("wait: -010", "more than one number"),
        ("wait: 1:30", "line 1.*1:30 can be read as more than one number"),
        ("wait: 1:30.5", "more than one number"),
        ("list: [1, 010]", "more than one number"),
        ("a: 1\n\tb: 2", "line 2.*b: 2"),
        ("a: 1\n---\nb: 2", "line 2"),  # A second document would be left out.
        ("- a\n- b", "got a list"),
        ("only text", "got a str"),
        ("a: 1\nb: 2\na: 3", "line 3: a is set more than once"),
        ("a: 1\n'a': 3", "a is set more than once"),
        ("top: {a: 1, a: 2}", "a is set more than once"),
        ("list:\n  - a: 1\n    a: 2", "line 3: a is set more than once"),
        ("a: !!python/object/apply:os.system ['true']", "line 1.*python/object"),
        ("a: !custom 1", "line 1.*!custom"),
        ("a: !!bool maybe", "does not fit its tag"),
        ("a: 2026-13-45", "month"),
        ("? [a]\n: 1", "unhashable"),
        ("a: \x01", "special characters"),
        ("a: " + "[" * 5000, "nested too deeply"),
    ],
)
def test_a_wrong_file_is_refused_with_its_name(text: str, reason: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=rf"^settings\.yaml: .*{reason}"):
        load(tmp_path, text)


def test_a_file_that_is_not_text_is_refused_with_its_name(tmp_path: Path) -> None:
    (tmp_path / "settings.yaml").write_bytes(b"a: \xff\n")
    with pytest.raises(ValueError, match=r"^settings\.yaml: "):
        load_simple_yaml(tmp_path / "settings.yaml")


def test_a_list_that_holds_itself_does_not_hang_the_reader(tmp_path: Path) -> None:
    value = load(tmp_path, "a: &a [1, *a]")
    assert value["a"][1] is value["a"]
