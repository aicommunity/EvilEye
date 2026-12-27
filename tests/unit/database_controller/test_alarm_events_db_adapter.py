from threading import Event

import psycopg2
import pytest
from psycopg2 import sql
from psycopg2.extras import Json

from evileye.database_controller.db_adapter_alarm_events import DatabaseAdapterAlarmEvents
from evileye.events_detectors.alarm_event import AlarmEvent
from evileye.events_control.events_processor import EventsProcessor


class _FakeDatabase:
    def __init__(self, *, connected=True, failures=0):
        self.connected = connected
        self.failures = failures
        self.params = {"image_dir": "."}
        self.cameras = []
        self.queries = []
        self.saved = Event()
        self.worker_entered = Event()
        self.allow_query = Event()
        self.block_query = False

    def get_params(self):
        return self.params

    def get_cameras_params(self):
        return self.cameras

    def get_project_id(self):
        return 11

    def get_job_id(self):
        return 23

    def is_connected(self):
        return self.connected

    def query_once(self, query, values):
        return self.query_checked(query, values)

    def query_checked(self, query, values):
        if self.block_query:
            self.worker_entered.set()
            self.allow_query.wait(timeout=2)
        if self.failures:
            self.failures -= 1
            raise psycopg2.OperationalError("temporary database outage")
        self.queries.append((query, values))
        self.saved.set()


def _make_adapter(db):
    adapter = DatabaseAdapterAlarmEvents(db)
    adapter.set_params(table_name="alarm_events", queue_maxsize=4)
    adapter.init()
    return adapter


def test_alarm_database_adapter_retries_and_drains_before_stop():
    db = _FakeDatabase(failures=1)
    adapter = _make_adapter(db)
    alarm = AlarmEvent(
        "ppe_violation",
        severity="critical",
        source_id=7,
        source_name="camera-7",
        details={"rule": "hardhat_required"},
        alarm_id="stable-db-alarm",
    )
    alarm.set_id(42)

    adapter.start()
    adapter.insert(alarm)
    adapter.stop()

    assert db.saved.is_set()
    assert len(db.queries) == 1
    query, values = db.queries[0]
    assert isinstance(query, sql.Composed)
    assert "ON CONFLICT (alarm_id) DO NOTHING" in query._wrapped[-1]._wrapped
    assert values[:7] == [
        42,
        "stable-db-alarm",
        alarm.timestamp,
        "ppe_violation",
        "critical",
        7,
        "camera-7",
    ]
    assert isinstance(values[7], Json)
    assert values[7].adapted == {"rule": "hardhat_required"}
    assert values[8:] == [11, 23]
    assert adapter.get_runtime_stats()["processed_items"] == 1
    assert adapter.get_runtime_stats()["queue_failures"] == 0
    assert adapter.get_runtime_stats()["worker_alive"] is False


def test_alarm_database_adapter_defers_disconnected_writes_to_spool(tmp_path, monkeypatch):
    # Audit A5 (stage 2): a disconnected database no longer rejects and loses
    # the event - it is deferred to the local pg_spool and replayed later.
    monkeypatch.chdir(tmp_path)
    adapter = _make_adapter(_FakeDatabase(connected=False))
    alarm = AlarmEvent("ppe_violation", alarm_id="offline-db-alarm")

    adapter.insert(alarm)

    stats = adapter.get_runtime_stats()
    assert stats["degraded"] is True
    assert stats["spooled_items"] == 1
    assert "disconnected" in stats["last_error"]
    processor_stats = EventsProcessor([adapter], None).get_runtime_stats()
    assert processor_stats["degraded"] is True


def test_alarm_database_adapter_still_rejects_when_spool_unavailable(tmp_path, monkeypatch):
    # Without a spool (e.g. unpicklable payload / unwritable disk) the old
    # explicit rejection contract still holds.
    monkeypatch.chdir(tmp_path)
    adapter = _make_adapter(_FakeDatabase(connected=False))
    monkeypatch.setattr(adapter, "_ensure_spool", lambda: None)

    with pytest.raises(ConnectionError, match="is disconnected"):
        adapter.insert(AlarmEvent("ppe_violation", alarm_id="offline-db-alarm"))

    assert adapter.get_runtime_stats()["queue_failures"] == 1


