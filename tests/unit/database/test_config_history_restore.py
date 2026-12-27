"""History input formats, on-disk conflict handling and backup integrity."""

import json
from unittest.mock import Mock

import pytest

from evileye.database import config_restore
from evileye.database.config_history_manager import ConfigHistoryManager


def _manager(payload):
    db = Mock()
    db.is_connected.return_value = True
    db.query.return_value = [(7, 4, 1, None, None, False, payload)]
    return ConfigHistoryManager(db)


@pytest.mark.parametrize("legacy", [True, False])
def test_restore_reopen_unique_backups_and_revisions(tmp_path, legacy):
    config = {"pipeline": {"sources": [{"camera": "Двор"}]}}
    manager = _manager(json.dumps(config) if legacy else config)
    target = tmp_path / "test.json"
    initial = b'{"a": 1}\n'
    target.write_bytes(initial)
    current, revision = config_restore.read_snapshot(target)
    assert current == {"a": 1}
    result = manager.restore_configuration(7, str(target), expected_revision=revision)
    assert result["success"]
    assert config_restore.read_snapshot(target) == (config, result["revision"])
    assert (tmp_path / result["backup_path"]).read_bytes() == initial
    assert not manager.restore_configuration(7, str(target), expected_revision=revision)["success"]
    second = manager.restore_configuration(7, str(target))
    assert second["success"] and second["backup_path"] != result["backup_path"]
    assert config_restore.read_snapshot(tmp_path / second["backup_path"])[0] == config
    assert not list(tmp_path.glob("*.tmp.*"))


@pytest.mark.parametrize("bad", [None, [], "bad", "null", {}, {"pipeline": []},
                                  {"pipeline": {"sources": [1]}}, {"v": float("nan")}])
def test_malformed_history_rejected_without_touching_target(tmp_path, bad):
    manager = _manager(bad)
    path = tmp_path / "target.json"
    path.write_bytes(b"untouched")
    assert not manager.restore_configuration(7, str(path))["success"]
    assert path.read_bytes() == b"untouched"
    assert list(tmp_path.glob("target.*")) == [path]


def test_new_destination_or_source_modified_during_preview(tmp_path):
    target = tmp_path / "new.json"
    manager = _manager({"sources": [{}]})
    _, revision = config_restore.read_snapshot(target)
    assert not manager.restore_configuration(7, str(target), expected_configuration={"sources": []})["success"]
    assert not target.exists()
    target.write_text('{"new": 1}')
    assert not manager.restore_configuration(7, str(target), expected_revision=revision)["success"]
    assert target.read_text() == '{"new": 1}'


def test_damaged_row_does_not_hide_the_rest_of_the_journal():
    manager = _manager("invalid")
    manager.db_controller.query.return_value.append((8, 4, 2, None, None, False, {"sources": []}))
    assert [row["configuration_info"] for row in manager.get_config_history()] == [None, {"sources": []}]


@pytest.mark.parametrize("stage", ["fsync", "replace"])
def test_write_and_replace_failure_keep_original(tmp_path, monkeypatch, stage):
    target = tmp_path / "config.json"
    target.write_bytes(b"keep")
    with monkeypatch.context() as m:
        m.setattr(config_restore.os, stage, Mock(side_effect=OSError("disk failure")))
        result = _manager({"sources": [{}]}).restore_configuration(7, str(target))
    assert result["success"] is False
    assert target.read_bytes() == b"keep"
    assert not list(tmp_path.glob("*.tmp.*"))


def test_writer_changes_file_during_backup(tmp_path, monkeypatch):
    target = tmp_path / "config.json"
    target.write_bytes(b"old")
    write = config_restore._write_copy

    def competing_writer(path, data, kind):
        copy = write(path, data, kind)
        if kind == "backup":
            path.write_bytes(b"other writer")
        return copy

    monkeypatch.setattr(config_restore, "_write_copy", competing_writer)
    assert not _manager({"sources": [{}]}).restore_configuration(7, str(target))["success"]
    assert target.read_bytes() == b"other writer"
    assert not list(tmp_path.glob("*.tmp.*"))
