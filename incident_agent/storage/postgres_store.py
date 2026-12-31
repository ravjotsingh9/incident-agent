"""The store that several services share, in Postgres. It shares only the `Store` contract with memory."""

from __future__ import annotations

import atexit
import json
import re
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Any, Iterable, Iterator, Optional

from incident_agent.shared.tracing import store_span
from incident_agent.storage.model import (
    ACTION_FIELDS,
    CLAIMED_ACTION_STATUSES,
    DEFAULT_LIMIT,
    DELIVERY_CLAIM_SECONDS,
    DELIVERY_MAX_ATTEMPTS,
    INVESTIGATION_FIELDS,
    LEASED_STATUSES,
    STOPPABLE_STATUSES,
    STOPPED_JOIN_SECONDS,
    STOPPED_REASON,
    TERMINAL_STATUSES,
    LeaseLost,
    StoreUnavailable,
    budget_from_turns,
    check_fields,
    check_transition,
    clean,
    evidence_order,
    expected_version,
    stopped_body,
    new_id,
)

# Bound each process so query clients cannot open an unlimited number of sessions.
POOL_MAX_CONNECTIONS = 8
POOL_IDLE_SECONDS = 60.0
POOL_WAIT_SECONDS = 10.0
# Shorter than the wait for a full pool, so a stop and the console's page do not hang while the server is away.
SERVER_WAIT_SECONDS = 3.0
CONNECT_TIMEOUT_SECONDS = 5
CLOSE_SECONDS = 1.0
SCHEMA_WAIT_SECONDS = 60.0


def _epoch(column: str, alias: Optional[str] = None) -> str:
    name = alias or column.rsplit(".", 1)[-1]
    return f"EXTRACT(EPOCH FROM {column})::double precision AS {name}"


INVESTIGATION_COLUMNS = ", ".join(
    [
        "id, status, correlation_key, service",
        _epoch("opened_at"),
        _epoch("closed_at"),
        "claimed_by, lease_token",
        _epoch("lease_expires_at"),
        "attempts, remediation_attempts, provider_attempts, token_used, cost_used, verdict, provider_error",
        "diagnosis, diagnosis_detail, confidence, confidence_facts, cited_handles",
        "trace_context, alert_state, outcome_reason",
    ]
)
ACTION_COLUMNS = ", ".join(
    [
        "id, investigation_id, mode, action, service, status, reason, health_result, prior_values, superseded",
        _epoch("requested_at"),
        _epoch("executed_at"),
    ]
)
NOTIFICATION_COLUMNS = ", ".join(
    ["id, seq, investigation_id, kind, body", _epoch("created_at"), _epoch("delivered_at")]
)
_JSON_FIELDS = {"diagnosis_detail", "confidence_facts", "cited_handles", "trace_context", "prior_values"}


# json.dumps writes a NUL and a surrogate as one of these escapes.
_SUSPECT_ESCAPE = re.compile(r"\\u(?:0000|d[89a-f])")


def _json(value: Any, default: Any = None) -> str:
    """Encode a value for a jsonb column. Every jsonb write uses it."""
    encoded = json.dumps(value, default=default)
    return json.dumps(clean(json.loads(encoded))) if _SUSPECT_ESCAPE.search(encoded) else encoded


def _lookup(value: Any) -> Any:
    """A query parameter. An id that Postgres cannot hold becomes NULL, which equals no row."""
    return None if isinstance(value, str) and clean(value) != value else value


def _assignments(fields: dict[str, Any]) -> tuple[list[str], list[Any]]:
    parts, values = [], []
    for name, value in fields.items():
        if name in _JSON_FIELDS:
            parts.append(f"{name} = %s::jsonb")
            values.append(None if value is None else _json(value))
        elif name == "executed_at":
            parts.append("executed_at = to_timestamp(%s)")
            values.append(value)
        else:
            parts.append(f"{name} = %s")
            values.append(clean(value))
    if fields.get("status") in TERMINAL_STATUSES:
        parts.append("closed_at = COALESCE(closed_at, NOW())")
    return parts, values