def test_postgres_checked_query_retries_operational_failure():
    import logging

    from evileye.database_controller.database_controller_pg import DatabaseControllerPg
    from evileye.database_controller.database_error_handler import DatabaseErrorHandler

    class _Cursor:
        def __init__(self, pool):
            self.pool = pool

        def execute(self, query, values):
            self.pool.attempts += 1
            if self.pool.attempts == 1:
                raise psycopg2.OperationalError("connection reset")

        def fetchall(self):
            return [(1,)]

        def close(self):
            pass

    class _Connection:
        closed = 0

        def __init__(self, pool):
            self.pool = pool

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            self.closed = 1

        def cursor(self):
            return _Cursor(self.pool)

    class _Pool:
        def __init__(self):
            self.attempts = 0
            self.returned = 0

        def getconn(self):
            return _Connection(self)

        def putconn(self, connection, close=False):
            self.returned += 1
            if close:
                connection.close()

    pool = _Pool()
    database = object.__new__(DatabaseControllerPg)
    database.conn_pool = pool
    database.error_handler = DatabaseErrorHandler(logging.getLogger("test-postgres-query"))

    assert database.query_checked("SELECT 1", None) == [(1,)]
    assert pool.attempts == 2
    assert pool.returned == 2


def test_postgres_checked_query_raises_when_pool_is_unavailable():
    from evileye.database_controller.database_controller_pg import DatabaseControllerPg
    from evileye.database_controller.database_error_handler import DatabaseErrorHandler

    database = object.__new__(DatabaseControllerPg)
    database.conn_pool = None
    database.error_handler = DatabaseErrorHandler()

    with pytest.raises(psycopg2.OperationalError, match="pool is unavailable"):
        database.query_checked("SELECT 1", None)


def test_alarm_database_adapter_reports_queue_overflow():
    db = _FakeDatabase()
    db.block_query = True
    adapter = _make_adapter(db)
    adapter.set_params(table_name="alarm_events", queue_maxsize=1)

    adapter.start()
    adapter.insert(AlarmEvent("ppe_violation", alarm_id="processing-alarm"))
    assert db.worker_entered.wait(timeout=1)
    adapter.insert(AlarmEvent("ppe_violation", alarm_id="queued-alarm"))
    try:
        with pytest.raises(RuntimeError, match="queue is full"):
            adapter.insert(AlarmEvent("ppe_violation", alarm_id="overflow-alarm"))
    finally:
        db.allow_query.set()
        adapter.stop()

    stats = adapter.get_runtime_stats()
    assert stats["queue_size"] == 0
    assert stats["queue_failures"] == 1
    assert stats["enqueue_rejections"] == 1
    assert stats["degraded"] is True


