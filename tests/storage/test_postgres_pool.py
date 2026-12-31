"""The connections of the Postgres store: dead sessions, a server that goes away, limits, and close."""

from __future__ import annotations

import socket
import subprocess
import sys
import threading
import time
from typing import Any, Iterator

import pytest

from incident_agent.storage.model import StoreUnavailable
from tests.helpers import run_together

APPLICATION = "pool-test"


class Gate:
    """A local port that forwards to Postgres. Closing it ends every session, as a stopped server does."""

    def __init__(self, target: tuple[str, int]) -> None:
        self.target = target
        self.port = 0
        self._sockets: list[socket.socket] = []
        self.open()

    def open(self) -> None:
        self._listener = socket.create_server(("127.0.0.1", self.port))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._accept, args=(self._listener,), daemon=True).start()

    def close(self) -> None:
        # A blocked accept keeps the port open until shutdown or a last connection wakes it.
        for item in [self._listener, *self._sockets]:
            try:
                item.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            item.close()
        self._sockets = []

    def _accept(self, listener: socket.socket) -> None:
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return
            server = socket.create_connection(self.target)
            self._sockets += [client, server]
            for source, sink in ((client, server), (server, client)):
                threading.Thread(target=self._copy, args=(source, sink), daemon=True).start()

    @staticmethod
    def _copy(source: socket.socket, sink: socket.socket) -> None:
        try:
            while data := source.recv(65536):
                sink.sendall(data)
            sink.shutdown(socket.SHUT_RDWR)
        except OSError:
            return


@pytest.fixture
def gate(postgres_dsn: str) -> Iterator[Gate]:
    from psycopg.conninfo import conninfo_to_dict

    settings = conninfo_to_dict(postgres_dsn)
    item = Gate((str(settings.get("host") or "127.0.0.1"), int(settings.get("port") or 5432)))
    yield item
    item.close()


def through(gate: Gate, dsn: str) -> str:
    from psycopg.conninfo import make_conninfo

    return make_conninfo(dsn, host="127.0.0.1", port=gate.port)


def use_connections(store: Any, count: int) -> list[int]:
    """Hold `count` connections at the same time and return their backend ids."""
    barrier = threading.Barrier(count)

    def hold(_: int) -> int:
        with store._connect() as conn:
            barrier.wait(10)
            return conn.info.backend_pid

    return run_together(count, hold)


def terminate(dsn: str, pids: list[int]) -> None:
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        for pid in pids:
            conn.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,))


def sessions(dsn: str) -> int:
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        return conn.execute("SELECT count(*) FROM pg_stat_activity WHERE application_name = %s", (APPLICATION,)).fetchone()[0]


def pool_threads() -> list[str]:
    return [thread.name for thread in threading.enumerate() if thread.name.startswith("pool-")]


@pytest.mark.parametrize("count", [1, 8])
def test_a_read_succeeds_after_every_idle_session_ended(postgres_store: Any, postgres_dsn: str, count: int) -> None:
    postgres_store.ensure_investigation("inv-1", "catalog")
    pids = use_connections(postgres_store, count)
    assert len(set(pids)) == count
    terminate(postgres_dsn, pids)
    assert postgres_store.get_investigation("inv-1")["service"] == "catalog"
    assert not set(use_connections(postgres_store, count)) & set(pids)


def test_a_session_that_ends_in_a_transaction_gives_an_error_and_is_not_reused(postgres_store: Any, postgres_dsn: str) -> None:
    import psycopg

    postgres_store.ensure_investigation("inv-1", "catalog")
    runs = 0
    with pytest.raises(psycopg.OperationalError):
        with postgres_store._connect() as conn:
            runs += 1
            pid = conn.info.backend_pid
            conn.execute("UPDATE investigations SET service = 'other'")
            terminate(postgres_dsn, [pid])
    assert runs == 1 and conn.closed
    assert postgres_store.get_investigation("inv-1")["service"] == "catalog"
    assert pid not in use_connections(postgres_store, 2)


def test_work_on_a_connection_that_closed_before_the_commit_is_an_error(postgres_store: Any) -> None:
    import psycopg

    with pytest.raises(psycopg.OperationalError):
        with postgres_store._connect() as conn:
            conn.execute("UPDATE investigations SET service = 'other'")
            conn.close()


