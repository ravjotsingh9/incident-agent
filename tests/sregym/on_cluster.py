"""Record and replay the agent on a real cluster of SREGym, with a local stand-in for the model.

    python -m pytest -q tests/sregym/on_cluster.py -k recorded
    BENCHMARK_PROBLEM=network_policy_block python -m pytest -q tests/sregym/on_cluster.py -k benchmark

pytest does not collect this file by itself. It needs what `tests.sregym.cluster` needs, and no API key.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.sregym import benchmark, cluster
from tests.sregym.record import record
from tests.sregym.stand_in import model_stand_in


def test_an_incident_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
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


def test_the_benchmark_runs_a_problem(monkeypatch: pytest.MonkeyPatch) -> None:
    # An application that needs much memory, so a runner that is too small shows here.
    problem = os.environ.get("BENCHMARK_PROBLEM", "valkey_auth_disruption")
    try:
        benchmark.start(problem)
        with model_stand_in() as settings:
            for name, value in settings.items():
                monkeypatch.setenv(name, value)
            monkeypatch.setenv("KUBECONFIG", "")
            found = benchmark.diagnose(problem)
            # The stand-in knows one fault, so the agent can rightly end with `unresolved`.
            assert not found["provider_failed"] and "Stand-in answer" in found["diagnosis"], found
            found = benchmark.grade(problem)
    finally:
        cluster.delete()
    assert 0 <= found["grade"]["score"] <= 1
