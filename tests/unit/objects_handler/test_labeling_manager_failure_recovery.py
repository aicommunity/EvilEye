"""A failed read, publish or mkdir must never acknowledge a journal batch."""

from datetime import datetime
import errno
import json
import os
from pathlib import Path
from threading import Event

import pytest

from evileye.objects_handler.labeling_manager import LabelingManager


@pytest.fixture
def journal(tmp_path):
    manager = LabelingManager(str(tmp_path), preload_data=False, max_pending=3)
    try:
        yield manager
    finally:
        manager.stop()


def _row(number, timestamp=None):
    return {"object_id": number, "timestamp": timestamp or datetime.now().isoformat(),
            "source_id": 2}


def _full(*args, **kwargs):
    raise OSError(errno.ENOSPC, "disk full")


def _rows(file):
    return json.loads(file.read_text(encoding="utf-8"))["objects"]


def test_start_without_space_and_recover_with_bounded_queue(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(os, "makedirs", _full)
        manager = LabelingManager(str(tmp_path), max_pending=2)
        assert manager.get_runtime_stats()["degraded"]
        assert manager.add_object_found(_row(1))
        assert manager.add_object_found(_row(2))
        assert not manager.add_object_found(_row(3))
        assert not manager.flush_buffers()
        assert manager.get_runtime_stats()["pending_found"] == 2
        assert manager.get_runtime_stats()["rejected"] == 1
    assert manager.stop()
    assert [r["object_id"] for r in _rows(Path(manager.found_labels_file))] == [1, 2]


def test_timeout_and_corruption_are_not_empty_journals(journal, monkeypatch):
    file = Path(journal.found_labels_file)
    journal.add_object_found(_row(1))
    assert journal.flush_buffers()
    initial = file.read_bytes()
    journal.add_object_found(_row(2))
    read = journal._load_json_internal
    release = Event()
    load = json.load

    def blocked(stream):
        release.wait(5)
        return load(stream)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(json, "load", blocked)
            patch.setattr(journal, "_load_json", lambda p: read(p, timeout=0.05))
            assert not journal.flush_buffers()
            assert file.read_bytes() == initial
            assert journal.get_runtime_stats()["pending_found"] == 1
    finally:
        release.set()
    for broken in (b"{", b'{"objects": {}}', b'{"metadata": {}}'):
        file.write_bytes(broken)
        assert not journal.flush_buffers()
        assert file.read_bytes() == broken
    file.write_bytes(initial)
    assert journal.flush_buffers()
    assert [r["object_id"] for r in _rows(file)] == [1, 2]


def test_partial_midnight_flush_retries_only_uncommitted_day(journal, tmp_path, monkeypatch):
    one = _row(1, "2026-03-20T23:59:59")
    two = _row(2, "2026-03-21T00:00:00")
    journal.add_object_found(one)
    journal.add_object_found(two)
    original = os.makedirs

    def partial(path, *args, **kwargs):
        if "2026-03-21" in str(path):
            _full()
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "makedirs", partial)
        assert not journal.flush_buffers()
        assert journal.found_buffer == [two]
    journal.add_object_found(one)
    assert journal.flush_buffers()
    for day, expected in (("2026-03-20", one), ("2026-03-21", two)):
        assert _rows(tmp_path / "Detections" / day / "Metadata" / "objects_found.json") == [expected]


def test_retry_if_publish_response_lost_does_not_duplicate(journal, monkeypatch):
    file = Path(journal.found_labels_file)
    first, second = _row(1), _row(2)
    journal.add_object_found(first)
    replace = os.replace

    def lost_response(src, dst):
        replace(src, dst)
        journal.add_object_found(second)
        _full()

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", lost_response)
        assert not journal.flush_buffers()
        assert _rows(file) == [first]
        assert journal.found_buffer == [first, second]
    assert journal.flush_buffers()
    assert _rows(file) == [first, second]
    assert not list(file.parent.glob("*.tmp"))
