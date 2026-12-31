"""The page that shows where the agent stands."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ElementTree
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from tests.sregym import report
from tests.sregym.lite import PROBLEMS

RUN = "https://github.com/ravjotsingh9/incident-agent/actions/runs/42"
NAMES = [problem.name for problem in PROBLEMS]


def result(name: str, passed: bool = True, **changes: Any) -> dict[str, Any]:
    questions = [{"question": "Is the part named?", "answer": "yes" if passed else "no", "evidence": ""}]
    grade = {
        "judge_model": "a-judge", "passed": passed, "score": 1.0 if passed else 0.2, "pass_mark": 0.7,
        "parts": [{"name": part, "score": 1.0 if passed else 0.0, "questions": questions} for part in report.PARTS],
    }
    base = {"problem": name, "diagnosis": f"Cause of {name}", "status": "diagnosed", "seconds": 90, "model_calls": 9, "tokens": 9, "models": ["a-model"], "provider_failed": False}
    return {**base, "grade": grade, **changes}


def save(tmp_path: Path, results: list[dict[str, Any]], day: int = 1, run: str = RUN) -> dict[str, Any]:
    raw = tmp_path / f"raw-{day}"
    raw.mkdir()
    for each in results:
        (raw / f"{each['problem']}.json").write_text(json.dumps(each), encoding="utf-8")
    return report.add(raw, "c" * 40, run, tmp_path / "page", datetime(2027, 1, day, tzinfo=timezone.utc))


def test_the_page_in_the_repository_matches_the_saved_runs() -> None:
    made = report.files(report.PAGE)
    assert {name: (report.PAGE / name).read_text(encoding="utf-8") for name in made} == made, "run `python -m tests.sregym.report`"
    assert {path.name for path in report.PAGE.iterdir()} - {"results"} == set(made)


def test_a_full_run_is_compared_with_every_entry(tmp_path: Path) -> None:
    run = save(tmp_path, [result(name, passed=number >= 5) for number, name in enumerate(NAMES)])
    assert "**12 of 17** problems (71%)" in report.headline(run)
    scores = [row["diagnosis"] for row in report.LEADERBOARD["rows"]]
    assert len(scores) == 33
    assert f"higher than {sum(score < 100 * 12 / 17 for score in scores)} of the 33 entries" in report.comparison(run)
    page = report.files(tmp_path / "page")["README.md"]
    assert all(problem.fault in page for problem in PROBLEMS) and all(row["agent"] in page for row in report.LEADERBOARD["rows"])
    assert page.count("| ❌ Missed |") == 5 and page.count("| ✅ Found |") == 12


def test_a_problem_without_a_result_is_shown_and_not_counted(tmp_path: Path) -> None:
    ungraded = result(NAMES[1])
    del ungraded["grade"]
    # The first problem has no file at all.
    run = save(tmp_path, [ungraded, result(NAMES[2], provider_failed=True), *(result(name) for name in NAMES[3:])])
    assert report.headline(run) == "The agent found the root cause of **14 of 14** problems (100%). 3 of the 17 problems gave no result, and are not counted."
    # A share of fewer problems says nothing next to a share of all of them.
    assert "not compared" in report.comparison(run)
    made = report.files(tmp_path / "page")
    assert made["README.md"].count("| ➖ No result |") == 3 and "**This agent**" not in made["README.md"]
    assert "leaderboard" not in made["result-light.svg"]


def test_a_run_without_any_grade_is_not_saved(tmp_path: Path) -> None:
    failed = result(NAMES[0], provider_failed=True)
    del failed["grade"]
    with pytest.raises(ValueError, match="no diagnosis was graded"):
        save(tmp_path, [failed])
    assert not (tmp_path / "page").exists()


def test_the_newest_run_is_first_and_older_ones_stay(tmp_path: Path) -> None:
    save(tmp_path, [result(name) for name in NAMES], day=2, run=RUN + "2")
    save(tmp_path, [result(name, passed=False) for name in NAMES], day=1)
    page = report.files(tmp_path / "page")["README.md"]
    assert "**17 of 17**" in page.split("## Every problem")[0]
    history = page.split("## Every run")[1]
    assert history.index("17 of 17") < history.index("0 of 17")


def test_the_text_of_a_model_stays_text(tmp_path: Path) -> None:
    hostile = "</details><script>x</script> ![a](https://evil.example/a.png) [b](javascript:x) @someone www.evil.example `c` | d\n\n# Heading"
    save(tmp_path, [result(name, diagnosis=hostile) for name in NAMES])
    [line, *_] = [line for line in report.files(tmp_path / "page")["README.md"].splitlines() if line.startswith("> ")]
    assert not set("<>[]()@`|!") & set(line[2:]) and "https:" not in line and "www." not in line
    assert line.endswith("Heading"), "it stays one line, so it cannot start a heading"


@pytest.mark.parametrize("theme", report.THEMES)
def test_the_pictures_are_valid(tmp_path: Path, theme: str) -> None:
    save(tmp_path, [result(name) for name in NAMES])
    root = ElementTree.fromstring(report.files(tmp_path / "page")[f"result-{theme}.svg"])
    tags = [each.tag.rsplit("}", 1)[-1] for each in root.iter()]
    # One dot for each entry, one for the agent, and one in the legend.
    assert tags.count("circle") == 33 + 2 and "script" not in tags
    assert root.attrib["aria-label"].startswith("The agent found the root cause of 17 of 17")
