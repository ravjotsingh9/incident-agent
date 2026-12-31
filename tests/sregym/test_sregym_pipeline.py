"""The pipeline that records the agent on SREGym, with stand-ins for the model and for every command that it runs."""

from __future__ import annotations

import base64
import json
import os
import stat
import subprocess
import sys
import time
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable

import pytest

from tests.conftest import ROOT
from tests.helpers import freezereplay_or_skip
from tests.sregym import cluster
from tests.sregym.cases import CASES, SREGYM_COMMIT
from tests.sregym.check_recording import check, last_replies

FOLDER = Path(cluster.__file__).resolve().parent
QUOTA_ERROR = 'pods "search-1-a" is forbidden: failed quota: memory-limit-quota: must specify memory'
# What kubectl prints when the fault of a case can be seen, and when it cannot.
VISIBLE = {
    "sregym-memory-quota": QUOTA_ERROR,
    "sregym-wrong-pods": "frontend-1-a search-1-a",
    "sregym-stuck-jobs": "audit-log-archiver-1=1 audit-log-archiver-2=1 audit-log-archiver-3=1 wrk2-job=1 ",
}
NOT_VISIBLE = {
    "sregym-memory-quota": "",
    "sregym-wrong-pods": "frontend-1-a",
    # The other job makes the load, and the first archive job is complete.
    "sregym-stuck-jobs": "audit-log-archiver-1= audit-log-archiver-2=1 audit-log-archiver-3=1 wrk2-job=1 ",
}
RIGHT = {
    "sregym-memory-quota": "The ResourceQuota memory-limit-quota rejects the search pods because they do not declare memory limits.",
    "sregym-wrong-pods": "The selector of the service frontend also matches the pods of search.",
    "sregym-stuck-jobs": "The fluent-bit sidecar never exits, so the jobs do not complete.",
}
SECRET = base64.b64encode(b"-----BEGIN KEY-----\nthe-secret-line-of-the-key\n-----END KEY-----\n").decode()
KUBECONFIG = f"users: [{{name: admin, user: {{client-key-data: {SECRET}}}}}]"

# FreezeReplay redacts the setting, as in a start line of MongoDB. The log is longer than one page of evidence.
SETTING = '{"security":{"authorization":"enabled"}}'
LOG = "\n".join([f"2026-12-31T02:00:00Z {SETTING}", *(f"2026-12-31T02:00:00Z step {a}{b} {'x' * 60}" for a in "abcdefgh" for b in "abcdefgh")])

Command = Callable[[str, str], Path]


@pytest.fixture
def capture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "cluster"
    monkeypatch.setattr(cluster, "CAPTURE", folder)
    monkeypatch.setattr(cluster, "KUBECONFIG", folder / "kubeconfig")
    return folder


@pytest.fixture
def commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Command:
    """Puts a script in place of a command. Returns the file that lists its calls, one per line."""
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")

    def replace(name: str, body: str) -> Path:
        calls = tmp_path / f"{name}.calls"
        calls.touch()
        script = folder / name
        script.write_text(f'#!/bin/bash\necho "$*" >> "{calls}"\n{body}\n', encoding="utf-8")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return calls

    return replace


# The last argument is the name of the problem.
MADE = """echo "Fault injected for problem '${@: -1}'. Exiting." """


def stand_ins(commands: Command, printed: str, uv: str = f'env > "$0.env"\n{MADE}') -> dict[str, Path]:
    kubectl = f"case \"$*\" in *' get '*) echo '{printed}';; esac"
    bodies = {"git": "", "bash": "", "kind": "", "uv": uv, "kubectl": kubectl}
    return {name: commands(name, body) for name, body in bodies.items()}


# The cluster ---------------------------------------------------------------------------------


@pytest.mark.parametrize("name", CASES)
def test_sregym_makes_the_incident(commands: Command, capture: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "a-key")
    # Only a case with an alert of its own says how its fault can be seen.
    calls = stand_ins(commands, VISIBLE.get(name, ""))
    cluster.start(CASES[name], timeout=5)
    assert SREGYM_COMMIT in calls["git"].read_text() and "submodule update" in calls["git"].read_text()
    assert "kind/setup_kind_cluster.sh" in calls["bash"].read_text()
    started = calls["uv"].read_text()
    assert "--frozen" in started and "--use-external-harness" in started
    assert started.rstrip().endswith(f"--profile {CASES[name].profile} --problem {CASES[name].problem}")
    # Its own namespace would tell the agent that this is a test.
    assert "delete namespace sregym" in calls["kubectl"].read_text()
    environment = (tmp_path / "bin" / "uv.env").read_text()
    assert f"KUBECONFIG={capture / 'kubeconfig'}\n" in environment and "a-key" not in environment


