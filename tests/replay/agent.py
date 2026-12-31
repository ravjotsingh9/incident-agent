"""The agent that FreezeReplay replays on the library. No model and no key is needed.

    python -m tests.replay.agent

This command records the frozen run again, with the scripted model. Do that only when a change of the
investigation is wanted, and read the difference.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

from incident_agent.investigation.investigation import SERVICE_NAME, InvestigationRuntime, local_task
from tests.sample_app import inject_fault
from tests.sample_system import LIBRARY_APP

FOLDER = Path(__file__).resolve().parent
TASK = local_task("sample-stale-index-after-release", LIBRARY_APP)


def investigate(task: dict[str, Any]) -> str:
    return InvestigationRuntime(task, system=LIBRARY_APP).run()


def record(folder: Path = FOLDER) -> Path:
    from freezereplay.freeze import write_frozen_run
    from freezereplay.record import setup_tracing, write_run
    from freezereplay.redact import load_rules

    inject_fault("stale-index-after-release")
    with tempfile.TemporaryDirectory() as temporary:
        capture = Path(temporary) / "capture.json"
        provider, exporter = setup_tracing(SERVICE_NAME)
        try:
            answer = investigate(TASK)
            provider.force_flush()
            write_run(exporter.spans, TASK, answer, capture)
        finally:
            provider.shutdown()
        return write_frozen_run(capture, folder, load_rules(FOLDER / "freezereplay.yaml"))


if __name__ == "__main__":
    os.environ.pop("INCIDENT_SYSTEM", None)
    print(f"wrote: {record()}")
