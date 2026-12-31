"""One-shot schema migration, seed data, and least-privilege roles.

This is the only process that changes the schema. Services check the version and stop
when it does not match.
"""

from __future__ import annotations

import os
import sys
import time
from typing import Any, Optional

from incident_agent.shared.system import System, load_system
from incident_agent.storage.model import expected_version, migration_files

MIGRATION_LOCK = 20481216

# The investigation role serves the API, worker, console, and notifier.
INVESTIGATION_ROLE = "incident_investigation"
REMEDIATION_ROLE = "incident_remediation"
ROLE_PASSWORDS = {
    INVESTIGATION_ROLE: "INVESTIGATION_DB_PASSWORD",
    REMEDIATION_ROLE: "REMEDIATION_DB_PASSWORD",
}
ROLE_WRITES = {
    INVESTIGATION_ROLE: {
        "INSERT, UPDATE": (
            "investigations",
            "alerts",
            "queue_jobs",
            "evidence",
            "notification_outbox",
            "notification_deliveries",
        ),
        "INSERT": ("hypotheses", "llm_turns", "diagnosis_feedback", "audit_log"),
    },
    REMEDIATION_ROLE: {
        "INSERT, UPDATE": ("remediation_actions",),
        "UPDATE": ("investigations",),
        "INSERT": ("policy_checks", "approvals", "audit_log", "notification_outbox"),
    },
}


def applied_versions(conn: Any) -> list[int]:
    return [row[0] for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()]


def migrate(conn: Any, system: Optional[System] = None) -> list[int]:
    """Apply each pending migration once, in order, and seed the system. Returns the versions applied now."""
    system = system or load_system()
    applied_now = []
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK,))
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
              version INTEGER PRIMARY KEY,
              name TEXT NOT NULL,
              applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        done = set(applied_versions(conn))
        for version, path in migration_files():
            if version in done:
                continue
            conn.execute(path.read_text(encoding="utf-8"))
            conn.execute("INSERT INTO schema_migrations (version, name) VALUES (%s, %s)", (version, path.name))
            applied_now.append(version)
        _seed(conn, system)
    return applied_now


def _seed(conn: Any, system: System) -> None:
    """Add the rows that are missing. A stored row never changes."""
    for service, depends_on, kind in system.dependencies:
        conn.execute(
            """
            INSERT INTO service_dependencies (service, depends_on, kind) VALUES (%s, %s, %s)
            ON CONFLICT (service, depends_on) DO NOTHING
            """,
            (service, depends_on, kind),
        )
    for note in system.notes:
        conn.execute(
            """
            INSERT INTO incident_notes (id, service, cause, notes)
            VALUES (%s, %s, %s, %s) ON CONFLICT (id) DO NOTHING
            """,
            (note["id"], note["service"], note["cause"], note["notes"]),
        )


def apply_roles(conn: Any, passwords: dict[str, str]) -> None:
    """Create or refresh the service roles. Each role gets only the writes it needs."""
    from psycopg import sql

    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK,))
        for role, password in passwords.items():
            name = sql.Identifier(role)
            exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
            verb = sql.SQL("ALTER") if exists else sql.SQL("CREATE")
            conn.execute(sql.SQL("{} ROLE {} LOGIN PASSWORD {}").format(verb, name, sql.Literal(password)))
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(name))
            conn.execute(sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {}").format(name))
            conn.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA public TO {}").format(name))
            conn.execute(sql.SQL("GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO {}").format(name))
            for privileges, tables in ROLE_WRITES[role].items():
                for table in tables:
                    conn.execute(
                        sql.SQL("GRANT {} ON {} TO {}").format(sql.SQL(privileges), sql.Identifier(table), name)
                    )


def connect_when_ready(dsn: str, wait_seconds: float = 60.0) -> Any:
    import psycopg

    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            return psycopg.connect(dsn, autocommit=True)
        except psycopg.OperationalError:
            if time.monotonic() > deadline:
                raise
            time.sleep(1)


def main() -> int:
    dsn = os.environ.get("MIGRATION_DATABASE_URL")
    if not dsn:
        print("migrate: MIGRATION_DATABASE_URL is required", file=sys.stderr)
        return 2
    passwords = {role: os.environ.get(env) or "" for role, env in ROLE_PASSWORDS.items()}
    missing = [ROLE_PASSWORDS[role] for role, value in passwords.items() if not value]
    if missing:
        print(f"migrate: {', '.join(missing)} required", file=sys.stderr)
        return 2
    with connect_when_ready(dsn) as conn:
        applied = migrate(conn)
        apply_roles(conn, passwords)
        print(f"migrate: applied {applied or 'nothing'}, schema version {expected_version()}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
