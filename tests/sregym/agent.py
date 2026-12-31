"""The incident agent on an incident of SREGym: a live run that is recorded, and the entry point of its replay.

    GEMINI_API_KEY=your-key python -m tests.sregym.agent sregym-memory-quota

The live run reads the cluster that `tests.sregym.cluster` made, and writes `capture/<case>-live.json`.
"""

from __future__ import annotations

import argparse
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from incident_agent.api.investigation import KUBERNETES, InvestigationRuntime, live_capture_path, live_models, run_with_capture
from incident_agent.api.storage import MemoryStore
from incident_agent.api.system import System
from tests.sregym.cases import CASES
from tests.sregym.cluster import CAPTURE, KUBECONFIG

# The redaction rules of `freezereplay freeze`.
POLICY = Path(__file__).resolve().parents[1] / "replay" / "freezereplay.yaml"
SYSTEM = System(name="sregym", environment=KUBERNETES)
# The same for a recording and its replay, because the limits and the names of the models decide what the agent does.
SETTINGS = {
    "LLM_PROVIDER": "gemini",
    # The default verifier, `gemini-3.8-flash`, thinks for longer and costs more. With this one, every role has one model.
    "LLM_VERIFIER_MODEL": "gemini-3.5-flash-lite",
    # The survey of a cluster needs more than the defaults.
    "INVESTIGATION_TOKEN_CAP": "600000",
    "INVESTIGATION_ASSESS_SECONDS": "120",
    "INVESTIGATION_DIAGNOSIS_SECONDS": "1200",
}
# Changes only how long a live run takes.
KEPT = {"LLM_REQUESTS_PER_MINUTE"}


@contextmanager
def only_these_settings() -> Iterator[None]:
    before = dict(os.environ)
    for name in before:
        if name.startswith(("LLM_", "INVESTIGATION_")) and name not in KEPT:
            del os.environ[name]
    os.environ.update(SETTINGS)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(before)


def runtime_for(task: dict[str, Any]) -> InvestigationRuntime:
    return InvestigationRuntime(task, llm=live_models(KUBERNETES), store=MemoryStore(system=SYSTEM), investigation_id=task["id"], system=SYSTEM)


def investigate(task: dict[str, Any]) -> str:
    """What `freezereplay check` runs. The recording answers every model and tool call."""
    with only_these_settings():
        # The task comes from the case and not from the recording, so that a replay notices a changed alert.
        return runtime_for(CASES[task["id"]].task).run()


def record(task_id: str) -> int:
    """One live investigation of the temporary cluster, recorded in the same way as by the worker."""
    try:
        from freezereplay.redact import Redactor, load_rules
    except ImportError:
        print("FreezeReplay is not installed. Install requirements-recording.txt.", file=sys.stderr)
        return 1
    if not KUBECONFIG.exists():
        print(f"There is no temporary cluster. Run `python -m tests.sregym.cluster start {task_id}` first.", file=sys.stderr)
        return 1
    # `kubectl` can then reach no other cluster.
    os.environ.update(KUBECONFIG=str(KUBECONFIG), CAPTURE_DIR=str(CAPTURE))
    path = live_capture_path(task_id)
    # A capture that is there already would get this run added.
    path.unlink(missing_ok=True)
    with only_these_settings():
        runtime = runtime_for(CASES[task_id].task)
        # The recording holds redacted results. The agent has to read the same ones now, because it tells the model how
        # long a result is and cuts it into pages. A replay would otherwise send other lengths.
        redactor = Redactor(load_rules(POLICY))
        runtime.tool_runner = lambda call: redactor.value(runtime.tools.run(call))
        answer = run_with_capture(runtime.run, runtime.task, task_id)
    found = runtime.store.get_investigation(task_id) or {}
    print(f"status: {found.get('status')}, verdict: {found.get('verdict')}, model calls: {runtime.calls}, tokens: {runtime.tokens}")
    print(f"\n{answer}")
    if runtime.failure or found.get("status") == "budget_stopped":
        return 1
    if not path.exists():
        print("The run was not recorded. The output above says why.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Investigate the incident in the temporary cluster, and record the run.")
    parser.add_argument("case", choices=CASES)
    sys.exit(record(parser.parse_args().case))
