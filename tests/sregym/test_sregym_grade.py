"""The grade of a recording, with a stand-in for the judge. `with_judge.py` uses the real one."""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.sregym import grade, sregym_source
from tests.sregym.cases import CASES

FOLDER = Path(grade.__file__).resolve().parent
DIAGNOSIS = "The quota rejects the search pods."
JUDGED = {
    "passed": False,
    "score": 0.66,
    "pass_mark": 0.7,
    "checklist_version": "3.0",
    "parts": [{"name": "Scope", "score": 0.66, "questions": [{"question": "Is it all?", "answer": "no", "evidence": "a | b"}]}],
}


@pytest.fixture
def recording(tmp_path: Path) -> Path:
    path = tmp_path / "recording.json"
    path.write_text(json.dumps({"task_id": "sregym-memory-quota", "final_answer": DIAGNOSIS}), encoding="utf-8")
    return path


@pytest.fixture
def judge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Puts a script in place of the Python of SREGym. Returns the file with what the script was given."""
    monkeypatch.setattr(sregym_source, "SOURCE", tmp_path / "sregym")
    monkeypatch.setenv("GEMINI_API_KEY", " a-key\n")
    monkeypatch.setenv("OPENAI_API_KEY", "another-key")
    monkeypatch.setenv("KUBECONFIG", "/my/cluster")
    python = tmp_path / "sregym" / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)

    def replace(judged: Any, code: int = 0) -> Path:
        given = tmp_path / "given.json"
        python.write_text(
            f"#!{sys.executable}\nimport json, os, sys\n"
            f"step, problem, diagnosis, out = sys.argv[3:]\n"
            f"given = [step, problem, open(diagnosis).read(), dict(os.environ)]\n"
            f"open({str(given)!r}, 'w').write(json.dumps(given))\n"
            f"judged = {judged!r}\n"
            f"if judged: open(out, 'w').write(json.dumps(judged))\n"
            f"sys.exit({code})\n",
            encoding="utf-8",
        )
        python.chmod(python.stat().st_mode | stat.S_IXUSR)
        return given

    return replace


def test_a_grade_is_saved_with_the_text_that_it_belongs_to(judge: Any, recording: Path, tmp_path: Path) -> None:
    given = judge(JUDGED)
    found = grade.grade(recording, tmp_path / "grades" / "a.json")
    assert json.loads((tmp_path / "grades" / "a.json").read_text(encoding="utf-8")) == found
    assert found["diagnosis_sha256"] == grade.fingerprint(DIAGNOSIS) and found["score"] == 0.66
    step, problem, diagnosis, environment = json.loads(given.read_text(encoding="utf-8"))
    assert (step, problem, diagnosis) == ("judge", "namespace_memory_limit", DIAGNOSIS)
    assert environment["JUDGE_API_KEY"] == "a-key" and environment["JUDGE_API_BASE"] == sregym_source.GEMINI
    assert environment["KUBECONFIG"] != "/my/cluster"
    assert "GEMINI_API_KEY" not in environment and "OPENAI_API_KEY" not in environment


@pytest.mark.parametrize(("judged", "code"), [(None, 1), (None, 0), (JUDGED, 1)], ids=["error", "no-file", "error-with-file"])
def test_a_judge_that_fails_gives_no_grade(judge: Any, recording: Path, tmp_path: Path, judged: Any, code: int) -> None:
    judge(judged, code)
    with pytest.raises(grade.GradeError, match="gave no grade"):
        grade.grade(recording, tmp_path / "grade.json")
    assert not (tmp_path / "grade.json").exists()


def test_a_grade_that_holds_something_private_is_not_saved(judge: Any, recording: Path, tmp_path: Path) -> None:
    judge({**JUDGED, "checklist_version": "a-key"})
    with pytest.raises(grade.GradeError, match="API key"):
        grade.grade(recording, tmp_path / "grade.json")
    assert not (tmp_path / "grade.json").exists()


def test_there_is_no_grade_without_a_key(recording: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "\n")
    with pytest.raises(grade.GradeError, match="GEMINI_API_KEY is not set"):
        grade.grade(recording, tmp_path / "grade.json")


def test_the_download_gets_no_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "a-key")
    monkeypatch.setattr(sregym_source, "SOURCE", tmp_path)
    (tmp_path / ".git").mkdir()
    calls: list[Any] = []
    monkeypatch.setattr(sregym_source, "_run", lambda *command, **options: calls.append((command, options["env"])))
    grade.prepare()
    [(command, environment)] = calls
    assert command[:2] == ("uv", "sync") and "--frozen" in command and "GEMINI_API_KEY" not in environment


def test_the_summary_shows_the_scores_and_no_text_of_a_model() -> None:
    text = grade.summary({"judge_model": "m", "task_id": "t", **JUDGED})
    assert "0.66 of 1" in text and "did not pass" in text and "| Scope | 0.66 | Is it all? |" in text
    assert "a | b" not in text


@pytest.mark.parametrize("saved", sorted((FOLDER / "grades").glob("*.json")), ids=lambda path: path.stem)
def test_a_saved_grade_belongs_to_its_recording(saved: Path) -> None:
    found = json.loads(saved.read_text(encoding="utf-8"))
    recorded = json.loads((FOLDER / "frozen" / saved.name).read_text(encoding="utf-8"))
    assert saved.stem in CASES and found["task_id"] == saved.stem
    assert found["diagnosis_sha256"] == grade.fingerprint(recorded["final_answer"]), "grade the new recording, or delete its old grade"