@pytest.mark.parametrize("name", NOT_VISIBLE)
def test_a_fault_that_cannot_be_seen_is_an_error(commands: Command, capture: Path, name: str) -> None:
    stand_ins(commands, NOT_VISIBLE[name])
    with pytest.raises(cluster.ClusterError, match=f"the fault of {name} could not be seen within 0 seconds"):
        cluster.start(CASES[name], timeout=0)


def test_a_fault_that_sregym_did_not_make_is_an_error(commands: Command, capture: Path) -> None:
    stand_ins(commands, QUOTA_ERROR, uv="echo skipping this attempt")
    with pytest.raises(cluster.ClusterError, match="did not make the fault of namespace_memory_limit"):
        cluster.start(CASES["sregym-memory-quota"], timeout=5)


def test_a_failure_of_sregym_is_an_error(commands: Command, capture: Path) -> None:
    calls = stand_ins(commands, "", uv="exit 2")
    with pytest.raises(cluster.ClusterError, match="failed with exit code 2"):
        cluster.start(CASES["sregym-memory-quota"], timeout=0)
    assert calls["kubectl"].read_text() == ""


def test_a_process_that_sregym_leaves_is_stopped(commands: Command, capture: Path, tmp_path: Path) -> None:
    left = tmp_path / "left"
    stand_ins(commands, QUOTA_ERROR, uv=f'sleep 60 & echo $! > "{left}"\n{MADE}')
    cluster.start(CASES["sregym-memory-quota"], timeout=5)
    deadline = time.monotonic() + 5
    while state := subprocess.run(["ps", "-o", "stat=", "-p", left.read_text().strip()], capture_output=True, text=True).stdout:
        if state.startswith("Z"):
            break
        assert time.monotonic() < deadline, "the process still runs"
        time.sleep(0.1)


# The cases -----------------------------------------------------------------------------------


@pytest.mark.parametrize("name", RIGHT)
def test_a_case_accepts_only_its_own_cause(name: str) -> None:
    assert [task_id for task_id, text in RIGHT.items() if CASES[name].accepts(text)] == [name]


@pytest.mark.parametrize("name", [name for name in CASES if name not in RIGHT])
def test_a_case_without_an_alert_of_its_own_gives_nothing_away(name: str) -> None:
    case = CASES[name]
    # The grade says whether the diagnosis is right, so a wrong one is saved too.
    assert case.accepts("The network is slow.") and not case.symptom and case.profile == "full"
    told = {other.alert for other in CASES.values() if other.namespace == case.namespace and other.task_id not in RIGHT}
    assert told == {case.alert}, "the alert has to be the same for every problem of an application"
    assert case.problem not in json.dumps(case.task)


@pytest.mark.parametrize("name", CASES)
def test_a_case_has_a_replay_config(name: str) -> None:
    text = (FOLDER / "agents" / f"{name}.yaml").read_text(encoding="utf-8")
    assert f"task_id: {name}\n" in text and f"frozen: ../frozen/{name}.json\n" in text


# Record, freeze, replay ------------------------------------------------------------------------