def test_alarm_adapter_bounds_queue_and_recovers_fifo_after_sustained_outage(tmp_path, monkeypatch):
    import time

    monkeypatch.chdir(tmp_path)

    class _OutageDatabase(_FakeDatabase):
        def __init__(self):
            super().__init__()
            self.outage_started = Event()
            self.outage_attempts = 0
            self.outage_active = True
            self.persisted_alarm_ids = []

        def query_checked(self, query, values):
            alarm_id = values[1]
            if self.outage_active:
                self.outage_started.set()
                self.outage_attempts += 1
                if self.outage_attempts == 3:
                    # Recover after the adapter exhausts its bounded retry budget.
                    self.outage_active = False
                raise psycopg2.OperationalError("database remains unavailable")
            self.queries.append((query, values))
            self.persisted_alarm_ids.append(alarm_id)
            self.saved.set()

    db = _OutageDatabase()
    adapter = _make_adapter(db)
    adapter.set_params(table_name="alarm_events", queue_maxsize=2)
    adapter.start()
    try:
        adapter.insert(AlarmEvent("ppe_violation", alarm_id="outage-alarm"))
        assert db.outage_started.wait(timeout=1)

        # The worker is retrying the failing write; two later alarms fit, while
        # the next write is explicitly rejected instead of growing memory use.
        adapter.insert(AlarmEvent("ppe_violation", alarm_id="recovery-1"))
        adapter.insert(AlarmEvent("ppe_violation", alarm_id="recovery-2"))
        with pytest.raises(RuntimeError, match="queue is full"):
            adapter.insert(AlarmEvent("ppe_violation", alarm_id="overflow"))

        deadline = time.monotonic() + 3
        while adapter.get_runtime_stats()["queue_failures"] < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert adapter.get_runtime_stats()["queue_failures"] >= 2
        assert db.outage_attempts == 3

        # Stage 2 (audit A5): the spooled first alarm is replayed after the
        # connection recovers - wait for the replay before shutting down so
        # the assertion does not race the worker.
        deadline = time.monotonic() + 3
        while (
            adapter.get_runtime_stats().get("replayed_items", 0) < 1
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)

        adapter.stop()
    finally:
        if adapter.get_runtime_stats()["worker_alive"]:
            adapter.stop()

    stats = adapter.get_runtime_stats()
    # Stage 2 (audit A5): the first alarm is no longer lost - after the retry
    # budget it is spooled and replayed once the connection recovers, so all
    # three alarms persist (the replayed alarm lands between the recovery
    # writes depending on timing).
    assert sorted(db.persisted_alarm_ids) == ["outage-alarm", "recovery-1", "recovery-2"]
    assert stats["queue_size"] == 0
    assert stats["queue_failures"] == 2  # compatibility aggregate
    assert stats["spooled_items"] == 1
    assert stats["replayed_items"] == 1
    assert stats["enqueue_rejections"] == 1
    assert stats["terminal_write_failures"] == 1
    assert stats["degraded"] is True
    assert "database remains unavailable" in stats["last_error"]
    assert stats["worker_alive"] is False


def test_alarm_database_adapter_shutdown_timeout_is_visible_and_restart_is_safe():
    db = _FakeDatabase()
    db.block_query = True
    adapter = _make_adapter(db)
    adapter.stop_timeout_secs = 0.05
    adapter.start()
    adapter.insert(AlarmEvent("ppe_violation", alarm_id="blocked-alarm"))
    assert db.worker_entered.wait(timeout=1)

    try:
        adapter.stop()
        stats = adapter.get_runtime_stats()
        assert stats["worker_alive"] is True
        assert stats["closing"] is True
        assert stats["shutdown_timeouts"] == 1
        assert stats["enqueue_rejections"] == 0
        assert stats["terminal_write_failures"] == 0
        assert stats["degraded"] is True
        assert "shutdown timed out" in stats["last_error"]
        with pytest.raises(RuntimeError, match="worker is not running"):
            adapter.insert(AlarmEvent("ppe_violation", alarm_id="late-alarm"))
        assert adapter.get_runtime_stats()["enqueue_rejections"] == 1
        with pytest.raises(RuntimeError, match="previous worker is still stopping"):
            adapter.start()
    finally:
        db.allow_query.set()
        adapter.query_thread.join(timeout=2)

    assert adapter.get_runtime_stats()["worker_alive"] is False
    adapter.stop_timeout_secs = 1.0
    adapter.start()
    adapter.stop()
    assert adapter.get_runtime_stats()["worker_alive"] is False


