"""Every step on your own computer: make the incident, investigate it, freeze the run, and save it in `frozen/`.

    GEMINI_API_KEY=your-key python -m tests.sregym.record sregym-memory-quota

The cluster is deleted at the end, also after a failure. The recording is saved only when it replays without it.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

from incident_agent.api.investigation import missing_credentials
from tests.conftest import ROOT
from tests.sregym import cluster
from tests.sregym.agent import SETTINGS
from tests.sregym.cases import CASES
from tests.sregym.check_recording import check

FOLDER = Path(__file__).resolve().parent


def _python(*arguments: str | Path, key: bool = False) -> None:
    """Run a module of this repo. Only the agent gets the API key."""
    env = {name: value for name, value in os.environ.items() if key or not name.endswith("_API_KEY")}
    subprocess.run([sys.executable, "-m", *map(str, arguments)], cwd=ROOT, env=env, check=True)


def replay(frozen: Path) -> None:
    """Fail unless the current code repeats the recording, without a model and without a cluster."""
    _python("freezereplay", "check", "--agent-config", FOLDER / "agents" / f"{frozen.stem}.yaml", "--frozen", frozen)


def record(task_id: str, out: Path = FOLDER / "frozen") -> Path:
    live = cluster.CAPTURE / f"{task_id}-live.json"
    frozen = cluster.CAPTURE / "frozen" / f"{task_id}.json"
    try:
        cluster.start(CASES[task_id])
        _python("tests.sregym.agent", task_id, key=True)
        _python("freezereplay", "freeze", "--run", live, "--out", frozen, "--policy", ROOT / "tests" / "replay" / "freezereplay.yaml")
        found = check(live, [frozen], cluster.KUBECONFIG)
        if found:
            raise cluster.ClusterError("the recording is refused: " + "; ".join(found))
    finally:
        cluster.delete()
    replay(frozen)
    out.mkdir(parents=True, exist_ok=True)
    return frozen.replace(out / frozen.name)


def main() -> int:
    parser = argparse.ArgumentParser(description="Record the agent on an incident of SREGym, with a live model.")
    parser.add_argument("case", choices=CASES)
    task_id = parser.parse_args().case
    reason = missing_credentials(SETTINGS["LLM_PROVIDER"])
    if reason:
        print(f"record: {reason}", file=sys.stderr)
        return 1
    try:
        print(f"wrote: {record(task_id)}. Read it before you commit it.")
    except (cluster.ClusterError, subprocess.CalledProcessError) as error:
        print(f"record: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
