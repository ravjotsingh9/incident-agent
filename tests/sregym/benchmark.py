"""One problem of SREGym Lite: make it, let the agent diagnose it, and let SREGym's judge grade the diagnosis.

    python -m tests.sregym.benchmark start namespace_memory_limit
    GEMINI_API_KEY=your-key python -m tests.sregym.benchmark diagnose namespace_memory_limit
    GEMINI_API_KEY=your-key python -m tests.sregym.benchmark grade namespace_memory_limit
    python -m tests.sregym.cluster delete

Nothing is recorded. The result is one file in `capture/results/`, and `tests.sregym.report` makes the page from them.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from tests.sregym import cluster, sregym_source
from tests.sregym.cluster import ClusterError
from tests.sregym.lite import BY_NAME
from tests.sregym.sregym_source import JUDGE_MODEL, GradeError

# The standard stack of SREGym. It says that only this one can be compared with its leaderboard.
PROFILE = "full"


def results() -> Path:
    return cluster.CAPTURE / "results"


def task(problem: str) -> dict[str, Any]:
    """What the agents of SREGym are told too: the application, its namespaces, and that something is wrong."""
    told = sregym_source.describe(problem)
    prompt = (
        f"Alert: something is wrong with the application {told['app']} in Kubernetes. Find the root cause.\n"
        f"Namespaces: {', '.join(told['namespaces'])}\n\n{told['description']}"
    )
    # The name of the problem would give the fault away.
    identity = f"sregym-lite-{BY_NAME[problem].number:02}"
    return {"id": identity, "prompt": prompt, "service": told["namespace"], "namespaces": told["namespaces"]}


def start(problem: str) -> None:
    sregym_source.prepare()
    cluster.CAPTURE.mkdir(exist_ok=True)
    cluster.make_fault(problem, sregym_source.SOURCE, PROFILE)


def _save(problem: str, result: dict[str, Any]) -> None:
    """Refuses a result that holds something private. The error names the kind, and never the value."""
    from tests.sregym.check_recording import private_problems

    text = json.dumps(result, indent=2, ensure_ascii=False) + "\n"
    found = [
        each
        for path in (cluster.KUBECONFIG, cluster.KUBECONFIG.with_name("agent-kubeconfig"))
        for each in private_problems({f"{problem}.json": text}, path if path.exists() else None)
    ]
    if found or sregym_source.api_key() in text:
        raise GradeError("the result is refused: " + ("; ".join(dict.fromkeys(found)) or "it holds the API key"))
    results().mkdir(parents=True, exist_ok=True)
    (results() / f"{problem}.json").write_text(text, encoding="utf-8")


def diagnose(problem: str) -> dict[str, Any]:
    from incident_agent.shared.config import ROLE_MODELS, role_model
    from tests.sregym.agent import only_these_settings, runtime_for

    sregym_source.api_key()
    asked = task(problem)
    with sregym_source.agent_view(cluster.KUBECONFIG) as kubeconfig:
        os.environ["KUBECONFIG"] = str(kubeconfig)
        with only_these_settings():
            models = sorted({role_model(role) for role in ROLE_MODELS})
            runtime = runtime_for(asked)
            started = time.monotonic()
            answer = runtime.run()
            seconds = time.monotonic() - started
    ended = runtime.store.get_investigation(asked["id"]) or {}
    result = {
        "problem": problem,
        "diagnosis": answer,
        # The agent's own words for how it ended, such as `diagnosed` or `budget_stopped`.
        "status": ended.get("status"),
        "seconds": round(seconds),
        "model_calls": runtime.calls,
        "tokens": runtime.tokens,
        "models": models,
        # Then the model did not answer, which says nothing about the agent. An agent that gives up is graded.
        "provider_failed": runtime.failure is not None,
    }
    _save(problem, result)
    return result


def grade(problem: str) -> dict[str, Any]:
    path = results() / f"{problem}.json"
    result = json.loads(path.read_text(encoding="utf-8"))
    result["grade"] = {"judge_model": JUDGE_MODEL, **sregym_source.judge(problem, result["diagnosis"])}
    _save(problem, result)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Run one problem of SREGym Lite.")
    parser.add_argument("step", choices=("start", "diagnose", "grade"))
    parser.add_argument("problem", choices=BY_NAME)
    arguments = parser.parse_args()
    try:
        if arguments.step == "start":
            start(arguments.problem)
        elif arguments.step == "diagnose":
            found = diagnose(arguments.problem)
            print(f"status: {found['status']}, seconds: {found['seconds']}, model calls: {found['model_calls']}, tokens: {found['tokens']}")
            print(f"\n{found['diagnosis']}")
            return 1 if found["provider_failed"] else 0
        else:
            found = grade(arguments.problem)["grade"]
            print(f"score: {found['score']:.2f}, pass mark: {found['pass_mark']:.2f}, {'passed' if found['passed'] else 'did not pass'}")
    except (GradeError, ClusterError) as error:
        print(f"benchmark: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
