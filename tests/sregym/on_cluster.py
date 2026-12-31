"""Record and replay the agent on a real cluster of SREGym, with a local stand-in for the model.

    python -m pytest -q tests/sregym/on_cluster.py

pytest does not collect this file by itself. It needs what `tests.sregym.cluster` needs, and no API key.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.sregym import cluster
from tests.sregym.record import record
from tests.sregym.stand_in import model_stand_in


def test_the_agent_investigates_an_incident_of_sregym(monkeypatch: pytest.MonkeyPatch) -> None:
    with model_stand_in() as settings:
        for name, value in settings.items():
            monkeypatch.setenv(name, value)
        # CI keeps this file, to look at. It is no recording of a model.
        frozen = record("sregym-memory-quota", Path(cluster.CAPTURE) / "stand-in")
    recorded = json.loads(frozen.read_text(encoding="utf-8"))
    results = json.dumps([call["result"] for call in recorded["tool_calls"]])
    assert "failed quota" in results and "deployment.apps/search" in results
    assert "must specify memory" in recorded["final_answer"]
    assert not cluster.KUBECONFIG.exists()
