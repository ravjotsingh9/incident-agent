"""What runs with the Python of SREGym, in its folder. `tests.sregym.sregym_source` starts it.

    describe <problem> <out>            what SREGym tells an agent about a problem
    proxy <out>                         the view of the cluster that SREGym gives to its agents, until the input ends
    judge <problem> <diagnosis> <out>   the grade of a diagnosis

The texts, the view, the judge, its checklist, and the known causes all come from SREGym. Only `proxy` reads a cluster.
"""

import json
import sys
from pathlib import Path
from typing import Any


def _problem(name: str) -> Any:
    from sregym.conductor.problems.registry import ProblemRegistry

    return ProblemRegistry().get_problem(name)()


def describe(problem: str, out: str) -> int:
    app = _problem(problem).app
    # The same as `/get_app`, which the agents of SREGym read.
    found = {
        "app": app.app_name,
        "description": str(app.description),
        "namespace": app.namespace,
        "namespaces": getattr(app, "namespaces", None) or [app.namespace],
    }
    Path(out).write_text(json.dumps(found), encoding="utf-8")
    return 0


def proxy(out: str) -> int:
    from sregym.service.k8s_proxy import start_proxy, stop_proxy

    start_proxy().generate_agent_kubeconfig(out)
    sys.stdin.read()
    stop_proxy()
    return 0


def judge(problem: str, diagnosis: str, out: str) -> int:
    oracle = _problem(problem).diagnosis_oracle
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
    sys.exit({"describe": describe, "proxy": proxy, "judge": judge}[sys.argv[1]](*sys.argv[2:]))
