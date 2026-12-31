"""Who can start a live recording, and which step can read the API key."""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.conftest import ROOT
from tests.sregym.cases import CASES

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
    assert workflow["jobs"]["record"]["env"] == {"CASE": "${{ inputs.case }}"}
    assert not [step["run"] for job in workflow["jobs"].values() for step in job["steps"] if "${{" in step.get("run", "")]


def test_it_runs_only_for_the_owner_on_main(workflow: dict[Any, Any]) -> None:
    assert [part.strip() for part in workflow["jobs"]["record"]["if"].split("&&")] == [
        "github.actor == github.repository_owner",
        "github.triggering_actor == github.repository_owner",
        "github.ref == 'refs/heads/main'",
    ]
    assert workflow["jobs"]["publish"]["needs"] == "record" and "if" not in workflow["jobs"]["publish"]
    assert {name: job.get("environment") for name, job in workflow["jobs"].items()} == {"record": "sregym-recording", "publish": None}


def test_only_one_step_can_read_the_key(workflow: dict[Any, Any]) -> None:
    assert len(re.findall(r"\bsecrets\b", yaml.dump(workflow))) == 1
    steps = workflow["jobs"]["record"]["steps"]
    assert steps[index(steps, "tests.sregym.agent")]["env"] == {"GEMINI_API_KEY": "${{ secrets.GEMINI_API_KEY }}"}


def test_the_job_with_the_key_cannot_write_to_the_repository(workflow: dict[Any, Any]) -> None:
    assert workflow["permissions"] == {"contents": "read"} and "permissions" not in workflow["jobs"]["record"]
    assert workflow["jobs"]["publish"]["permissions"] == {"contents": "write"}
    assert workflow["jobs"]["record"]["steps"][0]["with"]["persist-credentials"] == "false"


def test_the_recording_is_checked_before_it_leaves_the_job(workflow: dict[Any, Any]) -> None:
    steps = workflow["jobs"]["record"]["steps"]
    [upload] = [number for number, step in enumerate(steps) if "upload-artifact" in step.get("uses", "")]
    commands = ("cluster start", "tests.sregym.agent", "freezereplay freeze", "check_recording", "cluster delete", "freezereplay check")
    order = [*(index(steps, command) for command in commands), upload]
    assert order == sorted(order) and not [step for step in steps if "continue-on-error" in step]


def test_the_job_installs_no_new_package_versions(workflow: dict[Any, Any]) -> None:
    scripts = [step.get("run", "") for step in workflow["jobs"]["record"]["steps"]]
    scripts.append((ROOT / ".github" / "scripts" / "prepare-sregym.sh").read_text(encoding="utf-8"))
    installs = [line for script in scripts for line in script.splitlines() if "pip install" in line]
    assert len(installs) == 2 and all("--uploaded-prior-to 20" in line for line in installs)


@pytest.mark.parametrize(
    ("key", "body", "code", "shown"),
    [
        ("", "echo answer", 1, False),
        ("a-key\n", "echo answer", 0, True),
        ("a-key", "echo answer; exit 3", 3, True),
        ("a-key", 'echo "answer $GEMINI_API_KEY"', 1, False),
        ("a-key", 'echo answer; echo "$GEMINI_API_KEY" > tests/sregym/capture/a-case-live.json', 1, False),
    ],
    ids=["no-key", "good", "failed-run", "key-in-output", "key-in-recording"],
)
def test_the_step_with_the_key_hides_it(workflow: dict[Any, Any], tmp_path: Path, key: str, body: str, code: int, shown: bool) -> None:
    steps = workflow["jobs"]["record"]["steps"]
    capture = tmp_path / "tests" / "sregym" / "capture"
    capture.mkdir(parents=True)
    python = tmp_path / "bin" / "python"
    python.parent.mkdir()
    python.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    python.chmod(python.stat().st_mode | stat.S_IXUSR)
    env = {"PATH": f"{python.parent}{os.pathsep}{os.environ['PATH']}", "RUNNER_TEMP": str(tmp_path), "GEMINI_API_KEY": key, "CASE": "a-case"}
    script = steps[index(steps, "tests.sregym.agent")]["run"]
    done = subprocess.run(["bash", "-e", "-c", script], env=env, cwd=tmp_path, capture_output=True, text=True, check=False)
    assert done.returncode == code, done.stderr
    assert ("answer" in done.stdout) is shown and "a-key" not in done.stdout + done.stderr
    assert not (capture / "a-case-live.json").exists()
