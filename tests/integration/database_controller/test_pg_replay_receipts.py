"""Opt in with EVILEYE_TEST_PG_* only. Never read project credentials."""

import datetime
import json
import os
from threading import Event, Thread
from types import SimpleNamespace
from uuid import uuid4

import numpy as np
import psycopg2
from psycopg2 import pool, sql
import pytest

from evileye.database_controller.database_controller_pg import DatabaseControllerPg
from evileye.database_controller.db_adapter_attribute_events import DatabaseAdapterAttributeEvents
from evileye.database_controller.db_adapter_objects import DatabaseAdapterObjects
from evileye.database_controller.image_storage_service import ImageStorageService
from evileye.database_controller.migrations import WRITE_RECEIPTS_DDL
from evileye.events_detectors.event_attribute import AttributeEvent

pytestmark = pytest.mark.integration


@pytest.fixture
def database(tmp_path):
    env = {key: os.environ.get("EVILEYE_TEST_PG_" + key)
           for key in ("HOST", "PORT", "USER", "PASSWORD", "DB")}
    if not all(env.values()):
        if os.environ.get("EVILEYE_REQUIRE_PG_SMOKE") == "1":
            pytest.fail("Missing EVILEYE_TEST_PG_* settings")
        pytest.skip("Set EVILEYE_TEST_PG_* to use an isolated test PostgreSQL")
    assert env["HOST"] in ("localhost", "127.0.0.1", "::1")
    schema = "replay_test_" + uuid4().hex

    class TestConnection(psycopg2.extensions.connection):
        fault = None

        def commit(self):
            if self.fault == "before":
                raise psycopg2.OperationalError("before commit")
            super().commit()
            if self.fault == "after":
                raise psycopg2.OperationalError("lost commit response")

    db = DatabaseControllerPg({})
    db.params = {"image_dir": str(tmp_path), "preview_width": 32, "preview_height": 24}
    db._image_storage = ImageStorageService(str(tmp_path), 32, 24)
    db.conn_pool = pool.ThreadedConnectionPool(
        1, 2, host=env["HOST"], port=env["PORT"], dbname=env["DB"], user=env["USER"],
        password=env["PASSWORD"], connect_timeout=3,
        options=f"-c search_path={schema}", connection_factory=TestConnection,
    )
    try:
        db.query_once(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        db.query_once(WRITE_RECEIPTS_DDL)
        yield db, TestConnection
    finally:
        TestConnection.fault = None
        try:
            db.query_once(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        finally:
            db.conn_pool.closeall()


def _frame():
    return SimpleNamespace(image=np.full((24, 32, 3), 72, np.uint8))


@pytest.mark.parametrize("fault", ["before", "after"])
def test_restart_on_either_side_of_commit(database, tmp_path, fault):
    db, connection = database
    db.query_once("CREATE TABLE objects (record_id serial, bounding_box real[])")
    item = (
        "insert", "INSERT INTO objects (bounding_box) VALUES (%s) RETURNING record_id, bounding_box",
        [[1, 2, 3, 4]], "preview.jpg", "frame.jpg", _frame(),
    )
    adapter = DatabaseAdapterObjects(db)
    adapter.queue_in.put_nowait(item)
    connection.fault = fault
    adapter._execute_query()
    connection.fault = None
    spool = adapter._ensure_spool()
    assert spool.pending_count() == 1
    assert len(list((spool.root / "blobs").glob("*.jpg"))) == 1
    assert db.query_once("SELECT count(*) FROM objects") == [(int(fault == "after"),)]

    # Fresh adapter. Retry must recover RETURNING for images without a second INSERT.
    recovery = DatabaseAdapterObjects(db)
    recovery._try_replay_spool()
    assert spool.pending_count() == 0
    assert not list((spool.root / "blobs").iterdir())
    assert db.query_once("SELECT bounding_box FROM objects") == [([1, 2, 3, 4],)]
    assert (tmp_path / "frame.jpg").stat().st_size > 0
    assert (tmp_path / "preview.jpg").stat().st_size > 0


@pytest.mark.parametrize("count", (31, 32, 33))
def test_attribute_shutdown_and_replay(database, tmp_path, count):
    db, _ = database
    db.query_once("""
        CREATE TABLE attribute_events (
            event_id integer, source_id integer, time_stamp timestamp, time_finished timestamp,
            object_id integer, event_name text, attrs text, class_id integer,
            box_found real[], box_finished real[], preview_path_found text,
            frame_path_found text, video_path_found text, video_path_finished text
        )
    """)
    adapter = DatabaseAdapterAttributeEvents(db)
    adapter.set_params(table_name="attribute_events", event_name="AttributeEvent")
    for number in range(count):
        ts = datetime.datetime(2026, 1, 2, microsecond=number)
        event = AttributeEvent(ts, "attribute", 1, number, "ppe", ["hat"])
        event.event_id = number
        event.time_found = ts
        event.img_found = _frame()
        event.box_found = [0, 0, 16, 12]
        adapter.insert(event)
    # Hold the worker at the same point until stop() has measured the queue.
    gate = Event()

    class PausedWorker(Thread):
        def run(self):
            gate.wait(timeout=10)
            adapter._execute_query()

        def join(self, timeout=None):
            gate.set()
            super().join(timeout)

    adapter.query_thread = PausedWorker()
    adapter.start()
    adapter.stop()
    assert not adapter.query_thread.is_alive()
    spool = adapter._ensure_spool()
    expected_spooled = count if count >= 32 else 0
    assert spool.pending_count() == expected_spooled
    records = [json.loads(p.read_text(encoding="utf-8")) for p in spool.root.glob("*.json")]
    assert len({r["operation_id"] for r in records}) == expected_spooled
    assert all(r["box"] == [0, 0, 16, 12] and r["v"] == 2 for r in records)
    assert {spool.blob_path(r["image_file"]) for r in records} == set((spool.root / "blobs").glob("*.jpg"))
    adapter._try_replay_spool()
    assert spool.pending_count() == 0
    assert not list((spool.root / "blobs").glob("*.jpg"))
    assert db.query_once("SELECT event_id, box_found FROM attribute_events ORDER BY event_id") == [
        (number, [0, 0, 0.5, 0.5]) for number in range(count)
    ]
    assert len(list((tmp_path / "Events").rglob("*.jpeg"))) == count * 2
    db.flush_write_receipts()
    assert db.query_once("SELECT count(*) FROM evileye_write_receipts") == [(0,)]


def test_replay_waits_for_media_and_unlink_acknowledgement(database, tmp_path, monkeypatch):
    db, _ = database
    db.query_once("CREATE TABLE objects (record_id serial, bounding_box real[])")
    item = (
        "insert", "INSERT INTO objects (bounding_box) VALUES (%s) RETURNING record_id, bounding_box",
        [[1, 2, 3, 4]], "preview.jpg", "frame.jpg", _frame(),
    )
    adapter = DatabaseAdapterObjects(db)
    spool = adapter._ensure_spool()
    assert spool.append(adapter._queue_item_spool_record(item))
    with monkeypatch.context() as patch:
        patch.setattr(db._image_storage, "save_image", lambda *a, **k: (False, True))
        assert spool.replay(adapter._replay_spool_item) == 0
    assert adapter.preview_write_failures == 1
    assert adapter.frame_write_failures == 0
    assert spool.pending_count() == 1
    assert len(list((spool.root / "blobs").iterdir())) == 1
    with monkeypatch.context() as patch:
        patch.setattr(spool, "_remove", lambda path: False)
        assert spool.replay(adapter._replay_spool_item) == 0
    assert spool.pending_count() == 1
    assert db.query_once("SELECT count(*) FROM objects") == [(1,)]
    assert spool.replay(adapter._replay_spool_item) == 1
    assert spool.pending_count() == 0
    assert not list((spool.root / "blobs").iterdir())
    assert db.query_once("SELECT count(*) FROM objects") == [(1,)]
    assert (tmp_path / "preview.jpg").stat().st_size > 0


def test_full_spool_does_not_forget_accepted_shutdown_item(database):
    db, _ = database
    db.query_once("CREATE TABLE objects (record_id serial, bounding_box real[])")
    adapter = DatabaseAdapterObjects(db)
    adapter.set_params(table_name="objects", queue_maxsize=1)
    adapter.queue_in.put_nowait((
        "insert", "INSERT INTO objects (bounding_box) VALUES (%s) RETURNING record_id, bounding_box",
        [[1, 2, 3, 4]], "preview.jpg", "frame.jpg", _frame(),
    ))
    spool = adapter._ensure_spool()
    spool.max_bytes = 16
    adapter.stop()
    assert adapter.get_runtime_stats()["pending_spill"] == 1
    assert adapter.get_runtime_stats()["spool_rejections"] == 1
    assert spool.pending_count() == 0
    assert not list(spool.root.rglob("*.jpg"))
    spool.max_bytes = 65536
    adapter.stop()
    assert adapter.get_runtime_stats()["pending_spill"] == 0
    assert spool.pending_count() == 1
    adapter._try_replay_spool()
    assert spool.pending_count() == 0
    assert db.query_once("SELECT count(*) FROM objects") == [(1,)]
