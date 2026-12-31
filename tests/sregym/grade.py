"""Grade the diagnosis of a recording with the judge of SREGym.

    GEMINI_API_KEY=your-key python -m tests.sregym.grade sregym-memory-quota

A second model compares the diagnosis with the cause that SREGym knows, and answers a checklist. The grade is saved in
`grades/`. It needs Git and uv, but no cluster and none of the packages of this repo.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

from tests.publishing import problems as private_problems
from tests.sregym.cases import CASES, SREGYM_COMMIT
from tests.sregym.cluster import ClusterError
from tests.sregym.sregym_source import JUDGE_MODEL, GradeError, api_key, judge, prepare

FOLDER = Path(__file__).resolve().parent


def fingerprint(diagnosis: str) -> str:
    """Ties a grade to the text that was graded."""
    return hashlib.sha256(diagnosis.encode()).hexdigest()


def grade(recording: Path, out: Path) -> dict[str, Any]:
    recorded = json.loads(recording.read_text(encoding="utf-8"))
    case, diagnosis = CASES[recorded["task_id"]], recorded["final_answer"]
    found = {
        "task_id": case.task_id,
        "diagnosis_sha256": fingerprint(diagnosis),
        "judge_model": JUDGE_MODEL,
        "sregym_commit": SREGYM_COMMIT,
        **judge(case.problem, diagnosis),
    }
    saved = json.dumps(found, indent=2, ensure_ascii=False) + "\n"
    # The test of the whole folder would refuse these after the grade is committed.
    private = list(private_problems([(out.name, saved)]))
    if api_key() in saved or private:
        raise GradeError("; ".join(private) or "the grade holds the API key")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(saved, encoding="utf-8")
    return found


def summary(found: dict[str, Any]) -> str:
    """The scores alone. The evidence is text of a model, and stays in the file."""
    lines = [
        f"SREGym's judge ({found['judge_model']}) gave `{found['task_id']}` {found['score']:.2f} of 1. "
        f"The pass mark is {found['pass_mark']:.2f}, so the diagnosis **{'passed' if found['passed'] else 'did not pass'}**.",
        "",
        "| Part | Score | Answered no |",
        "| --- | --- | --- |",
    ]
    for part in found["parts"]:
        missed = [each["question"] for each in part["questions"] if each["answer"] == "no"]
        lines.append(f"| {part['name']} | {part['score']:.2f} | {' '.join(missed) or 'None'} |")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Grade the diagnosis of a recording with the judge of SREGym.")
    parser.add_argument("case", choices=CASES)
    step = parser.add_mutually_exclusive_group()
    step.add_argument("--prepare", action="store_true", help="only download SREGym and its packages, which needs no key")
    step.add_argument("--show", action="store_true", help="only print the saved grade as Markdown")
    arguments = parser.parse_args()
    out = FOLDER / "grades" / f"{arguments.case}.json"
    try:
        if arguments.show:
            print(summary(json.loads(out.read_text(encoding="utf-8"))))
            return 0
        prepare()
        if not arguments.prepare:
            print(summary(grade(FOLDER / "frozen" / f"{arguments.case}.json", out)))
    except (GradeError, ClusterError) as error:
        print(f"grade: {error}", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"grade: cannot read {error.filename}: {error.strerror}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
