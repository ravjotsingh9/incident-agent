"""Shared fixtures. Every test runs on temporary state, captures, and free ports."""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any, Iterator

import opentelemetry.trace as trace_api
import pytest
from opentelemetry.util._once import Once

from incident_agent.investigation.capture_file import recording_is_on
from incident_agent.storage.store import MemoryStore
from tests import sample_app
from tests.helpers import freezereplay_or_skip, policy
from tests.sample_system import LIBRARY

ROOT = Path(__file__).resolve().parents[1]
# Settings from a developer's shell or .env must not change a test.
LEAKING_PREFIXES = ("LLM_", "OPENAI_", "ANTHROPIC_", "XAI_", "GEMINI_", "INVESTIGATION_", "REMEDIATOR_")
LEAKING_NAMES = (
    "DATABASE_URL", "STORE_PATH", "LIVE_INVESTIGATION", "WORKER_ID", "SLACK_WEBHOOK_URL",
    "JAEGER_OTLP_ENDPOINT", "TELEMETRY_PROFILE", "TRACE_VIEWER_URL", "CONSOLE_ALLOWED_HOSTS",
    "INTAKE_ALLOWED_HOSTS",
)


def reset_tracer_provider() -> None:
    """OTel allows one global provider; reset it so each test can capture."""
    trace_api._TRACER_PROVIDER = None
    trace_api._TRACER_PROVIDER_SET_ONCE = Once()


@pytest.fixture(autouse=True)
def isolated(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    for name in list(os.environ):
        if name.startswith(LEAKING_PREFIXES) or name in LEAKING_NAMES:
            monkeypatch.delenv(name)
    monkeypatch.setenv("INCIDENT_SYSTEM", "tests.sample_system:LIBRARY_APP")
    sample_app.reset_state()
    home = tmp_path_factory.mktemp("home")
    policy(home, "human-approval").rename(home / "remediation.policy.yaml")
    monkeypatch.setenv("INCIDENT_HOME", str(home))
    monkeypatch.setenv("INCIDENT_ENV_FILE", str(tmp_path / "no.env"))
    monkeypatch.setenv("CAPTURE_DIR", str(tmp_path / "capture"))
    monkeypatch.setenv("ALERT_GROUP_SECONDS", "0")
    # A closed port, so an unmocked source fails at once and never reaches a running stack.
    for name in ("PROMETHEUS", "LOGS", "SENTRY", "CHANGE_HISTORY", "GIT_LOCAL"):
        monkeypatch.setenv(f"{name}_URL", "http://127.0.0.1:9")
    reset_tracer_provider()
    recording_is_on.cache_clear()
    yield
    reset_tracer_provider()


@pytest.fixture
def freezereplay() -> Any:
    """For a test of recording or replay. It is skipped without the optional package."""
    return freezereplay_or_skip()


@pytest.fixture(scope="session")
def postgres_dsn() -> Iterator[str]:
    """A new migrated database for this run. CI sets REQUIRE_POSTGRES so a skip is a failure."""
    admin = os.environ.get("TEST_DATABASE_URL")
    if not admin:
        message = "TEST_DATABASE_URL is unset"
        if os.environ.get("REQUIRE_POSTGRES") == "1":
            pytest.fail(message)
        pytest.skip(message)
    import psycopg
    from psycopg.conninfo import make_conninfo

    from incident_agent.storage.migrate import migrate

    name = f"incident_test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name}")
    dsn = make_conninfo(admin, dbname=name)
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            migrate(conn, LIBRARY)
        yield dsn
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(f"DROP DATABASE {name} WITH (FORCE)")


@pytest.fixture
def postgres_store(postgres_dsn: str) -> Iterator[Any]:
    import psycopg

    from incident_agent.storage.postgres_store import PostgresStore

    with psycopg.connect(postgres_dsn, autocommit=True) as conn:
        conn.execute("TRUNCATE investigations, notification_outbox, audit_log, remediation_actions CASCADE")
    store = PostgresStore(postgres_dsn, schema_wait_seconds=5)
    yield store
    store.close()


@pytest.fixture(params=["memory", "postgres"])
def store(request: pytest.FixtureRequest) -> Any:
    return MemoryStore() if request.param == "memory" else request.getfixturevalue("postgres_store")


__all__ = ["ROOT", "reset_tracer_provider"]
