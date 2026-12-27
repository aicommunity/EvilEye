"""Exercise the actual Qt model, dialogs and restore result in offscreen mode."""

import json
from unittest.mock import Mock, call

import pytest

from evileye.database.config_history_manager import ConfigHistoryManager


@pytest.fixture
def history_window(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    widgets = pytest.importorskip("PyQt6.QtWidgets")
    from evileye.visualization_modules.configurer import jobs_history_journal as module

    app = widgets.QApplication.instance() or widgets.QApplication([])
    window = module.JobsHistory()
    rows = {i: {"job_id": i, "configuration_info": {"pipeline": {"sources": [{"camera": i}]}}}
            for i in [3, 5, 9]}
    manager = Mock()
    manager.get_projects_list.return_value = []
    manager.get_config_by_job_id.side_effect = rows.get
    manager.get_config_history.return_value = list(rows.values())
    window.set_config_history_manager(manager)
    window.refresh_data()
    assert window.model.rowCount() == 3
    try:
        yield module, window, rows
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()


def test_compare_nonadjacent_rows_only(history_window, monkeypatch):
    from PyQt6.QtCore import QItemSelectionModel
    mod, window, rows = history_window
    manager = window.config_history_manager
    observed = []
    monkeypatch.setattr(mod.ConfigCompareDialog, "exec", lambda d: observed.append((d.config1, d.config2)))
    flags = QItemSelectionModel.SelectionFlag
    selection = window.table.selectionModel()
    for row in (2, 0):
        selection.select(window.model.index(row, 1), flags.Select | flags.Rows)
    assert window.compare_configs_button.isEnabled()
    assert not window.restore_config_button.isEnabled()
    window._on_compare_configs_clicked()
    assert manager.get_config_by_job_id.call_args_list == [call(3), call(9)]
    assert observed == [(rows[3]["configuration_info"], rows[9]["configuration_info"])]


def test_compare_export_is_written_before_success(history_window, monkeypatch, tmp_path):
    mod, window, _ = history_window
    target = tmp_path / "report.json"
    monkeypatch.setattr(mod.QFileDialog, "getSaveFileName", lambda *args: (str(target), ""))
    messages = []
    monkeypatch.setattr(mod.QMessageBox, "information", lambda *args: messages.append(target.exists()))
    monkeypatch.setattr(mod.QMessageBox, "warning", lambda *args: pytest.fail(str(args[-1])))
    dialog = mod.ConfigCompareDialog({"flag": True, "same": 2}, {"flag": 1, "same": 2}, parent=window)
    dialog._export_comparison()
    assert messages == [True]
    stats = json.loads(target.read_text(encoding="utf-8"))["statistics"]
    assert stats["total_differences"] == stats["modified"] == 1
    assert stats["identical"] == 1


@pytest.mark.parametrize("conflict", [True, False])
def test_restore_announces_only_a_verified_write(history_window, monkeypatch, tmp_path, conflict):
    mod, window, rows = history_window
    target = tmp_path / "test.json"
    target.write_text('{"before": true}')
    manager = window.config_history_manager
    service = ConfigHistoryManager(Mock())
    service.get_config_by_job_id = manager.get_config_by_job_id
    manager.restore_configuration.side_effect = service.restore_configuration
    info, error = Mock(), Mock()
    monkeypatch.setattr(mod.QFileDialog, "getSaveFileName", lambda *args: (str(target), ""))
    monkeypatch.setattr(mod.QMessageBox, "question", lambda *args: mod.QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(mod.QMessageBox, "information", info)
    monkeypatch.setattr(mod.QMessageBox, "critical", error)
    monkeypatch.setattr(mod.QMessageBox, "warning", error)

    def confirm(dialog):
        if conflict:
            target.write_text('{"edited": true}')
        dialog._restore_config()

    monkeypatch.setattr(mod.ConfigRestoreDialog, "exec", confirm)
    window.table.selectRow(2)
    window._on_restore_config_clicked()
    assert manager.restore_configuration.call_count == 1
    if conflict:
        error.assert_called_once()
        info.assert_not_called()
        assert json.loads(target.read_text()) == {"edited": True}
    else:
        info.assert_called_once()
        error.assert_not_called()
        assert json.loads(target.read_text()) == rows[9]["configuration_info"]
        assert len(list(tmp_path.glob("test.json.backup.*"))) == 1