def test_the_store_recovers_after_the_server_was_away(gate: Gate, postgres_dsn: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from incident_agent.storage import postgres_store as module

    store = module.PostgresStore(through(gate, postgres_dsn), schema_wait_seconds=5)
    try:
        use_connections(store, 8)
        gate.close()
        for _ in range(2):
            started = time.monotonic()
            with pytest.raises(StoreUnavailable, match="no postgres connection"):
                store.list_actions()
            assert time.monotonic() - started < 5
        gate.open()
        assert store.list_actions() == []
        assert len(set(use_connections(store, 8))) == 8
    finally:
        store.close()


def test_many_calls_do_not_add_up_their_waits_while_the_server_is_away(gate: Gate, postgres_dsn: str) -> None:
    from incident_agent.storage.postgres_store import PostgresStore

    store = PostgresStore(through(gate, postgres_dsn), schema_wait_seconds=5)
    one_at_a_time = threading.Lock()

    def fail(_: int) -> None:
        with one_at_a_time, pytest.raises(StoreUnavailable):
            store.list_actions()

    try:
        use_connections(store, 3)
        gate.close()
        started = time.monotonic()
        run_together(3, fail)
        for number in range(5):
            fail(number)
        assert time.monotonic() - started < 5
        gate.open()
        assert store.list_actions() == []
    finally:
        store.close()


def test_a_returned_connection_is_used_when_the_server_accepts_no_other(postgres_store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """At the connection limit of the server, one slow transaction must not stop the store after it ended."""
    import psycopg

    from incident_agent.storage import postgres_store as module

    def refuse(*_: Any, **__: Any) -> None:
        raise psycopg.OperationalError("too many connections")

    monkeypatch.setattr(module, "SERVER_WAIT_SECONDS", 0.3)
    with postgres_store._connect():
        monkeypatch.setattr(psycopg, "connect", refuse)
        monkeypatch.setattr(psycopg.Connection, "connect", refuse)
        for _ in range(2):
            with pytest.raises(StoreUnavailable):
                postgres_store.list_actions()
    assert postgres_store.list_actions() == []


def test_the_first_read_after_an_outage_of_any_length_succeeds(postgres_dsn: str) -> None:
    from psycopg.conninfo import conninfo_to_dict

    from incident_agent.storage.postgres_store import PostgresStore

    settings = conninfo_to_dict(postgres_dsn)
    target = (str(settings.get("host") or "127.0.0.1"), int(settings.get("port") or 5432))
    # Close together where a pause that doubles is longer than the wait of a caller.
    outages = (*(3.1 + step / 10 for step in range(12)), 5.0, 6.0, 7.0)

    def read(index: int) -> list[Any]:
        gate = Gate(target)
        store = PostgresStore(through(gate, postgres_dsn), schema_wait_seconds=5)
        try:
            use_connections(store, 2)
            gate.close()
            ended = time.monotonic() + outages[index]
            with pytest.raises(StoreUnavailable):
                store.list_actions()
            time.sleep(max(0.0, ended - time.monotonic()))
            gate.open()
            return store.list_actions()
        finally:
            store.close()
            gate.close()

    assert run_together(len(outages), read) == [[]] * len(outages)


def test_a_store_does_not_start_without_a_server(gate: Gate, postgres_dsn: str) -> None:
    from incident_agent.storage.postgres_store import PostgresStore

    dsn, before = through(gate, postgres_dsn), pool_threads()
    gate.close()
    started = time.monotonic()
    with pytest.raises(StoreUnavailable, match="store is not ready: no postgres connection"):
        PostgresStore(dsn, schema_wait_seconds=0)
    assert time.monotonic() - started < 5
    assert pool_threads() == before
    with pytest.raises(StoreUnavailable, match="store is not ready: ProgrammingError"):
        PostgresStore("not a connection string")


def test_the_ninth_connection_waits_for_a_limited_time(postgres_store: Any) -> None:
    release, ready = threading.Event(), threading.Barrier(9)

    def hold() -> None:
        with postgres_store._connect():
            ready.wait(10)
            release.wait(10)

    threads = [threading.Thread(target=hold) for _ in range(8)]
    for thread in threads:
        thread.start()
    ready.wait(10)
    try:
        started = time.monotonic()
        with pytest.raises(StoreUnavailable, match="no postgres connection within 1 seconds"):
            with postgres_store._connect(1.0):
                pytest.fail("a ninth connection was given")
        assert 0.9 < time.monotonic() - started < 5
    finally:
        release.set()
        for thread in threads:
            thread.join()
    assert postgres_store.list_actions() == []


def test_a_full_pool_is_not_taken_for_a_server_that_is_away(postgres_store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from incident_agent.storage import postgres_store as module

    monkeypatch.setattr(module, "SERVER_WAIT_SECONDS", 0.2)
    release, ready = threading.Event(), threading.Barrier(9)

    def hold() -> None:
        with postgres_store._connect():
            ready.wait(10)
            release.wait(10)

    threads = [threading.Thread(target=hold) for _ in range(8)]
    for thread in threads:
        thread.start()
    ready.wait(10)
    threading.Timer(1.0, release.set).start()
    started = time.monotonic()
    assert postgres_store.list_actions() == []
    assert time.monotonic() - started > 0.5
    for thread in threads:
        thread.join()
    assert postgres_store._in_use == 0


def test_the_pool_has_the_documented_limits(postgres_store: Any) -> None:
    pool = postgres_store._pool
    assert (pool.min_size, pool.max_size, pool.max_idle, pool.reconnect_timeout) == (0, 8, 60.0, 3.0)
    assert pool.kwargs["connect_timeout"] == 5


def test_a_worker_stops_in_time_while_the_server_is_away(gate: Gate, postgres_dsn: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from incident_agent.investigation import worker
    from incident_agent.storage.postgres_store import PostgresStore

    store = PostgresStore(through(gate, postgres_dsn), schema_wait_seconds=5)
    store.accept_alerts([{"alert_id": "a-stop", "correlation_key": "k-stop", "service": "catalog"}])
    stop = threading.Event()

    def investigate(leased: Any, investigation: dict[str, Any], *_: Any) -> None:
        gate.close()
        stop.set()
        started.append(time.monotonic())
        leased.update_investigation(investigation["id"], status="investigating")

    started: list[float] = []
    monkeypatch.setattr(worker, "_investigate", investigate)
    monkeypatch.setattr(worker, "build_store", lambda **_: store)
    worker.loop(stop)
    assert started and time.monotonic() - started[0] < 9


def test_close_ends_every_connection_and_thread(postgres_dsn: str) -> None:
    from psycopg.conninfo import make_conninfo

    from incident_agent.storage.postgres_store import PostgresStore

    before = pool_threads()
    store = PostgresStore(make_conninfo(postgres_dsn, application_name=APPLICATION), schema_wait_seconds=5)
    use_connections(store, 3)
    assert sessions(postgres_dsn) == 3
    with store._connect() as conn:
        conn.execute("INSERT INTO investigations (id, status, correlation_key, service) VALUES ('inv-close', 'queued', 'k-close', 'catalog')")
        store.close()
        store.close()
        with pytest.raises(StoreUnavailable, match="postgres store is closed"):
            store.list_actions()
    # The work that ran during the close is committed, and its connection is closed after it.
    assert conn.closed and pool_threads() == before
    deadline = time.monotonic() + 5
    while sessions(postgres_dsn) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert sessions(postgres_dsn) == 0
    later = PostgresStore(postgres_dsn, schema_wait_seconds=5)
    assert later.get_investigation("inv-close")["service"] == "catalog"
    later.close()


def test_a_process_ends_quickly_without_close(postgres_dsn: str) -> None:
    code = (
        "import sys, time\n"
        "from incident_agent.storage.postgres_store import PostgresStore\n"
        "store = PostgresStore(sys.argv[1], schema_wait_seconds=5)\n"
        "store.list_actions()\n"
        "print(time.time(), flush=True)\n"
    )
    done = subprocess.run([sys.executable, "-c", code, postgres_dsn], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and time.time() - float(done.stdout) < 3, done.stderr
    assert done.stderr == ""
