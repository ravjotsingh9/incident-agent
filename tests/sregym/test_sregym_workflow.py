"""Who can start a live recording, and which steps can read the API key."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.conftest import ROOT
from tests.sregym.cases import CASES

# The jobs that can read the key, and the command that needs it.
WITH_KEY = {"record": "tests.sregym.agent", "grade": 'tests.sregym.grade "$CASE"'}
WORKFLOW = ROOT / ".github" / "workflows" / "record-sregym.yml"


@pytest.fixture
def workflow() -> dict[Any, Any]:
    # BaseLoader keeps the key `on` as text.
    return yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def index(steps: list[dict[str, Any]], text: str) -> int:
    [found] = [number for number, step in enumerate(steps) if text in step.get("run", "")]
    return found


def test_it_starts_only_by_hand_for_a_known_case(workflow: dict[Any, Any]) -> None:
    assert list(workflow["on"]) == ["workflow_dispatch"]
    choice = workflow["on"]["workflow_dispatch"]["inputs"]["case"]
    assert choice["type"] == "choice" and choice["options"] == list(CASES)
    # Text that GitHub puts into a script can run as code.
    assert all(workflow["jobs"][job]["env"] == {"CASE": "${{ inputs.case }}"} for job in WITH_KEY)
    assert not [step["run"] for job in workflow["jobs"].values() for step in job["steps"] if "${{" in step.get("run", "")]


@pytest.mark.parametrize("job", WITH_KEY)
def test_it_runs_only_for_the_owner_on_main(workflow: dict[Any, Any], job: str) -> None:
    assert [part.strip() for part in workflow["jobs"][job]["if"].split("&&")] == [
        "github.actor == github.repository_owner",
        "github.triggering_actor == github.repository_owner",
        "github.ref == 'refs/heads/main'",
    ]
    # Only the owner can approve the use of this environment.
    environments = {name: job.get("environment") for name, job in workflow["jobs"].items()}
    assert environments == {"record": "sregym-recording", "grade": "sregym-recording", "scores": None, "publish": None}


def test_a_recording_is_published_with_or_without_a_grade(workflow: dict[Any, Any]) -> None:
    assert workflow["jobs"]["grade"]["needs"] == "record"
    publish = workflow["jobs"]["publish"]
    assert publish["needs"] == ["record", "grade", "scores"]
    assert publish["if"] == "${{ !cancelled() && needs.record.result == 'success' }}"
    names = [step["name"] for step in publish["steps"]]
    # The old grade belongs to another diagnosis.
    assert names.index("Delete an older grade") < names.index("Get the grade") < names.index("Push the recording to a new branch")
    assert publish["steps"][names.index("Get the grade")]["if"] == "needs.grade.result == 'success'"


def test_the_readme_of_a_new_recording_has_its_score(workflow: dict[Any, Any]) -> None:
    job, publish = workflow["jobs"]["scores"], workflow["jobs"]["publish"]
    assert job["needs"] == ["record", "grade"] and job["if"] == publish["if"] and "permissions" not in job
    assert job["steps"][0]["with"]["persist-credentials"] == "false"
    names = [step["name"] for step in job["steps"]]
    order = ["Get the recording", "Delete an older grade", "Get the grade", "Write the scores into the README", "Pass the README to the next job"]
    assert names[-len(order):] == order
    # The scores have to be those of the files that are published.
    assert all(step in publish["steps"] for step in job["steps"][-5:-2])
    [readme] = [step for step in publish["steps"] if step["name"] == "Get the README with the scores"]
    assert readme["if"] == "needs.scores.result == 'success'" and readme["with"] == {"name": "readme", "path": "."}
    assert "git add --all tests/sregym README.md" in publish["steps"][-1]["run"]


def test_only_one_step_of_a_job_can_read_the_key(workflow: dict[Any, Any]) -> None:
    assert len(re.findall(r"\bsecrets\b", yaml.dump(workflow))) == len(WITH_KEY)
    for job, command in WITH_KEY.items():
        steps = workflow["jobs"][job]["steps"]
        step = steps[index(steps, command)]
        assert step["env"].pop("GEMINI_API_KEY") == "${{ secrets.GEMINI_API_KEY }}"
        assert step["env"] == ({"LLM_REQUESTS_PER_MINUTE": "9"} if job == "record" else {})
        assert step["run"].startswith("bash .github/scripts/with-key.sh ")


def test_the_agent_and_the_judge_never_share_a_minute(workflow: dict[Any, Any]) -> None:
    # The key allows 10 requests in a minute. The agent and its verifier are one process with one limit.
    assert workflow["jobs"]["grade"]["needs"] == "record"
    steps = workflow["jobs"]["grade"]["steps"]
    assert steps[index(steps, WITH_KEY["grade"]) - 1]["run"] == "sleep 60"


def test_a_job_with_the_key_cannot_write_to_the_repository(workflow: dict[Any, Any]) -> None:
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["jobs"]["publish"]["permissions"] == {"contents": "write"}
    for job in WITH_KEY:
        assert "permissions" not in workflow["jobs"][job]
        assert workflow["jobs"][job]["steps"][0]["with"]["persist-credentials"] == "false"


def test_the_recording_is_checked_before_it_leaves_the_job(workflow: dict[Any, Any]) -> None:
    steps = workflow["jobs"]["record"]["steps"]
    [upload] = [number for number, step in enumerate(steps) if "upload-artifact" in step.get("uses", "")]
    commands = ("cluster start", "tests.sregym.agent", "freezereplay freeze", "check_recording", "cluster delete", "freezereplay check")
    order = [*(index(steps, command) for command in commands), upload]
    assert order == sorted(order) and not [step for step in steps if "continue-on-error" in step]


def test_the_jobs_install_no_new_package_versions(workflow: dict[Any, Any]) -> None:
    scripts = [step.get("run", "") for job in WITH_KEY for step in workflow["jobs"][job]["steps"]]
    scripts.append((ROOT / ".github" / "scripts" / "prepare-sregym.sh").read_text(encoding="utf-8"))
    installs = [line for script in scripts for line in script.splitlines() if "pip install" in line]
    assert len(installs) == 3 and all("--uploaded-prior-to 20" in line for line in installs)


@pytest.mark.parametrize(
    ("key", "body", "code", "shown"),
    [
        ("", "echo answer", 1, False),
        ("a-key\n", 'echo answer; test "$GEMINI_API_KEY" = a-key', 0, True),
        ("a-key", "echo answer; exit 3", 3, True),
        ("a-key", 'echo "answer $GEMINI_API_KEY"', 1, False),
        ("a-key", 'echo answer; echo "$GEMINI_API_KEY" > out/leak.json', 1, False),
    ],
    ids=["no-key", "good", "failed-run", "key-in-output", "key-in-file"],
)
def test_a_command_with_the_key_hides_it(tmp_path: Path, key: str, body: str, code: int, shown: bool) -> None:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "other.json").write_text("{}", encoding="utf-8")
    env = {"PATH": os.environ["PATH"], "RUNNER_TEMP": str(tmp_path), "GEMINI_API_KEY": key}
    command = ["bash", str(ROOT / ".github" / "scripts" / "with-key.sh"), "out", "bash", "-c", body]
    done = subprocess.run(command, env=env, cwd=tmp_path, capture_output=True, text=True, check=False)
    assert done.returncode == code, done.stderr
    assert ("answer" in done.stdout) is shown and "a-key" not in done.stdout + done.stderr
    assert [path.name for path in (tmp_path / "out").iterdir()] == ["other.json"]
    assert shown or not (tmp_path / "output.txt").exists()
