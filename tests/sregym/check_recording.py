"""Refuse a new recording that shows no real investigation, or that holds something private.

    python -m tests.sregym.check_recording capture/<case>-live.json [other files] [--kubeconfig capture/kubeconfig]

The first file is the run that `tests.sregym.agent` wrote. A frozen run leaves failed model calls out, so it cannot be
checked for them. Every file is searched for credentials.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import re
import sys
from pathlib import Path
from typing import Any, Iterator, Optional

import yaml

from tests.publishing import problems as unpublishable
from tests.sregym.cases import CASES

CREDENTIAL_FIELDS = ("client-certificate-data", "client-key-data", "token", "password")
TOKEN = re.compile(r"eyJ[\w-]{8,}\.eyJ[\w-]{8,}\.[\w-]{8,}|PRIVATE KEY-----")


def _spans(nodes: list[dict[str, Any]], operation: str) -> Iterator[dict[str, Any]]:
    for node in nodes:
        if (node.get("attributes") or {}).get("gen_ai.operation.name") == operation:
            yield node
        yield from _spans(node.get("children") or [], operation)


def _read_the_cluster(call: dict[str, Any]) -> bool:
    result = json.loads(call["attributes"].get("gen_ai.tool.call.result") or "{}")
    return result.get("source") == "kubernetes" and not result.get("error") and not result.get("degraded")


def _run_problems(run: dict[str, Any]) -> Iterator[str]:
    roots = run["trace"]["roots"]
    if not any(_read_the_cluster(call) for call in _spans(roots, "execute_tool")):
        yield "it has no tool call that read the cluster"
    model_calls = list(_spans(roots, "chat"))
    if not model_calls or model_calls[-1]["status"] == "ERROR":
        yield "its last model call failed"
    case = CASES.get(run["task"]["id"])
    if case is None:
        yield "it belongs to no known case"
    elif not (run["final_answer"] or "").strip():
        yield "it has no diagnosis"
    elif not case.accepts(run["final_answer"]):
        yield f"its diagnosis does not name {case.cause}"


def _credentials(kubeconfig: Path) -> Iterator[tuple[str, str]]:
    """The secret values of a kubeconfig, as they are stored and decoded, one line at a time."""
    config = yaml.safe_load(kubeconfig.read_text(encoding="utf-8")) or {}
    for entry in config.get("users") or []:
        for field in CREDENTIAL_FIELDS:
            stored = (entry.get("user") or {}).get(field)
            if not stored:
                continue
            yield field, stored
            if field.endswith("-data"):
                try:
                    decoded = base64.b64decode(stored, validate=True).decode()
                except (binascii.Error, UnicodeDecodeError):
                    continue
                # The BEGIN and END lines are the same in every certificate.
                yield from ((field, line) for line in decoded.splitlines() if line and not line.startswith("-----"))


def private_problems(texts: dict[str, str], kubeconfig: Optional[Path]) -> Iterator[str]:
    """Names what was found and where, but never the value."""
    credentials = list(_credentials(kubeconfig)) if kubeconfig else []
    if kubeconfig and not credentials:
        yield f"{kubeconfig} has no credentials to look for"
    for name, text in texts.items():
        for field in dict.fromkeys(field for field, value in credentials if value in text):
            yield f"{name} holds the {field} of the cluster"
        if TOKEN.search(text):
            yield f"{name} holds a token or a private key"
    # The test of the whole folder would refuse these after the recording is committed.
    yield from unpublishable(texts.items())


def check(run: Path, others: list[Path], kubeconfig: Optional[Path] = None) -> list[str]:
    """Why the recording is not fit to publish. Empty when it is."""
    try:
        texts = {str(path): path.read_text(encoding="utf-8") for path in (run, *others)}
        return [*_run_problems(json.loads(texts[str(run)])), *private_problems(texts, kubeconfig)]
    except OSError as error:
        return [f"cannot read {error.filename}: {error.strerror}"]
    except (ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError) as error:
        # Not the text of the error, which can hold a part of the file.
        return [f"a file does not have the expected form ({type(error).__name__})"]


def last_replies(path: Path, kubeconfig: Optional[Path], count: int = 2) -> Iterator[str]:
    """What the model said at the end of a refused run, one line for each reply. They show why it has no diagnosis.

    The log of a workflow is public, so nothing is shown when the run holds something private, or was not searched for it.
    """
    text = path.read_text(encoding="utf-8")
    if kubeconfig is None or any(private_problems({str(path): text}, kubeconfig)):
        return
    for call in list(_spans(json.loads(text)["trace"]["roots"], "chat"))[-count:]:
        for reply in json.loads(call["attributes"].get("gen_ai.output.messages") or "[]"):
            shown = {"content": reply.get("content"), "tools": [each.get("name") for each in reply.get("tool_calls") or []]}
            if reply.get("incomplete"):
                shown["incomplete"] = reply["incomplete"]
            # JSON keeps it on one line, so GitHub takes no line of it for a command.
            yield json.dumps(shown, ensure_ascii=False)


def main() -> int:
    parser = argparse.ArgumentParser(description="Refuse a new recording that is not fit to publish.")
    parser.add_argument("run", type=Path, help="the run that tests.sregym.agent wrote")
    parser.add_argument("others", type=Path, nargs="*", help="more files to search for credentials")
    parser.add_argument("--kubeconfig", type=Path, help="look for the credentials in this file")
    arguments = parser.parse_args()
    found = check(arguments.run, arguments.others, arguments.kubeconfig)
    for problem in found:
        print(f"refused: {problem}", file=sys.stderr)
    if found:
        try:
            for reply in last_replies(arguments.run, arguments.kubeconfig):
                print(f"last reply of the model: {reply}")
        except (OSError, ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError):
            print("The last replies of the model cannot be shown.")
    if not found:
        print("The recording is fit to publish. Read it before you merge it.")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
