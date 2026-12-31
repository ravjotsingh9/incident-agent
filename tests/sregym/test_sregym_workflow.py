"""Who can start a live run, and which steps can read the API key."""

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
from tests.sregym.lite import BY_NAME

# The jobs that can read the key, and the command that needs it.
WITH_KEY = {"record": "tests.sregym.agent", "grade": 'tests.sregym.grade "$CASE"'}
WORKFLOW = ROOT / ".github" / "workflows" / "record-sregym.yml"
BENCHMARK = WORKFLOW.with_name("benchmark-sregym.yml")
PROBLEM = ROOT / ".github" / "actions" / "sregym-problem" / "action.yml"


def load(path: Path) -> dict[Any, Any]:
    # BaseLoader keeps the key `on` as text.
    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


@pytest.fixture
def workflow() -> dict[Any, Any]:
    return load(WORKFLOW)


@pytest.fixture
def benchmark() -> dict[Any, Any]:
    return load(BENCHMARK)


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
    assert environments == {"record": "sregym-recording", "grade": "sregym-recording", "publish": None}


def test_a_recording_is_published_with_or_without_a_grade(workflow: dict[Any, Any]) -> None:
    assert workflow["jobs"]["grade"]["needs"] == "record"
    publish = workflow["jobs"]["publish"]
    assert publish["needs"] == ["record", "grade"]
    assert publish["if"] == "${{ !cancelled() && needs.record.result == 'success' }}"
    names = [step["name"] for step in publish["steps"]]
    # The old grade belongs to another diagnosis.
    assert names.index("Delete an older grade") < names.index("Get the grade") < names.index("Open a pull request")
    assert publish["steps"][names.index("Get the grade")]["if"] == "needs.grade.result == 'success'"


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
    assert workflow["jobs"]["publish"]["permissions"] == {"contents": "write", "pull-requests": "write"}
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


def test_the_benchmark_has_the_protection_of_a_recording(workflow: dict[Any, Any], benchmark: dict[Any, Any]) -> None:
    assert benchmark["on"] == {"workflow_dispatch": ""}, "it starts only by hand"
    run, publish = benchmark["jobs"]["benchmark"], benchmark["jobs"]["publish"]
    assert run["if"] == workflow["jobs"]["record"]["if"] and run["environment"] == "sregym-recording"
    assert benchmark["permissions"] == {"contents": "read"} and "permissions" not in run
    assert run["steps"][0]["with"]["persist-credentials"] == "false"
    # The key goes only into the action, and there only into the two steps that call a model.
    assert len(re.findall(r"\bsecrets\b", yaml.dump(benchmark))) == len(BY_NAME)
    steps = load(PROBLEM)["runs"]["steps"]
    with_key = [step for step in steps if "inputs.key" in yaml.dump(step)]
    assert [step["run"].split("benchmark ")[-1] for step in with_key] == ['diagnose "$PROBLEM"', 'grade "$PROBLEM"']
    assert all(step["env"]["GEMINI_API_KEY"] == "${{ inputs.key }}" for step in with_key)
    assert all(step["run"].startswith("bash .github/scripts/with-key.sh tests/sregym/capture/results ") for step in with_key)
    # Only this job can write, and it has no key and no package.
    assert publish["permissions"] == {"contents": "write", "pull-requests": "write"} and "environment" not in publish
    assert not [step for step in publish["steps"] if "pip install" in step.get("run", "")]
    scripts = [step.get("run", "") for each in (run["steps"], publish["steps"], steps) for step in each]
    assert not [text for text in scripts if "${{" in text]
    assert all("--uploaded-prior-to 20" in text for text in scripts if "pip install" in text)


def test_the_benchmark_runs_every_problem_after_one_approval(benchmark: dict[Any, Any]) -> None:
    run = benchmark["jobs"]["benchmark"]
    # One job, so one approval, and one problem at a time.
    assert "strategy" not in run
    problems = [step for step in run["steps"] if step.get("uses") == "./.github/actions/sregym-problem"]
    assert [step["with"] for step in problems] == [{"problem": name, "key": "${{ secrets.GEMINI_API_KEY }}"} for name in BY_NAME]
    # A problem that fails does not stop the next one, and leaves no cluster behind.
    assert all(step["continue-on-error"] == "true" for step in problems)
    [delete] = [step for step in load(PROBLEM)["runs"]["steps"] if "cluster delete" in step["run"]]
    assert delete["if"] == "always()"
    assert benchmark["jobs"]["publish"]["if"] == "needs.benchmark.result == 'success'"


def test_the_benchmark_keeps_the_limit_of_the_key(workflow: dict[Any, Any], benchmark: dict[Any, Any]) -> None:
    steps = load(PROBLEM)["runs"]["steps"]
    assert steps[index(steps, "benchmark diagnose")]["env"]["LLM_REQUESTS_PER_MINUTE"] == "9"
    assert steps[index(steps, "benchmark grade") - 1]["run"] == "sleep 60"
    # A recording and a benchmark at the same time would send twice as many requests.
    assert workflow["concurrency"] == benchmark["concurrency"]


def test_the_two_flows_are_separate(workflow: dict[Any, Any], benchmark: dict[Any, Any]) -> None:
    recording, measuring = yaml.dump(workflow), yaml.dump(benchmark) + PROBLEM.read_text(encoding="utf-8")
    assert "tests.sregym.benchmark" not in recording and "tests.sregym.report" not in recording
    assert "freezereplay" not in measuring and "tests.sregym.agent" not in measuring and "frozen" not in measuring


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
