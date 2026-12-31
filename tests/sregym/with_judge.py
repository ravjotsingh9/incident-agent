"""Grade diagnoses with the judge of SREGym, and a local stand-in for its model.

    python -m pytest -q tests/sregym/with_judge.py

pytest does not collect this file by itself. It downloads SREGym and its packages, and needs Git, uv, and no API key.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.sregym import grade
from tests.sregym.cases import CASES
from tests.sregym.stand_in import model_stand_in

# Each names the part that SREGym broke, which is what the stand-in looks for.
NAMED = {
    "sregym-memory-quota": "The quota memory-limit-quota rejects the search pods.",
    "sregym-wrong-pods": "The selector of the frontend service also matches search.",
    "sregym-stuck-jobs": "A sidecar of audit-log-archiver never exits.",
}


@pytest.fixture(scope="module", autouse=True)
def sregym() -> None:
    grade.prepare()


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
    monkeypatch.setattr(grade, "SREGYM_VARIABLES", (*grade.SREGYM_VARIABLES, "LLM_QUERY_MAX_RETRIES"))
    monkeypatch.setenv("LLM_QUERY_MAX_RETRIES", "1")
    with pytest.raises(grade.GradeError, match="gave no grade"):
        grade.grade(recording, tmp_path / "grade.json")
    assert not (tmp_path / "grade.json").exists()