def test_large_queue_is_spooled_on_stop_instead_of_being_dropped(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db = _FakeDatabase()
    db.params = {"image_dir": str(tmp_path)}
    db.block_query = True
    adapter = DatabaseAdapterAlarmEvents(db)
    adapter.set_params(table_name="alarm_events", queue_maxsize=64)
    adapter.init()
    adapter.stop_timeout_secs = 0.05
    adapter.start()
    for index in range(40):
        adapter.insert(AlarmEvent("ppe_violation", alarm_id=f"queued-{index}"))
    assert db.worker_entered.wait(timeout=1)

    try:
        adapter.stop()
        assert adapter.get_runtime_stats()["shutdown_timeouts"] == 1
        db.allow_query.set()
        adapter.query_thread.join(timeout=2)
    finally:
        db.allow_query.set()
        if adapter.query_thread is not None:
            adapter.query_thread.join(timeout=2)

    stats = adapter.get_runtime_stats()
    assert stats["worker_alive"] is False
    assert stats["queue_size"] == 0
    assert stats["spooled_items"] >= 32


def test_postgres_pool_uses_finite_connection_and_statement_timeouts(monkeypatch):
    import evileye.database_controller.database_controller_pg as pg_module
    from evileye.core.logger import get_module_logger
    from evileye.database_controller.database_controller_pg import DatabaseControllerPg

    captured = {}

    class _Pool:
        pass

    def make_pool(*args, **kwargs):
        captured.update(kwargs)
        return _Pool()

    monkeypatch.setattr(pg_module.pool, "ThreadedConnectionPool", make_pool)
    database = object.__new__(DatabaseControllerPg)
    database.logger = get_module_logger("test-db-timeouts")
    database.host_name = "127.0.0.1"
    database.port = 5432
    database.database_name = "test"
    database.user_name = "test"
    database.password = ""
    database.connect_timeout_secs = 4
    database.statement_timeout_ms = 1234
    database.conn_pool = None
    database.tables = {}
    database._project_created = True
    database._job_created = True
    database.cameras_params = []
    database._insert_cam_info = lambda cameras: None

    database.connect_impl()

    assert captured["connect_timeout"] == 4
    assert captured["options"] == "-c statement_timeout=1234ms"
    assert captured["keepalives"] == 1
    assert captured["keepalives_idle"] == 10
    assert captured["keepalives_interval"] == 5
    assert captured["keepalives_count"] == 3


def test_alarm_database_adapter_bounds_large_burst_and_preserves_accepted_fifo():
    burst_size = 256
    max_queue_size = 8

    class _BlockingDatabase(_FakeDatabase):
        def __init__(self):
            super().__init__()
            self.persisted_alarm_ids = []

        def query_checked(self, query, values):
            self.worker_entered.set()
            if not self.allow_query.wait(timeout=5):
                raise TimeoutError("test did not release the blocked database write")
            self.queries.append((query, values))
            self.persisted_alarm_ids.append(values[1])
            self.saved.set()

    db = _BlockingDatabase()
    adapter = DatabaseAdapterAlarmEvents(db)
    adapter.set_params(table_name="alarm_events", queue_maxsize=max_queue_size)
    adapter.init()
    adapter.start()
    accepted_ids = []
    try:
        adapter.insert(AlarmEvent("ppe_violation", alarm_id="burst-inflight"))
        assert db.worker_entered.wait(timeout=1)

        for index in range(burst_size):
            alarm_id = f"burst-{index}"
            try:
                adapter.insert(AlarmEvent("ppe_violation", alarm_id=alarm_id))
            except RuntimeError as error:
                assert "queue is full" in str(error)
            else:
                accepted_ids.append(alarm_id)

        stats = adapter.get_runtime_stats()
        assert stats["queue_size"] == max_queue_size
        assert stats["enqueue_rejections"] == burst_size - max_queue_size
        assert accepted_ids == [f"burst-{index}" for index in range(max_queue_size)]
    finally:
        db.allow_query.set()
        adapter.stop()

    assert db.persisted_alarm_ids == ["burst-inflight", *accepted_ids]
    stats = adapter.get_runtime_stats()
    assert stats["queue_size"] == 0
    assert stats["worker_alive"] is False
    assert stats["processed_items"] == 1 + len(accepted_ids)
    assert stats["degraded"] is True