@pytest.fixture
def pipeline(commands: Command, capture: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Runs `record` with a cluster that shows only the quota, and the model stand-in."""
    freezereplay_or_skip()
    from tests.sregym import record
    from tests.sregym.stand_in import model_stand_in

    # The agent runs in another process, so it is told about the folder there.
    agent = capture.parent / "agent.py"
    agent.write_text(
        "import sys\nfrom pathlib import Path\nfrom tests.sregym import agent\n"
        f"agent.CAPTURE = Path({str(capture)!r})\nagent.KUBECONFIG = agent.CAPTURE / 'kubeconfig'\n"
        "sys.exit(agent.record(sys.argv[1]))\n",
        encoding="utf-8",
    )
    run = record._python

    def python(module: Any, *arguments: Any, key: bool = False) -> None:
        if module != "tests.sregym.agent":
            return run(module, *arguments, key=key)
        assert key
        subprocess.run([sys.executable, str(agent), *arguments], env={**os.environ, "PYTHONPATH": str(ROOT)}, check=True)

    monkeypatch.setattr(record, "_python", python)
    lines = {
        "'get events'*": f"LAST SEEN  TYPE  REASON  OBJECT  MESSAGE\n1m  Warning  FailedCreate  replicaset/search-1  Error creating: {QUOTA_ERROR}",
        "*jsonpath*": QUOTA_ERROR,
        "*json*": '{"items": []}',
        "'logs '*": LOG,
        "'get pods '*": "NAME  READY  STATUS  RESTARTS\nmongodb-1-a  0/1  Running  0",
        "*deployments*": "NAME  READY\ndeployment.apps/search  0/1",
        "*": "",
    }
    body = "\n".join(f"  {pattern}) echo '{text}';;" for pattern, text in lines.items())
    # `$@` starts with --kubeconfig when the script calls it, and with the verb when the agent does.
    calls = {
        "kubectl": commands("kubectl", f'case "$*" in\n{body}\nesac'),
        "kind": commands("kind", ""),
        "git": commands("git", ""),
        "bash": commands("bash", f"echo '{KUBECONFIG}' > \"$KUBECONFIG\""),
        "uv": commands("uv", MADE),
    }
    with model_stand_in() as settings:
        for name, value in settings.items():
            monkeypatch.setenv(name, value)
        yield record, calls


def test_a_run_is_recorded_frozen_and_saved(pipeline: Any, capture: Path, tmp_path: Path) -> None:
    record, calls = pipeline
    frozen = record.record("sregym-memory-quota", tmp_path / "frozen")
    assert frozen == tmp_path / "frozen" / "sregym-memory-quota.json"
    recorded = json.loads(frozen.read_text(encoding="utf-8"))
    assert recorded["task_id"] == "sregym-memory-quota" and "must specify memory" in recorded["final_answer"]
    assert {call["model"] for call in recorded["llm_calls"]} == {"gemini-3.5-flash-lite"}
    # The cluster is gone, and `record` already replayed the run without it.
    assert "delete cluster" in calls["kind"].read_text() and not (capture / "kubeconfig").exists()
    assert "key-for-the-stand-in" not in frozen.read_text(encoding="utf-8")
    [log] = [call["result"]["text"] for call in recorded["tool_calls"] if call["name"] == "get_pod_logs"]
    assert '"authorization":"<redacted:' in log and len(log) > 4000


def test_a_replay_fails_after_a_change_of_the_agent(pipeline: Any, tmp_path: Path) -> None:
    record, _ = pipeline
    frozen = record.record("sregym-memory-quota", tmp_path / "frozen")
    changed = json.loads(frozen.read_text(encoding="utf-8"))
    system = next(message for message in changed["messages"].values() if message["role"] == "system")
    system["content"] += " An older rule."
    frozen.write_text(json.dumps(changed), encoding="utf-8")
    with pytest.raises(subprocess.CalledProcessError):
        record.replay(frozen)


def test_a_refused_recording_is_not_saved_and_the_cluster_is_deleted(pipeline: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record, calls = pipeline
    monkeypatch.setattr(record, "check", lambda *_: ["it is wrong"])
    with pytest.raises(cluster.ClusterError, match="refused: it is wrong"):
        record.record("sregym-memory-quota", tmp_path / "frozen")
    assert not (tmp_path / "frozen").exists() and "delete cluster" in calls["kind"].read_text()


# The check of a new recording ------------------------------------------------------------------


def _span(operation: str, result: Any = None, status: str = "OK") -> dict[str, Any]:
    attributes = {"gen_ai.operation.name": operation, "gen_ai.tool.call.result": json.dumps(result)}
    return {"attributes": attributes, "status": status, "children": []}


GOOD = {
    "task": {"id": "sregym-memory-quota"},
    "final_answer": RIGHT["sregym-memory-quota"],
    "trace": {"roots": [{"children": [_span("execute_tool", {"source": "kubernetes", "text": "NAME"}), _span("chat")]}]},
}


def _changed(**changes: Any) -> dict[str, Any]:
    return {**deepcopy(GOOD), **changes}


def _trace(*spans: dict[str, Any]) -> dict[str, Any]:
    return {"roots": [{"children": list(spans)}]}


@pytest.mark.parametrize(
    ("run", "problem"),
    [
        (GOOD, None),
        (_changed(trace=_trace(_span("chat"))), "no tool call that read the cluster"),
        (_changed(trace=_trace(_span("execute_tool", {"source": "kubernetes", "degraded": True, "error": "x"}), _span("chat"))), "no tool call"),
        (_changed(trace=_trace(GOOD["trace"]["roots"][0]["children"][0], _span("chat", status="ERROR"))), "last model call failed"),
        (_changed(final_answer="provider_failed: HTTP 429"), "does not name the quota"),
        (_changed(task={"id": "sregym-blocked-network"}, final_answer="The network is slow."), None),
        (_changed(task={"id": "sregym-blocked-network"}, final_answer=" "), "it has no diagnosis"),
        (_changed(task={"id": "other"}), "no known case"),
        (_changed(extra=SECRET), "client-key-data"),
        (_changed(extra="the-secret-line-of-the-key"), "client-key-data"),
        (_changed(extra="-----BEGIN RSA " + "PRIVATE KEY-----"), "private key"),
        ({"task": 1}, "expected form"),
    ],
)
def test_a_recording_is_checked(tmp_path: Path, run: dict[str, Any], problem: Any) -> None:
    (tmp_path / "kubeconfig").write_text(KUBECONFIG, encoding="utf-8")
    path = tmp_path / "live.json"
    path.write_text(json.dumps(run), encoding="utf-8")
    found = check(path, [], tmp_path / "kubeconfig")
    assert (found == []) if problem is None else any(problem in each for each in found), found
    assert not any("the-secret-line" in each or SECRET in each for each in found)


def test_a_refused_recording_shows_why_it_has_no_diagnosis(tmp_path: Path) -> None:
    (tmp_path / "kubeconfig").write_text(KUBECONFIG, encoding="utf-8")
    replies = [{"content": "early"}, {"content": '{"service": "a\n::error::b', "incomplete": "length"}, {"content": None, "tool_calls": [{"name": "get_events"}]}]
    calls = [_span("chat") for _ in replies]
    for call, reply in zip(calls, replies, strict=True):
        call["attributes"]["gen_ai.output.messages"] = json.dumps([reply])
    path = tmp_path / "live.json"
    path.write_text(json.dumps(_changed(trace=_trace(*calls))), encoding="utf-8")
    shown = list(last_replies(path, tmp_path / "kubeconfig"))
    assert [json.loads(each) for each in shown] == [
        {"content": '{"service": "a\n::error::b', "tools": [], "incomplete": "length"},
        {"content": None, "tools": ["get_events"]},
    ]
    # GitHub reads a line that starts with `::` as a command.
    assert not any("\n" in each for each in shown)
    # The log is public.
    assert not list(last_replies(path, None))
    path.write_text(json.dumps(_changed(trace=_trace(*calls), extra="the-secret-line-of-the-key")), encoding="utf-8")
    assert not list(last_replies(path, tmp_path / "kubeconfig"))


# The recordings ----------------------------------------------------------------------------------


@pytest.mark.parametrize("frozen", sorted((FOLDER / "frozen").glob("*.json")), ids=lambda path: path.stem)
def test_a_recording_of_a_live_model_replays(frozen: Path) -> None:
    freezereplay_or_skip()
    from tests.sregym.record import replay

    recorded = json.loads(frozen.read_text(encoding="utf-8"))
    assert CASES[frozen.stem].accepts(recorded["final_answer"])
    assert frozen.stem not in json.dumps(recorded["messages"]), "the name of the case tells the model something"
    from freezereplay.freeze import load_recording

    first_messages = load_recording(frozen)["llm_calls"][0]["input_messages"]
    if (
        len(first_messages) == 2
        and "Evidence:\n" in str(first_messages[1].get("content") or "")
        and not str(first_messages[1].get("content") or "").startswith("Evidence:\n")
    ):
        with pytest.raises(subprocess.CalledProcessError):
            replay(frozen)
        pytest.xfail(f"{frozen.stem} was recorded before #13 (inline evidence); re-record via record-sregym.yml on main")
    replay(frozen)
