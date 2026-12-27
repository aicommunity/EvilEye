"""Spool file ownership, budget, publication and acknowledgement contracts."""

import datetime
import errno
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import psycopg2
import pytest

from evileye.database_controller.db_adapter_attribute_events import DatabaseAdapterAttributeEvents
from evileye.database_controller.image_storage_service import ImageStorageService
from evileye.database_controller.json_adapter_attribute_events import JsonAdapterAttributeEvents
from evileye.database_controller.pg_spool import PgSpool, SpoolRecord
from evileye.events_detectors.event_attribute import AttributeEvent


def _frame():
    return np.zeros((16, 24, 3), dtype=np.uint8)


def _record():
    record = SpoolRecord()
    record["image_file"] = record.add_image(_frame())
    return record


def test_budget_includes_unreferenced_legacy_images_without_removing_them(tmp_path):
    spool = PgSpool(tmp_path, max_bytes=1024)
    legacy = spool.root / "blobs" / "unknown.jpg"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"J" * 550)
    assert spool.append({"item": 1})
    assert not spool.append(_record())
    assert spool.last_reject == "budget"
    assert spool.pending_count() == 1
    assert list(legacy.parent.iterdir()) == [legacy]
    assert spool.replay(lambda _: None) == 1
    assert legacy.read_bytes() == b"J" * 550


def test_partial_attachment_append_is_rolled_back(tmp_path, monkeypatch):
    spool = PgSpool(tmp_path)
    write = spool._write_new

    def fail_json(path, data, created):
        write(path, data, created)
        if path.suffix == ".tmp":
            raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(spool, "_write_new", fail_json)
    assert not spool.append(_record())
    assert spool.last_reject == "io"
    assert not [p for p in spool.root.rglob("*") if p.is_file()]


def test_only_acknowledged_exclusive_references_are_released(tmp_path):
    spool = PgSpool(tmp_path)
    record = _record()
    blob = spool.blob_path(record["image_file"])
    assert spool.append(record)
    assert spool.append({"images": {"img_found": record["image_file"]}})
    assert spool.replay(lambda _: False) == 0
    assert blob.exists()
    assert spool.replay(lambda _: None, max_items=1) == 1
    assert blob.exists()
    assert spool.replay(lambda _: None) == 1
    assert not blob.exists()


def test_quarantine_keeps_shared_attachments(tmp_path):
    spool = PgSpool(tmp_path)
    record = _record()
    assert spool.append(record)
    assert spool.append({"image_file": record["image_file"], "bad": True})

    def process(item):
        if item.get("bad"):
            raise ValueError("invalid operation")

    assert spool.replay(process) == 1
    assert spool.quarantined == 1
    assert spool.blob_path(record["image_file"]).is_file()


def test_legacy_replay_executes_sql_even_if_queue_full(tmp_path):
    calls = []

    def query_once(query, values):
        calls.append(values[0])
        if len(calls) == 1:
            raise psycopg2.OperationalError("down")

    db = SimpleNamespace(get_params=lambda: {"image_dir": str(tmp_path)},
                         get_cameras_params=lambda: [], query_once=query_once)
    adapter = DatabaseAdapterAttributeEvents(db)
    adapter.set_params(table_name="attribute_events", event_name="AttributeEvent", queue_maxsize=1)
    adapter.queue_in.put_nowait(("occupied",))
    spool = adapter._ensure_spool()
    ts = datetime.datetime(2026, 12, 1)
    event = AttributeEvent(ts, "attribute", 1, 3, "ppe", ["hat"])
    event.event_id = 42
    event.time_found = ts
    assert spool.append({"v": 1, "kind": "deferred", "adapter": "AttributeEvent",
                         "op": "insert", "event_type": "AttributeEvent",
                         "fields": adapter._json_ready(vars(event)), "images": {}})
    assert spool.replay(adapter._replay_spool_item) == 0
    assert spool.pending_count() == 1
    assert spool.replay(adapter._replay_spool_item) == 1
    assert calls == [42, 42]
    assert adapter.queue_in.get_nowait() == ("occupied",)


@pytest.mark.parametrize("fail_preview", [True, False])
def test_imwrite_false_keeps_prior_file_and_reports_correct_side(tmp_path, monkeypatch, fail_preview):
    storage = ImageStorageService(str(tmp_path), 12, 12)
    frame = SimpleNamespace(image=_frame())
    failed_file = tmp_path / ("preview.jpeg" if fail_preview else "frame.jpeg")
    failed_file.write_bytes(b"previous")
    imwrite = cv2.imwrite

    def fail_one_side(path, pixels):
        if (pixels.shape[1] == 12) == fail_preview:
            Path(path).write_bytes(b"partial")
            return False
        return imwrite(path, pixels)

    monkeypatch.setattr(cv2, "imwrite", fail_one_side)
    saved = storage.save_image_simple("preview.jpeg", "frame.jpeg", frame)
    assert saved == (not fail_preview, fail_preview)
    assert failed_file.read_bytes() == b"previous"
    assert len(list(tmp_path.glob("*.jpeg"))) == 2

    adapter = JsonAdapterAttributeEvents()
    adapter.set_params(image_dir=str(tmp_path))
    adapter.init()
    adapter._image_storage = storage
    event = AttributeEvent(datetime.datetime(2026, 12, 1), "attribute", 1, 3, "ppe", ["hat"])
    event.source_name = "camera-1"
    event.img_found = frame
    paths = adapter._save_images(str(tmp_path), event, False)
    assert tuple(map(bool, paths)) == saved
    assert len(list(tmp_path.rglob("*.owner"))) == 1
    assert adapter.get_runtime_stats()["preview_write_failures"] == int(fail_preview)
    assert adapter.get_runtime_stats()["frame_write_failures"] == int(not fail_preview)
