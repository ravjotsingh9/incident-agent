"""Grade the diagnosis of a recording with the judge of SREGym.

    GEMINI_API_KEY=your-key python -m tests.sregym.grade sregym-memory-quota

A second model compares the diagnosis with the cause that SREGym knows, and answers a checklist. The grade is saved in
`grades/`. It needs Git and uv, but no cluster and none of the packages of this repo.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from tests.publishing import problems as private_problems
from tests.sregym.cases import CASES, SREGYM_COMMIT
from tests.sregym.cluster import CAPTURE, SREGYM_VARIABLES, ClusterError, _run, download

FOLDER = Path(__file__).resolve().parent
# The model that the agent uses too, see `tests/sregym/agent.py`.
JUDGE_MODEL = "gemini-3.5-flash-lite"
GEMINI = "https://generativelanguage.googleapis.com/v1beta/openai/"
# SREGym and its packages, at the commit that also made the incident.
SOURCE = CAPTURE / "sregym"
# SREGym looks for the namespace of a problem when it only describes it, and creates a missing one. With this kubeconfig
# it reaches no cluster, and not the one that you use.
NOWHERE = {
    "apiVersion": "v1",
    "kind": "Config",
    "clusters": [{"name": "none", "cluster": {"server": "http://127.0.0.1:1"}}],
    "users": [{"name": "none", "user": {}}],
    "contexts": [{"name": "none", "context": {"cluster": "none", "user": "none"}}],
    "current-context": "none",
}


class GradeError(Exception):
    """There is no grade. This says nothing about the diagnosis."""


def fingerprint(diagnosis: str) -> str:
    """Ties a grade to the text that was graded."""
    return hashlib.sha256(diagnosis.encode()).hexdigest()


def _environment() -> dict[str, str]:
    return {name: os.environ[name] for name in SREGYM_VARIABLES if name in os.environ}


def nowhere(folder: Path) -> Path:
    """Write the kubeconfig that reaches no cluster."""
    path = folder / "kubeconfig"
    path.write_text(json.dumps(NOWHERE), encoding="utf-8")
    return path


def prepare() -> None:
    """Download SREGym and the packages that its lock file names. This gets no key."""
    if not (SOURCE / ".git").exists():
        download(SOURCE)
    _run("uv", "sync", "--quiet", "--frozen", "--no-dev", cwd=SOURCE, env=_environment())


def grade(recording: Path, out: Path) -> dict[str, Any]:
    recorded = json.loads(recording.read_text(encoding="utf-8"))
    case, diagnosis = CASES[recorded["task_id"]], recorded["final_answer"]
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise GradeError("GEMINI_API_KEY is not set")
    env = _environment() | {
        # The address that the agent uses too, which takes requests in the form of OpenAI.
        "JUDGE_MODEL_ID": f"openai/{JUDGE_MODEL}",
        "JUDGE_API_BASE": os.environ.get("GEMINI_BASE_URL") or GEMINI,
        "JUDGE_API_KEY": key,
        # LiteLLM otherwise downloads a list of prices when it starts.
        "LITELLM_LOCAL_MODEL_COST_MAP": "True",
    }
    with tempfile.TemporaryDirectory() as folder:
        text, result = Path(folder) / "diagnosis.txt", Path(folder) / "grade.json"
        text.write_text(diagnosis, encoding="utf-8")
        env["KUBECONFIG"] = str(nowhere(Path(folder)))
        # From standard input, because Python would look for modules next to the script first, and ours have common names.
        command = [str(SOURCE / ".venv" / "bin" / "python"), "-", case.problem, str(text), str(result)]
        script = (FOLDER / "judge.py").read_text(encoding="utf-8")
        try:
            code = subprocess.run(command, input=script, text=True, cwd=SOURCE, env=env, check=False).returncode
        except FileNotFoundError:
            raise GradeError("SREGym is not prepared") from None
        if code or not result.exists():
            raise GradeError("the judge gave no grade. The output above says why")
        judged = json.loads(result.read_text(encoding="utf-8"))
    found = {
        "task_id": case.task_id,
        "diagnosis_sha256": fingerprint(diagnosis),
        "judge_model": JUDGE_MODEL,
        "sregym_commit": SREGYM_COMMIT,
        **judged,
    }
    saved = json.dumps(found, indent=2, ensure_ascii=False) + "\n"
    # The test of the whole folder would refuse these after the grade is committed.
    private = list(private_problems([(out.name, saved)]))
    if key in saved or private:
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
