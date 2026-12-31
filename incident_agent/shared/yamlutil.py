"""Reads YAML settings files with PyYAML. It is stricter than PyYAML where a mistake would pass unseen."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml


class _Reader(yaml.SafeLoader):
    """The safe loader, which builds plain values only and refuses object tags."""


# PyYAML follows YAML 1.1, where 7e-1 without a dot is text. In YAML 1.2 it is a number, as people expect.
_Reader.add_implicit_resolver("tag:yaml.org,2002:float", re.compile(r"[-+]?[0-9]+[eE][-+]?[0-9]+$"), list("-+0123456789"))
# YAML 1.1 reads 010 as 8 and 1:30 as 90. A limit written like that would change unseen.
_TWO_READINGS = re.compile(r"[-+]?0[0-9_]+$|.*:")


def _number(reader: _Reader, node: yaml.ScalarNode) -> Any:
    if _TWO_READINGS.match(node.value):
        raise yaml.constructor.ConstructorError(
            problem=f"{node.value} can be read as more than one number. Write a plain number, or quotes for text", problem_mark=node.start_mark
        )
    return reader.construct_yaml_int(node) if node.tag.endswith(":int") else reader.construct_yaml_float(node)


for _tag in ("int", "float"):
    _Reader.add_constructor(f"tag:yaml.org,2002:{_tag}", _number)


def load_simple_yaml(path: Path) -> dict[str, Any]:
    """The mapping in a YAML file. An empty file is an empty mapping. Raises ValueError, which names the file."""
    try:
        return parse_simple_yaml(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"{path.name}: {exc}") from exc


def parse_simple_yaml(text: str) -> dict[str, Any]:
    try:
        reader = _Reader(text)
        document = reader.get_single_node()
        _refuse_repeated_keys(document)
        value = None if document is None else reader.construct_document(document)
    except yaml.YAMLError as exc:
        raise ValueError(_reason(exc, text)) from exc
    except (AttributeError, LookupError) as exc:
        # PyYAML fails this way on a value that does not fit its tag, such as `!!bool maybe`.
        raise ValueError(f"a value does not fit its tag: {exc}") from exc
    except RecursionError:
        raise ValueError("it is nested too deeply") from None
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"expected keys with values, got a {type(value).__name__}")
    return value


def _refuse_repeated_keys(document: Any) -> None:
    """PyYAML keeps the last of two equal keys and says nothing, so a setting could be replaced unseen."""
    waiting, seen = [document], set()
    while waiting:
        node = waiting.pop()
        # An alias is the same node again, and it can stand inside itself.
        if not isinstance(node, yaml.CollectionNode) or id(node) in seen:
            continue
        seen.add(id(node))
        if not isinstance(node, yaml.MappingNode):
            waiting += node.value
            continue
        names: set[tuple[str, str]] = set()
        for key, value in node.value:
            waiting += [key, value]
            if not isinstance(key, yaml.ScalarNode):
                continue
            if (key.tag, key.value) in names:
                raise ValueError(f"line {key.start_mark.line + 1}: {key.value} is set more than once")
            names.add((key.tag, key.value))


def _reason(exc: yaml.YAMLError, text: str) -> str:
    """The error on one line, with the line of the file that it is about."""
    lines = text.splitlines()
    for mark in (getattr(exc, "problem_mark", None), getattr(exc, "context_mark", None)):
        # A problem at the end of the file has no line of its own.
        if mark is not None and mark.line < len(lines):
            return f"line {mark.line + 1}, {lines[mark.line].strip()!r}: {getattr(exc, 'problem', None) or 'invalid YAML'}"
    return " ".join(str(exc).split())
