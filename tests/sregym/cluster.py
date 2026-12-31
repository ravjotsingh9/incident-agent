"""A temporary Kubernetes cluster with one incident that SREGym makes.

    python -m tests.sregym.cluster start sregym-memory-quota
    python -m tests.sregym.cluster delete

`start` returns when the fault can be seen. It needs Docker, kind, kubectl, Git, uv, and Helm 4.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from tests.sregym.cases import CASES, SREGYM_COMMIT, Case

# Git ignores this folder, and nothing in it is published.
CAPTURE = Path(__file__).resolve().parent / "capture"
# Its own file, so that neither this script nor the agent can use another cluster of yours.
KUBECONFIG = CAPTURE / "kubeconfig"
CLUSTER = "incident-agent-sregym"
SREGYM = "https://github.com/SREGym/SREGym"
# What SREGym can see of the environment. It runs the code of many packages, so no API key.
SREGYM_VARIABLES = ("PATH", "HOME", "TMPDIR", "LANG", "DOCKER_HOST", "SSL_CERT_FILE")


class ClusterError(Exception):
    """The incident could not be made."""


def _run(*command: str | Path, show: bool = False, **options: Any) -> str:
    """Run a command, and return what it prints, or show it. Its errors go to the terminal."""
    output = None if show else subprocess.PIPE
    try:
        return subprocess.run([str(part) for part in command], check=True, stdout=output, text=True, **options).stdout
    except FileNotFoundError:
        raise ClusterError(f"{command[0]} is not installed") from None
    except subprocess.CalledProcessError as error:
        raise ClusterError(f"`{' '.join(error.cmd)}` failed with exit code {error.returncode}") from None


def _kubectl(*arguments: str) -> str:
    return _run("kubectl", "--kubeconfig", KUBECONFIG, *arguments)


def download(source: Path) -> None:
    """Get SREGym. The commit also pins its submodule and, in uv.lock, its packages."""
    source.mkdir(parents=True)
    _run("git", "init", "--quiet", cwd=source)
    _run("git", "fetch", "--quiet", "--depth", "1", SREGYM, SREGYM_COMMIT, cwd=source)
    _run("git", "checkout", "--quiet", "FETCH_HEAD", cwd=source)
    _run("git", "submodule", "update", "--quiet", "--init", "--depth", "1", cwd=source)
    # The charts of the online shop, which are a submodule of that submodule. The others are large and not used here.
    _run("git", "-C", "SREGym-applications", "submodule", "update", "--quiet", "--init", "--depth", "1", "astronomy-shop", cwd=source)


def start(case: Case, timeout: float = 180) -> None:
    """Make the incident of a case, and wait until its fault can be seen."""
    CAPTURE.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / "sregym"
        download(source)
        make_fault(case.problem, source, case.profile)
    if case.symptom:
        _wait_until_visible(case, timeout)
    # Holds a server for the agents that SREGym runs, and its name would tell the agent that this is a test.
    _kubectl("delete", "namespace", "sregym", "--ignore-not-found")


def make_fault(problem: str, source: Path, profile: str) -> None:
    """Create SREGym's own cluster, and let it deploy an application and break it."""
    with tempfile.TemporaryDirectory() as folder:
        env = {name: os.environ[name] for name in SREGYM_VARIABLES if name in os.environ}
        env |= {"KUBECONFIG": str(KUBECONFIG), "KIND_CLUSTER_NAME": CLUSTER, "SREGYM_CACHE_DIR": f"{folder}/cache"}
        # Its messages then stay on one line.
        env |= {"API_BIND_HOST": "127.0.0.1", "COLUMNS": "400"}
        # Leaves the Helm settings of the user alone.
        env |= {f"HELM_{kind}_HOME": f"{folder}/helm/{kind.lower()}" for kind in ("CACHE", "CONFIG", "DATA")}
        _run("bash", "kind/setup_kind_cluster.sh", cwd=source, env=env, show=True)
        command = ("main.py", "--use-external-harness", "--profile", profile, "--problem", problem)
        printed = _run_and_stop_the_rest("uv", "run", "--frozen", "--no-dev", *command, cwd=source, env=env)
    # It also ends without an error when it could not deploy the application.
    if f"Fault injected for problem '{problem}'" not in printed:
        raise ClusterError(f"SREGym did not make the fault of {problem}")


def _run_and_stop_the_rest(*command: str, cwd: Path, env: dict[str, str]) -> str:
    """Run a command, stop the processes that it leaves, and return what it printed. It is shown too.

    SREGym leaves a `kubectl port-forward`, which also keeps the output open. So a thread reads it.
    """
    try:
        process = subprocess.Popen(command, cwd=cwd, env=env, start_new_session=True, stdout=subprocess.PIPE, text=True, errors="replace")
    except FileNotFoundError:
        raise ClusterError(f"{command[0]} is not installed") from None
    printed: list[str] = []

    def show() -> None:
        assert process.stdout
        for line in process.stdout:
            printed.append(line)
            print(line, end="", flush=True)

    reader = threading.Thread(target=show, daemon=True)
    reader.start()
    try:
        code = process.wait()
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGTERM)
    reader.join(timeout=10)
    if code:
        raise ClusterError(f"`{' '.join(command)}` failed with exit code {code}")
    return "".join(printed)


def _wait_until_visible(case: Case, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while not re.search(case.symptom_pattern, shown := _kubectl(*case.symptom)):
        if time.monotonic() >= deadline:
            raise ClusterError(
                f"the fault of {case.task_id} could not be seen within {timeout:g} seconds. "
                f"`kubectl {' '.join(case.symptom)}` prints: {shown or 'nothing'}"
            )
        time.sleep(1)


def delete() -> None:
    _run("kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", KUBECONFIG)
    KUBECONFIG.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Make an incident of SREGym in a temporary cluster.")
    commands = parser.add_subparsers(dest="command", required=True)
    starter = commands.add_parser("start", help="create the cluster and the incident")
    starter.add_argument("case", choices=CASES)
    starter.add_argument("--timeout", type=float, default=180, help="seconds to wait until the fault can be seen")
    commands.add_parser("delete", help="delete the cluster")
    arguments = parser.parse_args()
    try:
        if arguments.command == "start":
            start(CASES[arguments.case], arguments.timeout)
            print(f"The fault of {arguments.case} can be seen. The cluster is ready.")
        else:
            delete()
    except ClusterError as error:
        print(f"cluster: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
