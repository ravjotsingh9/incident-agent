"""Grade diagnoses with the judge of SREGym, and a local stand-in for its model.

    python -m pytest -q tests/sregym/with_judge.py

pytest does not collect this file by itself. It downloads SREGym and its packages, and needs Git, uv, and no API key.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tests.sregym import benchmark, grade, sregym_source
from tests.sregym.cases import CASES
from tests.sregym.lite import PROBLEMS, Problem
from tests.sregym.stand_in import model_stand_in

# Each names the part that SREGym broke, which is what the stand-in looks for.
NAMED = {
    "sregym-memory-quota": "The quota memory-limit-quota rejects the search pods.",
    "sregym-wrong-pods": "The selector of the frontend service also matches search.",
    "sregym-stuck-jobs": "A sidecar of audit-log-archiver never exits.",
}


@pytest.fixture(scope="module", autouse=True)
def sregym() -> None:
    sregym_source.prepare()


@pytest.mark.parametrize("name", CASES)
def test_sregym_grades_a_diagnosis(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str) -> None:
    recording = tmp_path / "recording.json"
    with model_stand_in() as settings:
        for setting, value in settings.items():
            monkeypatch.setenv(setting, value)
        for diagnosis, passed in ((NAMED[name], True), ("The network is slow.", False)):
            recording.write_text(json.dumps({"task_id": name, "final_answer": diagnosis}), encoding="utf-8")
            found = grade.grade(recording, tmp_path / "grade.json")
            assert (found["passed"], found["score"]) == (passed, float(passed)) and found["pass_mark"] == 0.7
            assert [len(part["questions"]) for part in found["parts"]] == [3, 3, 3]
            assert json.loads((tmp_path / "grade.json").read_text(encoding="utf-8")) == found


def test_a_judge_that_does_not_answer_gives_no_grade(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    recording = tmp_path / "recording.json"
    recording.write_text(json.dumps({"task_id": "sregym-memory-quota", "final_answer": "A quota."}), encoding="utf-8")
    monkeypatch.setenv("GEMINI_API_KEY", "a-key")
    # Nothing listens there.
    monkeypatch.setenv("GEMINI_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(sregym_source, "SREGYM_VARIABLES", (*sregym_source.SREGYM_VARIABLES, "LLM_QUERY_MAX_RETRIES"))
    monkeypatch.setenv("LLM_QUERY_MAX_RETRIES", "1")
    with pytest.raises(grade.GradeError, match="gave no grade"):
        grade.grade(recording, tmp_path / "grade.json")
    assert not (tmp_path / "grade.json").exists()


def test_the_benchmark_has_exactly_the_problems_of_sregym_lite() -> None:
    code = "import json; from sregym.conductor.problem_sets import SREGYM_LITE_PROBLEMS as names; print(json.dumps(names))"
    python = sregym_source.SOURCE / ".venv" / "bin" / "python"
    printed = subprocess.run([python, "-c", code], cwd=sregym_source.SOURCE, capture_output=True, text=True, check=True).stdout
    assert json.loads(printed.splitlines()[-1]) == [problem.name for problem in PROBLEMS]


@pytest.mark.parametrize("problem", PROBLEMS, ids=lambda problem: problem.name)
def test_every_problem_can_be_told_and_graded(monkeypatch: pytest.MonkeyPatch, problem: Problem) -> None:
    task = benchmark.task(problem.name)
    assert task["namespaces"] and task["service"] in task["prompt"]
    assert problem.name not in json.dumps(task), "the name gives the fault away"
    with model_stand_in() as settings:
        for setting, value in settings.items():
            monkeypatch.setenv(setting, value)
        assert sregym_source.judge(problem.name, "The network is slow.")["score"] == 0
