"""SREGym on this computer: its download, its packages, and the scripts that run inside it."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

from tests.sregym import cluster
from tests.sregym.cluster import SREGYM_VARIABLES, ClusterError, _run, download

SCRIPT = Path(__file__).resolve().parent / "in_sregym.py"
# SREGym and its packages, at the commit that also makes the incidents.
SOURCE = cluster.CAPTURE / "sregym"
# A stronger model than the one that writes the diagnosis, which is `gemini-3.5-flash-lite`.
JUDGE_MODEL = "gemini-3.8-flash"
GEMINI = "https://generativelanguage.googleapis.com/v1beta/openai/"
# SREGym looks for the namespace of a problem when it only describes it, and creates a missing one. With this kubeconfig
# it reaches no cluster, and not the one that you use.
NOWHERE = {
    "apiVersion": "v1",
    "kind": "Config",
    "clusters": [{"name": "none", "cluster": {"server": "http://127.0.0.1:1"}}],
    "users": [{"name": "none", "user": {}}],
    "contexts": [{"name": "none", "context": {"cluster": "none", "user": "none"}}],
    "current-context": "none",
}


class GradeError(Exception):
    """There is no grade. This says nothing about the diagnosis."""


def _environment() -> dict[str, str]:
    return {name: os.environ[name] for name in SREGYM_VARIABLES if name in os.environ}


def prepare() -> None:
    """Download SREGym and the packages that its lock file names. This gets no key."""
    if not (SOURCE / ".git").exists():
        download(SOURCE)
    _run("uv", "sync", "--quiet", "--frozen", "--no-dev", cwd=SOURCE, env=_environment())


def _command(*arguments: str | Path) -> list[str]:
    # As text, because Python would look for modules next to a script first, and ours have common names.
    script = SCRIPT.read_text(encoding="utf-8")
    return [str(SOURCE / ".venv" / "bin" / "python"), "-c", script, *map(str, arguments)]


def _read(*arguments: str | Path, env: dict[str, str]) -> Optional[dict[str, Any]]:
    """Run a script that needs no cluster and writes one JSON file, and return what is in it. None after a failure."""
    with tempfile.TemporaryDirectory() as folder:
        out, kubeconfig = Path(folder) / "out.json", Path(folder) / "kubeconfig"
        kubeconfig.write_text(json.dumps(NOWHERE), encoding="utf-8")
        env = env | {"KUBECONFIG": str(kubeconfig)}
        try:
            code = subprocess.run(_command(*arguments, out), cwd=SOURCE, env=env, stdin=subprocess.DEVNULL, check=False).returncode
        except FileNotFoundError:
            raise ClusterError("SREGym is not prepared") from None
        return None if code or not out.exists() else json.loads(out.read_text(encoding="utf-8"))


def describe(problem: str) -> dict[str, Any]:
    found = _read("describe", problem, env=_environment())
    if found is None:
        raise ClusterError(f"SREGym could not describe {problem}")
    return found


def api_key() -> str:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise GradeError("GEMINI_API_KEY is not set")
    return key


def judge(problem: str, diagnosis: str) -> dict[str, Any]:
    """The grade that SREGym's judge gives to a diagnosis of one of its problems."""
    env = _environment() | {
        # The address that the agent uses too, which takes requests in the form of OpenAI.
        "JUDGE_MODEL_ID": f"openai/{JUDGE_MODEL}",
        "JUDGE_API_BASE": os.environ.get("GEMINI_BASE_URL") or GEMINI,
        "JUDGE_API_KEY": api_key(),
        # LiteLLM otherwise downloads a list of prices when it starts.
        "LITELLM_LOCAL_MODEL_COST_MAP": "True",
    }
    with tempfile.TemporaryDirectory() as folder:
        text = Path(folder) / "diagnosis.txt"
        text.write_text(diagnosis, encoding="utf-8")
        found = _read("judge", problem, text, env=env)
    if found is None:
        raise GradeError("the judge gave no grade. The output above says why")
    return found


@contextmanager
def agent_view(kubeconfig: Path, timeout: float = 60) -> Iterator[Path]:
    """The cluster as the agents of SREGym see it, without the parts that would tell them that this is a test."""
    path = kubeconfig.with_name("agent-kubeconfig")
    path.unlink(missing_ok=True)
    env = _environment() | {"KUBECONFIG": str(kubeconfig)}
    process = subprocess.Popen(_command("proxy", path), cwd=SOURCE, env=env, stdin=subprocess.PIPE)
    try:
        deadline = time.monotonic() + timeout
        while not (path.exists() and path.read_text(encoding="utf-8").rstrip()):
            if process.poll() is not None or time.monotonic() >= deadline:
                raise ClusterError("the proxy of SREGym did not start")
            time.sleep(0.1)
        yield path
    finally:
        assert process.stdin
        process.stdin.close()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
