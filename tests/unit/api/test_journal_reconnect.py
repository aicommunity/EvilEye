from types import SimpleNamespace
from unittest.mock import Mock

from evileye.api.core import journal_service as js
from evileye.api.core.runtime_metrics import render_prometheus


def test_reconnect_after_pg_outage_and_config_change(monkeypatch):
    controllers = [Mock() for _ in range(3)]
    controllers[0].is_connected.return_value = False
    factory = Mock(side_effect=controllers)
    monkeypatch.setattr(js, "DatabaseControllerPg", factory)
    monkeypatch.setattr(js, "_db_controller_cache", None)
    monkeypatch.setattr(js, "_db_retry_at", 0)
    monkeypatch.setattr(js, "_db_probe_at", 0)
    monkeypatch.setattr(js, "_db_key", None)
    monkeypatch.setattr(js, "_runtime_params", dict)
    monkeypatch.setattr(js, "_current_config_path", lambda: "test")
    monkeypatch.setattr(js, "_database_config", lambda: {"database_name": "example"})
    clock = [100.0]
    monkeypatch.setattr(js, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    assert js._db_controller() is None
    clock[0] += 4.9
    assert js._db_controller() is None and factory.call_count == 1
    clock[0] += 0.2
    assert js._db_controller() is controllers[1]
    assert js._db_controller() is controllers[1]
    factory.assert_called_with({}, controller_type="Journal")
    monkeypatch.setattr(js, "_database_config", lambda: {"database_name": "second"})
    assert js._db_controller() is controllers[2]
    controllers[1].disconnect.assert_called_once()
    controllers[2].query_once.side_effect = ConnectionError()
    factory.side_effect = [controllers[1]]
    clock[0] += 6
    assert js._db_controller() is controllers[1]
    controllers[2].disconnect.assert_called_once()


def test_reader_accepts_plain_site_credentials(monkeypatch):
    controller = js.DatabaseControllerPg({}, controller_type="Journal")
    controller.set_params(host_name="localhost", port=5432, database_name="test", user_name="reader", password="")
    monkeypatch.setattr(controller, "_create_db", Mock(side_effect=AssertionError))
    controller.init()
    assert controller.query_thread is None and not controller.create_new_project


def test_metrics_from_real_component_shape():
    metrics = render_prometheus({"components": {
        "pipeline": {"module_instances": {"input": {"input_queue_dropped": 7}}},
        "storage": {"degraded": False, "reserve_percent": 10, "cameras": {"Cam4": {"last_closed": 42}}},
    }, "degraded": True})
    assert 'evileye_module_input_queue_dropped_total{module="input"} 7' in metrics
    assert 'evileye_storage_last_closed{camera="Cam4"} 42' in metrics
    assert 'evileye_storage_reserve_percent{type="archive"} 10' in metrics
    assert 'evileye_degraded 1' in metrics
