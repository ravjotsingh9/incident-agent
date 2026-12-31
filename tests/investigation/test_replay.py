"""One recorded investigation of the library replays in the current code, without a model and without a key."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from incident_agent.investigation.investigation import InvestigationRuntime
from incident_agent.shared.system import Playbook, playbook_for
from incident_agent.storage.store import MemoryStore
from tests.conftest import ROOT
from tests.helpers import freezereplay_or_skip
from tests.replay.agent import FOLDER, TASK, record
from tests.sample_app import scripted_models
from tests.sample_system import LIBRARY_APP

freezereplay_or_skip()

from freezereplay.freeze import load_recording  # noqa: E402
from freezereplay.replay import FrozenRunMiss, ReplaySession, use_session  # noqa: E402

FROZEN = FOLDER / f"{TASK['id']}.json"


def load(path: Path = FROZEN) -> dict[str, Any]:
    """With full calls, also from a file that stores each message once."""
    return load_recording(path)


def replay(frozen: dict[str, Any], llm: Any = None) -> dict[str, Any]:
    store, session = MemoryStore(system=LIBRARY_APP), ReplaySession(frozen)
    with use_session(session):
        InvestigationRuntime(frozen["task"], llm=llm, store=store, investigation_id="inv-1", system=LIBRARY_APP).run()
    session.assert_consumed()
    return store.get_investigation("inv-1")


def test_freezereplay_replays_the_recording_without_a_key(tmp_path: Path) -> None:
    environment = {name: value for name, value in os.environ.items() if "KEY" not in name and "TOKEN" not in name}
    done = subprocess.run(
        [
            *(sys.executable, "-m", "freezereplay", "check", "--task", TASK["id"], "--frozen", str(FROZEN)),
            *("--out", str(tmp_path / "out.json"), "--policy", str(FOLDER / "freezereplay.yaml"), "--agent-config", str(FOLDER / "agent.yaml")),
        ],
        cwd=ROOT, env={**environment, "PYTHONPATH": str(ROOT)}, capture_output=True, text=True, check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_the_recorded_diagnosis_and_its_repair_are_kept() -> None:
    row = replay(load())
    assert (row["status"], row["verdict"], row["diagnosis_detail"]["cause_category"]) == ("diagnosed", "supported", "stale_index")
    assert playbook_for(LIBRARY_APP, row) == Playbook("restore_version", "catalog")


def test_a_changed_tool_result_fails_the_replay() -> None:
    changed = deepcopy(load())
    lookups = [call for call in changed["tool_calls"] if call["name"] != "get_evidence"]
    lookups[0]["result"], lookups[-1]["result"] = lookups[-1]["result"], lookups[0]["result"]
    with pytest.raises(FrozenRunMiss):
        replay(changed)


def test_a_changed_model_fails_the_replay() -> None:
    models = scripted_models(TASK)
    models.for_role("lead").model_name = "another-model"
    with pytest.raises(FrozenRunMiss):
        replay(load(), models)


def test_a_recorded_call_without_a_reply_fails_the_replay() -> None:
    changed = deepcopy(load())
    changed["llm_calls"][0]["output_messages"] = []
    with pytest.raises(FrozenRunMiss, match="no output"):
        replay(changed)


def test_a_call_that_the_code_refuses_is_stepped_past_in_the_recording() -> None:
    call = {"name": "restart_service", "arguments": {"service": "catalog"}}
    node = {"name": "execute_tool restart_service", "attributes": {}, "children": [], "call": {"kind": "tool", "index": 0}}
    session = ReplaySession({"llm_calls": [], "tool_calls": [{**call, "result": {}}], "trace": {"roots": [node]}})
    with use_session(session):
        runtime = InvestigationRuntime(TASK, store=MemoryStore(system=LIBRARY_APP), system=LIBRARY_APP)
    assert runtime._call_tool(call["name"], call, None)["refused"] is True
    session.assert_consumed()


def test_a_new_recording_holds_the_same_calls(tmp_path: Path) -> None:
    again, stored = load(record(tmp_path)), load()
    for calls in ("llm_calls", "tool_calls"):
        assert again[calls] == stored[calls]
    assert again["final_answer"] == stored["final_answer"]


def test_the_recording_holds_the_survey_evidence_in_one_message() -> None:
    """Issue #13: a message that every first request shares is stored once by FreezeReplay."""
    non_verifier = [
        call for call in load()["llm_calls"]
        if not str(call["input_messages"][0].get("content") or "").startswith("You are the verifier.")
    ]
    holding = {
        json.dumps(message, sort_keys=True)
        for call in non_verifier
        for message in call["input_messages"]
        if message.get("role") == "user" and '"handle": "ev-1"' in str(message.get("content"))
    }
    assert len(holding) == 1, f"{len(holding)} different messages hold the survey evidence"
    assert json.loads(holding.pop())["content"].startswith("Evidence:\n")
    raw = json.loads(FROZEN.read_text(encoding="utf-8"))
    stored = [
        message
        for message in (raw.get("messages") or {}).values()
        if '"handle": "ev-1"' in str(message.get("content")) and str(message.get("content")).startswith("Evidence:\n")
    ]
    assert raw.get("schema_version") == "freezereplay.frozen.v2" and len(stored) == 1
