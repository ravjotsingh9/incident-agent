"""Hides credentials in Kubernetes objects before a model, the store, or a trace gets them.

Every value of a Secret is hidden. Elsewhere the name decides: an entry with a `name` and a `value`, a key of a
ConfigMap, or a line of its text. In doubt, these rules hide more than the credential. A fingerprint takes the place
of the value, so equal values can still be compared. docs/security.md says what this does not find.

Whoever can write to the cluster decides what is read here, so each rule takes linear time.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import secrets
from typing import Any

import yaml

_CREDENTIAL = r"(?:pass|pwd|secret|token|credential|authorization|cookie|(?:api|access|account|auth|encryption|master|private|signing)[_.-]?key)"
_NAMED = re.compile(_CREDENTIAL, re.IGNORECASE)
# The name and separator of `DB_PASSWORD=x`, `password: x`, and `"apiKey": "x"`. The limits keep the time linear.
_LINE = re.compile(rf"""(?<![\w.-])[\w.-]{{0,100}}{_CREDENTIAL}[\w.-]{{0,100}}["']?[ \t]*[:=]""", re.IGNORECASE)
_LAST_APPLIED = "kubectl.kubernetes.io/last-applied-configuration"
# Brackets inside a string do not count, and neither do they when a quote is not what it seems, so both are tried.
_STRING = re.compile(r""""[^"]*"|'[^']*'""")

# `kubectl describe` prints these in a fixed form, in which only `env` holds values that `hide` hides. Of any other kind
# it prints every field in a form of its own, so the text for a model is made from the hidden object instead. `Secret` must
# stay out: `kubectl` prints the decoded token of a service account. The object that was read decides, and not the kind as asked.
_DESCRIBED = {
    "": {"Endpoints", "LimitRange", "Namespace", "Node", "PersistentVolume", "PersistentVolumeClaim", "Pod", "ReplicationController", "ResourceQuota", "Service", "ServiceAccount"},
    "apps": {"DaemonSet", "Deployment", "ReplicaSet", "StatefulSet"},
    "autoscaling": {"HorizontalPodAutoscaler"},
    "batch": {"CronJob", "Job"},
    "networking.k8s.io": {"Ingress", "NetworkPolicy"},
    "policy": {"PodDisruptionBudget"},
}
# With more hidden values than this, or with one that kubectl prints in another form, the object is shown as well.
_MOST_VALUES = 500
_REFORMATTED = re.compile(r"[^\S \n\t]|[\x00-\x08\x0e-\x1f\x7f-\x9f]")
# How kubectl prints an `env` entry without a literal value. Another container can have one under the same name.
_REFERENCE = re.compile(r"<set to the key '[^']*' (?:in secret|of config map) '[^']*'>\s+Optional: \w+")
# A shorter value is found by its name only. Removing each `true` or `admin` would make a description useless.
_SEARCHED_LENGTH = 8


def looks_like_credential(name: str) -> bool:
    return _NAMED.search(name) is not None


