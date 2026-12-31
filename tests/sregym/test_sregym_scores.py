"""The scores in the README are those of the saved recordings."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.sregym import scores
from tests.sregym.cases import CASES
from tests.sregym.grade import fingerprint


def save(folder: Path, name: str, score: float | None, graded: str = "The cause.") -> None:
    for kind in ("frozen", "grades"):
        (folder / kind).mkdir(exist_ok=True)
    (folder / "frozen" / f"{name}.json").write_text(json.dumps({"final_answer": "The cause."}), encoding="utf-8")
    if score is not None:
        grade = {"diagnosis_sha256": fingerprint(graded), "score": score, "passed": score >= 0.7}
        (folder / "grades" / f"{name}.json").write_text(json.dumps(grade), encoding="utf-8")


def test_the_readme_shows_the_saved_scores() -> None:
    readme = scores.README.read_text(encoding="utf-8")
    assert readme == scores.updated(readme, scores.table()), "run python -m tests.sregym.scores"
    assert readme.index("## Benchmark scores") < readme.index(scores.START) < readme.index("## Quickstart")


def test_every_application_has_a_name() -> None:
    assert {case.namespace for case in CASES.values()} == set(scores.APPLICATIONS)


def test_a_new_recording_adds_a_row(tmp_path: Path) -> None:
    assert scores.table(tmp_path) == "No problem is recorded yet."
    save(tmp_path, "sregym-memory-quota", 1.0)
    assert "**1 of 1 graded diagnoses passed.** 1 of 17" in scores.table(tmp_path)
    save(tmp_path, "sregym-shared-disk", 0.444)
    text = scores.table(tmp_path)
    assert "**1 of 2 graded diagnoses passed.** 2 of 17" in text
    assert "| Social network | [0.44](tests/sregym/grades/sregym-shared-disk.json) | Did not pass |" in text


@pytest.mark.parametrize(("score", "graded"), [(None, ""), (1.0, "An older diagnosis.")], ids=["no-grade", "old-grade"])
def test_a_recording_without_its_own_grade_has_no_score(tmp_path: Path, score: float | None, graded: str) -> None:
    save(tmp_path, "sregym-memory-quota", score, graded)
    text = scores.table(tmp_path)
    assert "**0 of 0 graded" in text and text.endswith("| Not graded | Not graded |")


def test_only_the_text_between_the_markers_changes() -> None:
    readme = f"before\n{scores.START}\n\nold\n\n{scores.END}\nafter\n"
    assert scores.updated(readme, "new") == readme.replace("old", "new")
    with pytest.raises(ValueError, match="has to contain"):
        scores.updated("no markers", "new")