class PostgresStore:
    """Uses SKIP LOCKED for claims and conditional updates for decisions."""

    def __init__(self, dsn: str, schema_wait_seconds: float = SCHEMA_WAIT_SECONDS) -> None:
        import psycopg
        from psycopg.conninfo import conninfo_to_dict
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        try:
            # The connection string wins when it names a connect timeout.
            settings = {"connect_timeout": CONNECT_TIMEOUT_SECONDS, **conninfo_to_dict(dsn), "row_factory": dict_row}
        except psycopg.ProgrammingError as exc:
            raise StoreUnavailable(f"store is not ready: {type(exc).__name__}") from None
        self._psycopg = psycopg
        self._usage = threading.Lock()
        self._in_use = 0
        # When a connection was last lent or came back open.
        self._last_alive = 0.0
        # Set when a wait ended without a connection, until one is lent or comes back open.
        self._away = False
        self._settings: dict[str, Any] = settings
        self._pool = ConnectionPool(
            kwargs=settings,
            min_size=0,
            max_size=POOL_MAX_CONNECTIONS,
            max_idle=POOL_IDLE_SECONDS,
            # The pause between two attempts doubles. This limit starts it again, so no pause outlasts the wait of a caller.
            reconnect_timeout=SERVER_WAIT_SECONDS,
            check=self._check,
            open=True,
        )
        # A process that ends with an open pool prints an error on new Python versions, which refuse to join a thread then.
        atexit.register(self.close)
        self._wait_for_schema(schema_wait_seconds)

    def _wait_for_schema(self, wait_seconds: float) -> None:
        """Wait for the migration service. This store never changes the schema."""
        wanted = expected_version()
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                with self._connect(min(POOL_WAIT_SECONDS, max(1.0, deadline - time.monotonic()))) as conn:
                    row = conn.execute("SELECT MAX(version) AS version FROM schema_migrations").fetchone()
                found = row["version"]
                if found == wanted:
                    return
                problem = f"schema version is {found}, this code needs {wanted}"
            except StoreUnavailable as exc:
                problem = str(exc)
            except self._psycopg.Error as exc:
                problem = type(exc).__name__
            if time.monotonic() > deadline:
                self.close()
                raise StoreUnavailable(f"store is not ready: {problem}")
            time.sleep(1)

    def close(self) -> None:
        """Close the idle connections and hand out no new ones. A connection in use closes when its work ends."""
        atexit.unregister(self.close)
        self._pool.close(CLOSE_SECONDS)

    def _check(self, conn: Any) -> None:
        """Test a connection before its use. A restart ends every session, so one dead connection has all idle ones tested."""
        try:
            self._pool.check_connection(conn)
        except self._psycopg.Error:
            self._pool.check()
            raise

    def _borrow(self, wait: float) -> Any:
        """A connection of the pool. Only a caller that waits for busy connections waits for the whole time."""
        from psycopg_pool import PoolClosed, PoolTimeout

        self._fail_while_away()
        started = time.monotonic()
        first = min(wait, SERVER_WAIT_SECONDS)
        try:
            try:
                conn = self._pool.getconn(first)
            except PoolTimeout as exc:
                with self._usage:
                    # A connection that another caller got meanwhile also shows that the server answers.
                    busy = self._in_use >= POOL_MAX_CONNECTIONS or self._last_alive >= started
                    self._away = not busy
                left = wait - (time.monotonic() - started)
                if not busy or left <= 0:
                    raise StoreUnavailable(f"no postgres connection within {first:.0f} seconds") from exc
                conn = self._pool.getconn(left)
        except PoolClosed as exc:
            raise StoreUnavailable("postgres store is closed") from exc
        except PoolTimeout as exc:
            raise StoreUnavailable(f"no postgres connection within {wait:.0f} seconds") from exc
        with self._usage:
            self._in_use += 1
            self._last_alive = time.monotonic()
            self._away = False
        return conn

    def _fail_while_away(self) -> None:
        """After one wait found no server, each later call asks it once. Without this, the waits of many calls add up."""
        if not self._away:
            return
        try:
            self._psycopg.connect(**{**self._settings, "connect_timeout": int(SERVER_WAIT_SECONDS)}).close()
        except self._psycopg.Error as exc:
            raise StoreUnavailable("no postgres connection, the server is away") from exc

    def _give_back(self, conn: Any) -> None:
        with self._usage:
            self._in_use -= 1
            if not conn.closed:
                self._last_alive = time.monotonic()
                # The pool has a working connection again, also when the server accepts no further one.
                self._away = False
        self._pool.putconn(conn)

    @contextmanager
    def _connect(self, wait_seconds: Optional[float] = None) -> Iterator[Any]:
        """One transaction. StoreUnavailable means that it never began. Only a connection error discards the connection."""
        conn = self._borrow(POOL_WAIT_SECONDS if wait_seconds is None else wait_seconds)
        try:
            # A connection of a pool stays open after this block, which commits or rolls back.
            with conn:
                try:
                    with store_span("query"):
                        yield conn
                    # The block skips the commit of a closed connection without an error. This one raises.
                    conn.commit()
                except (self._psycopg.OperationalError, self._psycopg.InterfaceError):
                    conn.close()
                    raise
        finally:
            self._give_back(conn)

    # Helpers -----------------------------------------------------------------

    def _rows(self, query: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(query, tuple(_lookup(value) for value in params)).fetchall()]

    def _row(self, query: str, params: Iterable[Any] = ()) -> Optional[dict[str, Any]]:
        rows = self._rows(query, params)
        return rows[0] if rows else None

    @staticmethod
    def _lock_investigation(conn: Any, investigation_id: str, lease_token: Optional[str]) -> None:
        row = conn.execute(
            "SELECT lease_token FROM investigations WHERE id = %s FOR UPDATE", (investigation_id,)
        ).fetchone()
        if row is None:
            raise KeyError(investigation_id)
        if lease_token is not None and row["lease_token"] != lease_token:
            raise LeaseLost(f"lease lost for {investigation_id}")

    @staticmethod
    def _load_investigation(conn: Any, investigation_id: str) -> Optional[dict[str, Any]]:
        row = conn.execute(
            f"SELECT {INVESTIGATION_COLUMNS} FROM investigations WHERE id = %s", (_lookup(investigation_id),)
        ).fetchone()
        return dict(row) if row else None

    # Alerts and investigations ------------------------------------------------

    def accept_alerts(self, alerts: list[dict[str, Any]], delay_seconds: float = 0.0) -> list[dict[str, Any]]:
        results: dict[int, dict[str, Any]] = {}
        # One lock order for every payload, so two overlapping webhooks cannot deadlock.
        ordered = sorted(enumerate(alerts), key=lambda item: (item[1]["correlation_key"], item[1]["alert_id"]))
        with self._connect() as conn:
            for index, alert in ordered:
                results[index] = self._accept(conn, alert, delay_seconds)
        return [results[index] for index in range(len(alerts))]

    def _accept(self, conn: Any, alert: dict[str, Any], delay_seconds: float) -> dict[str, Any]:
        key = alert["correlation_key"]
        if alert.get("resolved"):
            return {"duplicate": False, "resolved": True, "investigation": self._resolve(conn, alert)}
        existing = conn.execute(
            "SELECT investigation_id FROM alerts WHERE alert_id = %s", (alert["alert_id"],)
        ).fetchone()
        if existing:
            return {
                "duplicate": True,
                "resolved": False,
                "investigation": self._load_investigation(conn, existing["investigation_id"]),
            }
        investigation_id = self._open_investigation(conn, key, alert["service"], delay_seconds)
        inserted = conn.execute(
            """
            INSERT INTO alerts (alert_id, fingerprint, service, alert_name, payload, investigation_id)
            VALUES (%s, %s, %s, %s, %s::jsonb, %s)
            ON CONFLICT (alert_id) DO NOTHING RETURNING alert_id
            """,
            (
                alert["alert_id"],
                alert.get("fingerprint"),
                alert["service"],
                alert.get("alert_name"),
                _json(alert.get("payload") or {}),
                investigation_id,
            ),
        ).fetchone()
        return {
            "duplicate": inserted is None,
            "resolved": False,
            "investigation": self._load_investigation(conn, investigation_id),
        }

    def _resolve(self, conn: Any, alert: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Mark one alert. Its investigation is resolved when none of its alerts still fires."""
        match = (alert["alert_id"], alert.get("fingerprint"))
        # The investigation is locked first, as for a new alert, so the two cannot deadlock.
        row = conn.execute(
            """
            SELECT i.id FROM investigations i
            WHERE i.closed_at IS NULL AND EXISTS (
              SELECT 1 FROM alerts a WHERE a.investigation_id = i.id AND (a.alert_id = %s OR a.fingerprint = %s)
            )
            ORDER BY i.id LIMIT 1 FOR UPDATE
            """,
            match,
        ).fetchone()
        conn.execute(
            """
            UPDATE alerts SET resolved_at = NOW()
            WHERE resolved_at IS NULL AND (alert_id = %s OR fingerprint = %s)
            """,
            match,
        )
        if row is None:
            return None
        conn.execute(
            """
            UPDATE investigations SET alert_state = 'resolved'
            WHERE id = %s AND NOT EXISTS (
              SELECT 1 FROM alerts WHERE investigation_id = %s AND resolved_at IS NULL
            )
            """,
            (row["id"], row["id"]),
        )
        self._audit(conn, "alertmanager", "alert_resolved", {"alert_id": alert["alert_id"]}, row["id"])
        return self._load_investigation(conn, row["id"])

    @staticmethod
    def _open_investigation(conn: Any, correlation_key: str, service: str, delay_seconds: float) -> str:
        """Return the one open investigation for a correlation key, creating it when needed."""
        while True:
            # A recently stopped investigation whose fault still fires takes its later alerts.
            stopped = conn.execute(
                """
                SELECT i.id FROM investigations i
                WHERE i.correlation_key = %s AND i.outcome_reason = %s
                  AND i.closed_at > NOW() - make_interval(secs => %s)
                  AND EXISTS (SELECT 1 FROM alerts a WHERE a.investigation_id = i.id AND a.resolved_at IS NULL)
                  AND NOT EXISTS (
                    SELECT 1 FROM investigations o WHERE o.correlation_key = i.correlation_key AND o.closed_at IS NULL
                  )
                LIMIT 1
                """,
                (correlation_key, STOPPED_REASON, STOPPED_JOIN_SECONDS),
            ).fetchone()
            if stopped:
                return stopped["id"]
            created = conn.execute(
                """
                INSERT INTO investigations (id, status, correlation_key, service)
                VALUES (%s, 'queued', %s, %s)
                ON CONFLICT (correlation_key) WHERE closed_at IS NULL DO NOTHING
                RETURNING id
                """,
                (new_id("inv"), correlation_key, service),
            ).fetchone()
            if created:
                conn.execute(
                    """
                    INSERT INTO queue_jobs (id, investigation_id, available_at)
                    VALUES (%s, %s, NOW() + make_interval(secs => %s))
                    """,
                    (new_id("job"), created["id"], float(delay_seconds)),
                )
                return created["id"]
            current = conn.execute(
                """
                UPDATE investigations SET alert_state = 'firing'
                WHERE correlation_key = %s AND closed_at IS NULL RETURNING id
                """,
                (correlation_key,),
            ).fetchone()
            if current:
                return current["id"]

    def alerts_for(self, investigation_id: str) -> list[dict[str, Any]]:
        return self._rows(
            f"""
            SELECT alert_id, fingerprint, service, alert_name, payload, investigation_id, {_epoch("received_at")},
                   {_epoch("resolved_at")}
            FROM alerts WHERE investigation_id = %s ORDER BY alerts.received_at
            """,
            (investigation_id,),
        )

    def ensure_investigation(self, investigation_id: str, service: str = "unknown") -> dict[str, Any]:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO investigations (id, status, correlation_key, service)
                VALUES (%s, 'queued', %s, %s) ON CONFLICT (id) DO NOTHING
                """,
                (investigation_id, investigation_id, service),
            )
            return self._load_investigation(conn, investigation_id) or {}

    def get_investigation(self, investigation_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            return self._load_investigation(conn, investigation_id)

    def list_investigations(
        self,
        status: Optional[str] = None,
        open_only: bool = False,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        where, params = ["TRUE"], []
        if status is not None:
            where.append("status = %s")
            params.append(status)
        if open_only:
            where.append("closed_at IS NULL")
        return self._rows(
            f"""
            SELECT {INVESTIGATION_COLUMNS} FROM investigations WHERE {" AND ".join(where)}
            ORDER BY investigations.opened_at DESC LIMIT %s OFFSET %s
            """,
            (*params, limit, offset),
        )

    def update_investigation(
        self, investigation_id: str, lease_token: Optional[str] = None, **fields: Any
    ) -> dict[str, Any]:
        check_fields(fields, INVESTIGATION_FIELDS)
        with self._connect() as conn:
            self._lock_investigation(conn, investigation_id, lease_token)
            self._write_fields(conn, investigation_id, fields)
            return self._load_investigation(conn, investigation_id) or {}

    @staticmethod
    def _write_fields(conn: Any, investigation_id: str, fields: dict[str, Any], extra: str = "") -> None:
        parts, values = _assignments(fields)
        if extra:
            parts.append(extra)
        if parts:
            conn.execute(
                f"UPDATE investigations SET {', '.join(parts)} WHERE id = %s", (*values, investigation_id)
            )

    # Queue --------------------------------------------------------------------

    def claim(
        self,
        worker_id: str,
        lease_seconds: float = 30.0,
        skip_investigation_ids: Optional[set[str]] = None,
    ) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT i.id FROM investigations i JOIN queue_jobs j ON j.investigation_id = i.id
                WHERE i.closed_at IS NULL
                  AND NOT (i.id = ANY(%s))
                  AND (
                    (i.status = 'queued' AND j.locked_at IS NULL AND j.available_at <= NOW())
                    OR (i.status = ANY(%s) AND i.lease_expires_at < NOW())
                  )
                ORDER BY j.available_at
                LIMIT 1
                FOR UPDATE OF i SKIP LOCKED
                """,
                (list(skip_investigation_ids or []), sorted(LEASED_STATUSES)),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE queue_jobs SET locked_at = NOW(), locked_by = %s WHERE investigation_id = %s",
                (worker_id, row["id"]),
            )
            # A stored diagnosis resumes at the handoff and is not a new attempt.
            conn.execute(
                """
                UPDATE investigations
                SET attempts = attempts + CASE WHEN status = 'diagnosed' THEN 0 ELSE 1 END,
                    status = CASE WHEN status = 'diagnosed' THEN status ELSE 'claimed' END,
                    claimed_by = %s, lease_token = %s,
                    lease_expires_at = NOW() + make_interval(secs => %s)
                WHERE id = %s
                """,
                (worker_id, uuid.uuid4().hex, float(lease_seconds), row["id"]),
            )
            return self._load_investigation(conn, row["id"])

    def heartbeat(self, investigation_id: str, lease_token: str, lease_seconds: float = 30.0) -> None:
        with self._connect() as conn:
            self._lock_investigation(conn, investigation_id, lease_token)
            conn.execute(
                "UPDATE investigations SET lease_expires_at = NOW() + make_interval(secs => %s) WHERE id = %s",
                (float(lease_seconds), investigation_id),
            )

    _RELEASE = "claimed_by = NULL, lease_token = NULL, lease_expires_at = NULL"

    def complete_job(
        self, investigation_id: str, lease_token: Optional[str] = None, **fields: Any
    ) -> dict[str, Any]:
        check_fields(fields, INVESTIGATION_FIELDS)
        with self._connect() as conn:
            self._lock_investigation(conn, investigation_id, lease_token)
            self._write_fields(conn, investigation_id, fields, self._RELEASE)
            conn.execute(
                "UPDATE queue_jobs SET locked_at = COALESCE(locked_at, NOW()) WHERE investigation_id = %s",
                (investigation_id,),
            )
            return self._load_investigation(conn, investigation_id) or {}

    def stop_investigation(self, investigation_id: str, actor: str) -> Optional[dict[str, Any]]:
        """End open work and release its lease, so its worker can write nothing more."""
        with self._connect() as conn:
            self._lock_investigation(conn, investigation_id, None)
            row = self._load_investigation(conn, investigation_id) or {}
            if row["closed_at"] is not None or row["status"] not in STOPPABLE_STATUSES:
                return None
            self._write_fields(
                conn, investigation_id, {"status": "unresolved", "outcome_reason": STOPPED_REASON}, self._RELEASE
            )
            self._audit(conn, actor, "investigation_stopped", {"status": row["status"]}, investigation_id)
            conn.execute(
                "INSERT INTO notification_outbox (id, investigation_id, kind, body) VALUES (%s, %s, 'diagnosis', %s::jsonb)",
                (new_id("ntf"), investigation_id, _json(stopped_body(row))),
            )
            return self._load_investigation(conn, investigation_id)

    def requeue_job(
        self, investigation_id: str, lease_token: Optional[str] = None, delay_seconds: float = 0.0
    ) -> None:
        with self._connect() as conn:
            self._lock_investigation(conn, investigation_id, lease_token)
            self._write_fields(conn, investigation_id, {"status": "queued"}, self._RELEASE)
            conn.execute(
                """
                UPDATE queue_jobs
                SET locked_at = NULL, locked_by = NULL, available_at = NOW() + make_interval(secs => %s)
                WHERE investigation_id = %s
                """,
                (float(delay_seconds), investigation_id),
            )

    # Evidence and model turns ---------------------------------------------------

    def add_evidence(
        self,
        investigation_id: str,
        tool_name: str,
        args: dict[str, Any],
        payload: Any,
        summary: str,
        handle: Optional[str] = None,
        lease_token: Optional[str] = None,
    ) -> dict[str, Any]:
        summary = clean(summary)
        with self._connect() as conn:
            # The row lock also makes handle numbering safe for concurrent subagents.
            self._lock_investigation(conn, investigation_id, lease_token)
            if not handle:
                rows = conn.execute(
                    "SELECT id FROM evidence WHERE investigation_id = %s", (investigation_id,)
                ).fetchall()
                taken = [evidence_order(row["id"])[0] for row in rows]
                handle = f"ev-{max([0, *(number for number in taken if number < 10**9)]) + 1}"
            conn.execute(
                """
                INSERT INTO evidence (id, investigation_id, tool_name, args, payload, summary)
                VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, %s)
                ON CONFLICT (id) DO UPDATE SET tool_name = EXCLUDED.tool_name, args = EXCLUDED.args,
                  payload = EXCLUDED.payload, summary = EXCLUDED.summary
                """,
                (
                    f"{investigation_id}:{handle}",
                    investigation_id,
                    tool_name,
                    _json(args),
                    _json(payload, default=str),
                    summary,
                ),
            )
        return self.get_evidence(investigation_id, handle) or {}

    _EVIDENCE = f"""
        SELECT id, investigation_id, tool_name, args, payload, summary, {_epoch("observed_at")}
        FROM evidence WHERE investigation_id = %s
    """

    @staticmethod
    def _evidence(row: dict[str, Any]) -> dict[str, Any]:
        return {**row, "id": str(row["id"]).split(":", 1)[-1]}

    def get_evidence(self, investigation_id: str, handle: str) -> Optional[dict[str, Any]]:
        row = self._row(self._EVIDENCE + " AND id = %s", (investigation_id, f"{investigation_id}:{handle}"))
        return self._evidence(row) if row else None

    def list_evidence(self, investigation_id: str) -> list[dict[str, Any]]:
        rows = [self._evidence(row) for row in self._rows(self._EVIDENCE, (investigation_id,))]
        return sorted(rows, key=lambda row: evidence_order(row["id"]))

    def add_hypothesis(
        self,
        investigation_id: str,
        statement: str,
        status: str,
        evidence_ids: list[str],
        lease_token: Optional[str] = None,
    ) -> dict[str, Any]:
        row = {
            "id": new_id("hyp"),
            "investigation_id": investigation_id,
            "statement": clean(statement),
            "status": status,
            "evidence_ids": list(evidence_ids),
        }
        with self._connect() as conn:
            self._lock_investigation(conn, investigation_id, lease_token)
            conn.execute(
                """
                INSERT INTO hypotheses (id, investigation_id, statement, status, evidence_ids)
                VALUES (%s, %s, %s, %s, %s::jsonb)
                """,
                (row["id"], investigation_id, row["statement"], status, _json(row["evidence_ids"])),
            )
        return row

    def list_hypotheses(self, investigation_id: str) -> list[dict[str, Any]]:
        return self._rows(
            "SELECT id, investigation_id, statement, status, evidence_ids FROM hypotheses WHERE investigation_id = %s",
            (investigation_id,),
        )

    def add_llm_turn(
        self,
        investigation_id: str,
        role: str,
        provider: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cost: float,
        lease_token: Optional[str] = None,
    ) -> dict[str, Any]:
        turn_id = new_id("turn")
        with self._connect() as conn:
            self._lock_investigation(conn, investigation_id, lease_token)
            row = conn.execute(
                f"""
                INSERT INTO llm_turns (id, investigation_id, role, provider, model, input_tokens, output_tokens, cost)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id, investigation_id, role, provider, model, input_tokens, output_tokens, cost,
                  {_epoch("started_at")}
                """,
                (turn_id, investigation_id, role, provider, model, input_tokens, output_tokens, cost),
            ).fetchone()
            conn.execute(
                "UPDATE investigations SET token_used = token_used + %s, cost_used = cost_used + %s WHERE id = %s",
                (input_tokens + output_tokens, cost, investigation_id),
            )
            return dict(row)

    def list_llm_turns(self, investigation_id: str) -> list[dict[str, Any]]:
        return self._rows(
            f"""
            SELECT id, investigation_id, role, provider, model, input_tokens, output_tokens, cost,
              {_epoch("started_at")}
            FROM llm_turns WHERE investigation_id = %s ORDER BY llm_turns.started_at
            """,
            (investigation_id,),
        )

    def budget(self, investigation_id: str) -> dict[str, Any]:
        return budget_from_turns(investigation_id, self.list_llm_turns(investigation_id))

    # Service graph ----------------------------------------------------------------

    def get_dependencies(self, service: str) -> list[dict[str, Any]]:
        return self._rows(
            "SELECT service, depends_on, kind FROM service_dependencies WHERE service = %s ORDER BY depends_on",
            (service,),
        )

    def get_dependents(self, service: str) -> list[str]:
        rows = self._rows(
            "SELECT service FROM service_dependencies WHERE depends_on = %s ORDER BY service", (service,)
        )
        return [row["service"] for row in rows]

    def get_notes(self, service: str) -> list[dict[str, Any]]:
        return self._rows(
            "SELECT id, service, cause, notes FROM incident_notes WHERE service = %s ORDER BY id", (service,)
        )

    # Notifications ------------------------------------------------------------------

    @staticmethod
    def _queue_notification(conn: Any, investigation_id: str, kind: str, body: dict[str, Any]) -> dict[str, Any]:
        row = conn.execute(
            f"""
            INSERT INTO notification_outbox (id, investigation_id, kind, body)
            VALUES (%s, %s, %s, %s::jsonb) RETURNING {NOTIFICATION_COLUMNS}
            """,
            (new_id("ntf"), investigation_id, kind, _json(body)),
        ).fetchone()
        return dict(row)

    def enqueue_notification(
        self, investigation_id: str, kind: str, body: dict[str, Any], lease_token: Optional[str] = None
    ) -> dict[str, Any]:
        with self._connect() as conn:
            if lease_token is not None:
                self._lock_investigation(conn, investigation_id, lease_token)
            return self._queue_notification(conn, investigation_id, kind, body)

    def pending_notifications(self) -> list[dict[str, Any]]:
        return self._rows(
            f"SELECT {NOTIFICATION_COLUMNS} FROM notification_outbox WHERE delivered_at IS NULL ORDER BY seq"
        )

    def list_notifications(
        self, investigation_id: Optional[str] = None, limit: int = 50, before: Optional[int] = None
    ) -> list[dict[str, Any]]:
        where = ["TRUE"]
        params: list[Any] = []
        if investigation_id is not None:
            where.append("investigation_id = %s")
            params.append(investigation_id)
        if before is not None:
            where.append("seq < %s")
            params.append(before)
        return self._rows(
            f"""
            SELECT {NOTIFICATION_COLUMNS} FROM notification_outbox WHERE {" AND ".join(where)}
            ORDER BY seq DESC LIMIT %s
            """,
            (*params, limit),
        )

    def claim_deliveries(self, channels: Iterable[str], limit: int = 20) -> list[dict[str, Any]]:
        names = list(channels)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO notification_deliveries (notification_id, channel)
                SELECT o.id, c.channel FROM notification_outbox o CROSS JOIN unnest(%s::text[]) AS c(channel)
                WHERE o.delivered_at IS NULL
                ON CONFLICT DO NOTHING
                """,
                (names,),
            )
            rows = conn.execute(
                f"""
                WITH due AS (
                  SELECT d.notification_id, d.channel
                  FROM notification_deliveries d JOIN notification_outbox o ON o.id = d.notification_id
                  WHERE d.status = 'pending' AND d.next_attempt_at <= NOW() AND d.channel = ANY(%s)
                  ORDER BY o.seq LIMIT %s FOR UPDATE OF d SKIP LOCKED
                ), taken AS (
                  UPDATE notification_deliveries d
                  SET attempts = d.attempts + 1, next_attempt_at = NOW() + make_interval(secs => %s)
                  FROM due WHERE d.notification_id = due.notification_id AND d.channel = due.channel
                  RETURNING d.notification_id, d.channel, d.attempts
                )
                SELECT o.id, o.seq, o.investigation_id, o.kind, o.body, {_epoch("o.created_at")},
                  {_epoch("o.delivered_at")}, taken.channel, taken.attempts
                FROM taken JOIN notification_outbox o ON o.id = taken.notification_id ORDER BY o.seq
                """,
                (names, limit, DELIVERY_CLAIM_SECONDS),
            ).fetchall()
            return [dict(row) for row in rows]

    def finish_delivery(
        self, notification_id: str, channel: str, error: Optional[str] = None, retry_seconds: float = 0.0
    ) -> None:
        with self._connect() as conn:
            conn.execute("SELECT 1 FROM notification_outbox WHERE id = %s FOR UPDATE", (notification_id,))
            conn.execute(
                """
                UPDATE notification_deliveries
                SET last_error = %s::text,
                    status = CASE WHEN %s::text IS NULL THEN 'delivered'
                                  WHEN attempts >= %s THEN 'failed' ELSE 'pending' END,
                    next_attempt_at = NOW() + make_interval(secs => %s)
                WHERE notification_id = %s AND channel = %s
                """,
                (error, error, DELIVERY_MAX_ATTEMPTS, float(retry_seconds), notification_id, channel),
            )
            conn.execute(
                """
                UPDATE notification_outbox SET delivered_at = NOW()
                WHERE id = %s AND delivered_at IS NULL AND NOT EXISTS (
                  SELECT 1 FROM notification_deliveries WHERE notification_id = %s AND status = 'pending'
                )
                """,
                (notification_id, notification_id),
            )

    def list_deliveries(self, notification_id: str) -> list[dict[str, Any]]:
        return self._rows(
            f"""
            SELECT notification_id, channel, status, attempts, {_epoch("next_attempt_at")}, last_error
            FROM notification_deliveries WHERE notification_id = %s ORDER BY channel
            """,
            (notification_id,),
        )

    # Audit and feedback -----------------------------------------------------------

    @staticmethod
    def _audit(
        conn: Any, actor: str, event: str, detail: dict[str, Any], investigation_id: Optional[str]
    ) -> dict[str, Any]:
        row = conn.execute(
            f"""
            INSERT INTO audit_log (id, actor, investigation_id, event, detail)
            VALUES (%s, %s, %s, %s, %s::jsonb)
            RETURNING id, {_epoch("at")}, actor, investigation_id, event, detail
            """,
            (new_id("aud"), actor, investigation_id, event, _json(detail, default=str)),
        ).fetchone()
        return dict(row)

    def audit(
        self, actor: str, event: str, detail: dict[str, Any], investigation_id: Optional[str] = None
    ) -> dict[str, Any]:
        with self._connect() as conn:
            return self._audit(conn, actor, event, detail, investigation_id)

    def list_audit(self, investigation_id: Optional[str] = None, limit: int = DEFAULT_LIMIT) -> list[dict[str, Any]]:
        where, params = ("investigation_id = %s", [investigation_id]) if investigation_id is not None else ("TRUE", [])
        rows = self._rows(
            f"""
            SELECT id, {_epoch("at")}, actor, investigation_id, event, detail FROM audit_log
            WHERE {where} ORDER BY audit_log.at DESC LIMIT %s
            """,
            (*params, limit),
        )
        return rows[::-1]

    def save_feedback(self, investigation_id: str, rating: str, actor: str) -> dict[str, Any]:
        with self._connect() as conn:
            self._lock_investigation(conn, investigation_id, None)
            row = conn.execute(
                f"""
                INSERT INTO diagnosis_feedback (id, investigation_id, rating, actor) VALUES (%s, %s, %s, %s)
                RETURNING id, investigation_id, rating, actor, {_epoch("created_at")}
                """,
                (new_id("fb"), investigation_id, rating, actor),
            ).fetchone()
            return dict(row)

    def list_feedback(self, investigation_id: str) -> list[dict[str, Any]]:
        return self._rows(
            f"""
            SELECT id, investigation_id, rating, actor, {_epoch("created_at")}
            FROM diagnosis_feedback WHERE investigation_id = %s ORDER BY diagnosis_feedback.created_at
            """,
            (investigation_id,),
        )

    # Remediation ------------------------------------------------------------------

    def create_action(
        self, action: dict[str, Any], checks: list[dict[str, Any]], claim: Optional[tuple[str, float]] = None
    ) -> Optional[dict[str, Any]]:
        owner, seconds = claim or (None, None)
        with self._connect() as conn:
            row = conn.execute(
                f"""
                INSERT INTO remediation_actions
                  (id, investigation_id, mode, action, service, status, claimed_by, claim_expires_at)
                VALUES (%s, %s, %s, %s, %s, 'requested', %s, NOW() + make_interval(secs => %s))
                ON CONFLICT (investigation_id) WHERE NOT superseded DO NOTHING RETURNING {ACTION_COLUMNS}
                """,
                (*(action[name] for name in ("id", "investigation_id", "mode", "action", "service")), owner, seconds),
            ).fetchone()
            if row is None:
                return None
            self._write_checks(conn, action["id"], checks, "request")
            return dict(row)

    def transition_action(
        self,
        action_id: str,
        expected: str,
        status: str,
        approval: Optional[dict[str, str]] = None,
        claim: Optional[tuple[str, float]] = None,
        close: Optional[tuple[str, dict[str, Any]]] = None,
        **fields: Any,
    ) -> Optional[dict[str, Any]]:
        check_transition(expected, status)
        check_fields(fields, ACTION_FIELDS)
        parts, values = _assignments(fields)
        free, owner = "", []
        if claim:
            parts, values = [*parts, self._CLAIM], [*values, *claim]
            free, owner = f"AND {self._CLAIMABLE}", [claim[0]]
        else:
            parts = [*parts, "claimed_by = NULL, claim_expires_at = NULL"]
        with self._connect() as conn:
            row = conn.execute(
                f"""
                UPDATE remediation_actions SET {', '.join(["status = %s", *parts])}
                WHERE id = %s AND status = %s {free} RETURNING {ACTION_COLUMNS}
                """,
                (status, *values, action_id, expected, *owner),
            ).fetchone()
            if row is None:
                return None
            if approval:
                conn.execute(
                    "INSERT INTO approvals (id, action_id, actor, decision) VALUES (%s, %s, %s, %s)",
                    (new_id("apr"), action_id, approval["actor"], approval["decision"]),
                )
            if close:
                reason, body = close
                self._write_fields(conn, row["investigation_id"], {"status": "closed", "outcome_reason": reason})
                self._queue_notification(conn, row["investigation_id"], "remediation_status", body)
            return dict(row)

    _CLAIM = "claimed_by = %s, claim_expires_at = NOW() + make_interval(secs => %s)"
    _CLAIMABLE = "(claimed_by IS NULL OR claimed_by = %s OR claim_expires_at < NOW())"

    def claim_action(self, action_id: str, owner: str, seconds: float) -> Optional[dict[str, Any]]:
        return self._row(
            f"""
            UPDATE remediation_actions SET {self._CLAIM}
            WHERE id = %s AND status = ANY(%s) AND {self._CLAIMABLE} RETURNING {ACTION_COLUMNS}
            """,
            (owner, float(seconds), action_id, sorted(CLAIMED_ACTION_STATUSES), owner),
        )

    def release_action(self, action_id: str, owner: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE remediation_actions SET claimed_by = NULL, claim_expires_at = NULL WHERE id = %s AND claimed_by = %s",
                (action_id, owner),
            )

    def get_action(self, action_id: str) -> Optional[dict[str, Any]]:
        return self._row(f"SELECT {ACTION_COLUMNS} FROM remediation_actions WHERE id = %s", (action_id,))

    def list_actions(
        self,
        investigation_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = DEFAULT_LIMIT,
    ) -> list[dict[str, Any]]:
        where, params = ["TRUE"], []
        if investigation_id is not None:
            where.append("investigation_id = %s")
            params.append(investigation_id)
        if status is not None:
            where.append("status = %s")
            params.append(status)
        return self._rows(
            f"""
            SELECT {ACTION_COLUMNS} FROM remediation_actions WHERE {" AND ".join(where)}
            ORDER BY remediation_actions.requested_at DESC LIMIT %s
            """,
            (*params, limit),
        )

    @staticmethod
    def _write_checks(conn: Any, action_id: str, checks: list[dict[str, Any]], stage: str) -> None:
        for position, check in enumerate(checks):
            conn.execute(
                """
                INSERT INTO policy_checks (id, action_id, stage, position, check_name, passed, reason)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (new_id("chk"), action_id, stage, position, check["check_name"], check.get("passed"), check["reason"]),
            )

    def save_policy_checks(self, action_id: str, checks: list[dict[str, Any]], stage: str = "execution") -> None:
        with self._connect() as conn:
            self._write_checks(conn, action_id, checks, stage)

    def list_policy_checks(self, action_ids: list[str]) -> list[dict[str, Any]]:
        return self._rows(
            """
            SELECT id, action_id, stage, position, check_name, passed, reason FROM policy_checks
            WHERE action_id = ANY(%s) ORDER BY action_id, stage DESC, position
            """,
            (list(action_ids),),
        )

    def get_approval(self, action_id: str) -> Optional[dict[str, Any]]:
        rows = self.list_approvals([action_id])
        return rows[0] if rows else None

    def list_approvals(self, action_ids: list[str]) -> list[dict[str, Any]]:
        return self._rows(
            f"""
            SELECT DISTINCT ON (action_id) id, action_id, actor, decision, {_epoch("decided_at")} FROM approvals
            WHERE action_id = ANY(%s) ORDER BY action_id, approvals.decided_at DESC
            """,
            (list(action_ids),),
        )

    def last_action_at(self, service: str, exclude_action_id: Optional[str] = None) -> Optional[float]:
        row = self._row(
            """
            SELECT EXTRACT(EPOCH FROM MAX(executed_at))::double precision AS at FROM remediation_actions
            WHERE service = %s AND (%s::text IS NULL OR id <> %s)
            """,
            (service, exclude_action_id, exclude_action_id),
        )
        return row["at"] if row else None