class Hider:
    """Hides the values of one run. Equal values get equal fingerprints."""

    def __init__(self, key: bytes | None = None) -> None:
        # New for each run, so a fingerprint in a stored record cannot be looked up later.
        self._key = key or secrets.token_bytes(32)

    def hide(self, value: Any, found: list[tuple[str, str]] | None = None) -> Any:
        """A copy without credentials. `found` collects the names and values that `hide_in_description` looks for."""
        found = [] if found is None else found
        if isinstance(value, list):
            return [self.hide(item, found) for item in value]
        if not isinstance(value, dict):
            return value
        kind, name = value.get("kind"), value.get("name")
        copy: dict[str, Any] = {}
        for key, item in value.items():
            if key == _LAST_APPLIED:
                continue  # A second copy of the object, as text.
            if kind == "Secret" and key in ("data", "stringData") and isinstance(item, dict):
                copy[key] = {each: self.fingerprint(text, encoded=key == "data") for each, text in item.items()}
            elif kind == "ConfigMap" and key == "binaryData" and isinstance(item, dict):
                copy[key] = {each: self.fingerprint(text, encoded=True) for each, text in item.items()}
            elif kind == "ConfigMap" and key == "data" and isinstance(item, dict):
                copy[key] = {each: self.fingerprint(text) if _NAMED.search(each) else self.hide_in_text(str(text or "")) for each, text in item.items()}
            elif key == "value" and isinstance(name, str) and _NAMED.search(name) and item not in (None, ""):
                found.append((name, item if isinstance(item, str) else json.dumps(item)))
                copy[key] = self.fingerprint(item)
            else:
                copy[key] = self.hide(item, found)
        return copy

    def hide_in_text(self, text: str) -> str:
        """The text of a file without what follows a credential's name: the rest of its line, and the lines that continue it."""
        lines = text.split("\n")
        shown, position = [], 0
        while position < len(lines):
            line = lines[position]
            match = _LINE.search(line)
            end = position + 1
            if match:
                end = _value_end(lines, position, match)
                value = "\n".join([line[match.end():], *lines[position + 1 : end]])
                if value.strip():
                    line = f"{line[:match.end()]} {self._mark(_plain(value))}"
            shown.append(line)
            position = end
        return "\n".join(shown)

    def hide_in_description(self, text: str, found: list[tuple[str, str]]) -> str:
        """The text of `kubectl describe` without what `hide` found in the same object, which `can_describe` accepted."""
        text = self._hide_entries(text, found)
        # A value can be repeated in another place, such as an argument of the command.
        for piece, value in sorted(_pieces(found), key=lambda pair: (-len(pair[0]), pair)):
            text = text.replace(piece, self._mark(value))
        return text

    def fingerprint(self, value: Any, encoded: bool = False) -> dict[str, Any]:
        raw = (value if isinstance(value, str) else json.dumps(value) if value else "").encode("utf-8", "surrogatepass")
        if encoded:
            try:
                raw = base64.b64decode(raw, validate=True)
            except binascii.Error:
                pass
        return {"length": len(raw), "fingerprint": hmac.new(self._key, raw, hashlib.sha256).hexdigest()[:12]}

    def _hide_entries(self, text: str, found: list[tuple[str, str]]) -> str:
        """Hides each `NAME:  value` with the deeper lines below it, which are the further lines of the value."""
        # Equal words count as the same value, because kubectl changes the spaces between them.
        values = {(name, tuple(value.split())): value for name, value in found}
        # A name can hold a colon, so it is looked up by its part before the first one.
        names: dict[str, set[str]] = {}
        for each, _ in found:
            names.setdefault(each.split(":")[0].strip(), set()).add(each)
        lines = text.split("\n")
        shown, position = [], 0
        while position < len(lines):
            line = lines[position]
            entry, end = line.strip(), position + 1
            # kubectl keeps a space at the end of a name.
            name = next((each for each in names.get(entry.split(":")[0].strip(), ()) if entry.startswith(f"{each.lstrip()}:")), None)
            if name is not None:
                end = _block_end(lines, position, _indent(line))
                start = _indent(line) + len(name.lstrip()) + 1
                value = " ".join([line[start:], *lines[position + 1 : end]]).strip()
                hidden = values.get((name, tuple(value.split())))
                if hidden is not None or not _REFERENCE.fullmatch(value):
                    line = f"{line[:start]}  {self._mark(hidden) if hidden is not None else '<hidden>'}"
            shown.append(line)
            position = end
        return "\n".join(shown)

    def _mark(self, value: str) -> str:
        shown = self.fingerprint(value)
        return f"<hidden, length {shown['length']}, fingerprint {shown['fingerprint']}>"


def can_describe(item: dict[str, Any], found: list[tuple[str, str]]) -> bool:
    """Whether the text of `kubectl describe` can be used, because every value in `found` can be found in it."""
    group = str(item.get("apiVersion") or "").rpartition("/")[0]
    known = item.get("kind") in _DESCRIBED.get(group, ()) and not any(_REFORMATTED.search(value) for _, value in found)
    return known and len(found) <= _MOST_VALUES and len(_pieces(found)) <= _MOST_VALUES


def _pieces(found: list[tuple[str, str]]) -> set[tuple[str, str]]:
    """The parts of each value that kubectl prints unchanged, with their value. It aligns lines and tabs."""
    parts = {(part.strip(), value) for _, value in found for part in re.split(r"[\n\t]", value)}
    return {pair for pair in parts if len(pair[0]) >= _SEARCHED_LENGTH}


