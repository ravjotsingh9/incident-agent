"""Let the judge of SREGym score one diagnosis. `tests.sregym.grade` runs this with the Python of SREGym, in its folder.

    python - <problem> <file with the diagnosis> <file for the grade> < judge.py

The judge, its checklist, and the known cause all come from SREGym. Nothing here reads a cluster.
"""

import json
import sys
from pathlib import Path

from kubernetes import config

# SREGym loads a kubeconfig before it describes a problem. This one leads nowhere.
NOWHERE = {
    "clusters": [{"name": "none", "cluster": {"server": "http://127.0.0.1:1"}}],
    "users": [{"name": "none", "user": {}}],
    "contexts": [{"name": "none", "context": {"cluster": "none", "user": "none"}}],
    "current-context": "none",
}


def main(problem: str, diagnosis: str, out: str) -> int:
    config.load_kube_config = lambda *_, **__: config.load_kube_config_from_dict(NOWHERE)
    from sregym.conductor.problems.registry import ProblemRegistry

    oracle = ProblemRegistry().get_problem(problem)().diagnosis_oracle
    if not isinstance(oracle.expected, str):
        raise TypeError(f"{problem} has more than one cause, and this script grades only one")
    # Not `oracle.evaluate`, which turns an error of the judge into a score of 0.
    report = oracle.judge.judge_detailed(Path(diagnosis).read_text(encoding="utf-8"), oracle.expected)
    if report.verdict is None:
        print(f"The judge gave no grade: {report.reasoning}", file=sys.stderr)
        return 1
    grade = {
        "passed": report.verdict.value == "True",
        "score": report.composite_score,
        "pass_mark": oracle.judge._threshold,
        "checklist_version": report.checklist_version,
        "parts": [
            {
                "name": part.dimension_name,
                "score": part.score,
                "questions": [
                    {"question": each.question_text, "answer": "yes" if each.answer else "no", "evidence": each.evidence}
                    for each in part.questions
                ],
            }
            for part in report.dimensions
        ],
    }
    Path(out).write_text(json.dumps(grade), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
