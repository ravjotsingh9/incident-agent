"""Write the scores of the saved recordings into the README of the repository.

    python -m tests.sregym.scores

It reads `frozen/` and `grades/`, and replaces only the text between the two markers. The recording workflow runs it, and
a test fails when the README is not in step. It needs no key and no package.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from tests.sregym.cases import CASES, HOTEL, SHOP, SOCIAL
from tests.sregym.grade import fingerprint

FOLDER = Path(__file__).resolve().parent
README = FOLDER.parents[1] / "README.md"
START, END = "<!-- scores: written by python -m tests.sregym.scores -->", "<!-- /scores -->"
APPLICATIONS = {HOTEL.namespace: "Hotel reservation", SHOP.namespace: "Online shop", SOCIAL.namespace: "Social network"}


def table(folder: Path = FOLDER) -> str:
    """The scores as Markdown, in the order of `cases.py`. It holds numbers of a grade, and no text of a model."""
    rows, graded, passed = [], 0, 0
    for name, case in CASES.items():
        recording, saved = folder / "frozen" / f"{name}.json", folder / "grades" / f"{name}.json"
        if not recording.exists():
            continue
        diagnosis = json.loads(recording.read_text(encoding="utf-8"))["final_answer"]
        grade = json.loads(saved.read_text(encoding="utf-8")) if saved.exists() else None
        score = result = "Not graded"
        # A grade of an older recording says nothing about this one.
        if grade and grade["diagnosis_sha256"] == fingerprint(diagnosis):
            graded, passed = graded + 1, passed + bool(grade["passed"])
            score = f"[{grade['score']:.2f}](tests/sregym/grades/{name}.json)"
            result = "Passed" if grade["passed"] else "Did not pass"
        cause = case.cause[0].upper() + case.cause[1:]
        rows.append(f"| [{cause}](tests/sregym/frozen/{name}.json) | {APPLICATIONS[case.namespace]} | {score} | {result} |")
    if not rows:
        return "No problem is recorded yet."
    return "\n".join([
        f"**{passed} of {graded} graded diagnoses passed.** {len(rows)} of {len(CASES)} problems are recorded so far.",
        "",
        "| Fault to find | Application | Score (0 to 1) | Result |",
        "| --- | --- | --- | --- |",
        *rows,
    ])


def updated(readme: str, scores: str) -> str:
    before, start, rest = readme.partition(START)
    _, end, after = rest.partition(END)
    if not start or not end:
        raise ValueError(f"README.md has to contain {START} and then {END}")
    return f"{before}{START}\n\n{scores}\n\n{END}{after}"


def main() -> int:
    try:
        README.write_text(updated(README.read_text(encoding="utf-8"), table()), encoding="utf-8")
    except ValueError as error:
        print(f"scores: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