def as_description(item: dict[str, Any], events: str) -> str:
    """A description made from an object that is hidden already. It starts like that of `kubectl describe`."""
    metadata = item.get("metadata") or {}
    head = "".join(f"{key.title()}:  {metadata[key]}\n" for key in ("name", "namespace") if metadata.get(key))
    return f"{head}{yaml.safe_dump(item, sort_keys=False, allow_unicode=True, width=1000)}Events:\n{events}"


def _value_end(lines: list[str], start: int, match: "re.Match[str]") -> int:
    """The first line after the value. It is the last one that any of the usual formats would still count to the value."""
    line, rest = lines[start], lines[start][match.end():].strip()
    before = line[: match.start()]
    # The key of a list item starts after the dash, and a quoted key at its quote.
    indent = len(before.rstrip("\"'")) if not before.strip(" \t-\"'") else _indent(line)
    if "<<" in rest:
        return len(lines)
    ends = [_block_end(lines, start, indent, not rest)]
    if "-----BEGIN" in rest and "-----END" not in rest:
        ends.append(_after(lines, start, lambda later: "-----END" in later))
    if rest.startswith(("[", "{", "(", "$(")) or rest.endswith(("[", "{", "(")):
        ends += [_bracket_end(lines, start, match.end(), strings) for strings in (True, False)]
    for quote in "\"'`":
        if _open(rest, quote):
            triple = quote * 3
            ends.append(_after(lines, start, lambda later, quote=quote, triple=triple: triple in later if triple in rest else _odd(later, quote)))
    ends.append(_quoted_end(lines, start, match.end()))
    if sum(map(before.count, "{[")) > sum(map(before.count, "}]")) and not re.search(r"[,}\]]", rest):
        # Inside brackets, a value without quotes can go on in the next lines, up to a comma or the end of the brackets.
        ends.append(_after(lines, start, lambda later: re.search(r"[,}\]]", later)))
    end = start + 1
    while end < len(lines) and lines[end - 1].rstrip().endswith("\\"):
        end += 1
    return max(end, *ends)


def _bracket_end(lines: list[str], start: int, column: int, strings: bool) -> int:
    """The end when every bracket that the value opens is closed again."""
    depth = 0
    for number in range(start, len(lines)):
        text = lines[start][column:] if number == start else lines[number]
        text = text if strings else _STRING.sub("", text)
        depth += sum(map(text.count, "[{(")) - sum(map(text.count, "]})"))
        if depth <= 0:
            return number + 1
    return len(lines)


def _quoted_end(lines: list[str], start: int, column: int) -> int:
    """The end when each quote opens or closes a string, as in a shell: `'a'"'"'` ends inside a string."""
    inside, text = "", lines[start][column:]
    for number in range(start, len(lines)):
        for quote in re.findall(r"[\"']", text if number == start else lines[number]):
            inside = quote if not inside else "" if quote == inside else inside
        if not inside:
            return number + 1
    return len(lines)


def _block_end(lines: list[str], start: int, indent: int, items: bool = False) -> int:
    """The first line that is not deeper than `indent`. With `items`, the dashes of a list may start at `indent` too."""
    end = kept = start + 1
    while end < len(lines):
        line = lines[end]
        if line.strip():
            if _indent(line) < indent or (_indent(line) == indent and not (items and line.strip().startswith("-"))):
                break
            kept = end + 1
        end += 1
    return kept


def _after(lines: list[str], start: int, closes: Any) -> int:
    return next((number + 1 for number in range(start + 1, len(lines)) if closes(lines[number])), len(lines))


def _open(rest: str, quote: str) -> bool:
    """Formats differ in whether a backslash escapes a quote, so the value counts as open when one reading says so."""
    return bool(rest.count(quote) % 2) or _odd(rest, quote)


def _odd(line: str, quote: str) -> bool:
    return bool((line if quote == "'" else re.sub(r"\\.", "", line)).count(quote) % 2)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _plain(value: str) -> str:
    """Without the quotes around it, so the same credential has the same fingerprint in a file and in `env`."""
    value = value.strip().rstrip(",")
    quote = value[:1]
    return value[1:-1] if len(value) > 1 and quote in "\"'" and value[-1] == quote and value.count(quote) == 2 else value
