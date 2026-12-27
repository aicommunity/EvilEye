"""Warm-up belongs to the readiness handshake and must not emit a fake detection."""
from unittest.mock import MagicMock

import pytest

from evileye.core.plugins import ModuleRuntimeContext
from evileye.object_detector.object_detection_yolo import ObjectDetectorYolo
from evileye.object_detector.yolo_runtime import YoloRuntime
from evileye.object_tracker.object_tracking_botsort import ObjectTrackingBotsort
from evileye.object_tracker.trackers import onnx_encoder


@pytest.mark.parametrize("enabled, warm, calls", [(True, True, 1), (False, True, 0), (True, False, 0)])
def test_yolo_ready_without_publishing_a_frame(monkeypatch, enabled, warm, calls):
    detector = ObjectDetectorYolo()
    runtime = YoloRuntime()
    model = MagicMock()
    model.names = {0: "person"}
    runtime.model = model
    monkeypatch.setattr(detector, "_create_plugin_runtime", lambda: runtime)
    state = detector.create_state(
        {"enabled": enabled, "warmup_on_start": warm, "inference_size": 96, "classes": [0]},
        ModuleRuntimeContext("ObjectDetectorYolo", "process", (1,)),
    )
    assert state["frame_counts"] == {}
    assert model.predict.call_count == calls
    if calls:
        call = model.predict.call_args
        assert call.args[0][0].shape == (96, 96, 3)
        assert not call.kwargs["save"] and not call.kwargs["show"]


@pytest.mark.parametrize("reid, warm, calls", [(True, True, 1), (False, True, 0), (True, False, 0)])
def test_reid_warmed_once_per_worker_before_track_creation(monkeypatch, reid, warm, calls):
    factory = MagicMock()
    monkeypatch.setattr(onnx_encoder, "OnnxEncoder", factory)
    module = ObjectTrackingBotsort()
    state = module.create_state(
        {"warmup_on_start": warm, "botsort_cfg": {"with_reid": reid}},
        ModuleRuntimeContext("ObjectTrackingBotsort", "process", (1, 2)),
    )
    assert not state["trackers"] and not state["last_frame_ids"]
    assert factory.call_count == factory.return_value.warmup.call_count == calls
    if calls:
        assert module._ensure_plugin_encoders(state) is state["encoders"]
        assert factory.call_count == 1


def test_partial_download_never_becomes_a_model(monkeypatch, tmp_path):
    response = MagicMock()
    response.__enter__.return_value = response
    response.headers = {"content-length": "12"}
    response.iter_content.return_value = [b"half"]
    get = MagicMock(return_value=response)
    monkeypatch.setattr(onnx_encoder.requests, "get", get)
    path = tmp_path / "model.onnx"
    with pytest.raises(OSError, match="Incomplete"):
        onnx_encoder._ensure_model(path)
    assert not path.exists() and not list(tmp_path.glob("*.part"))
    response.iter_content.return_value = [b"twelve bytes"]
    onnx_encoder._ensure_model(path)
    onnx_encoder._ensure_model(path)
    assert path.read_bytes() == b"twelve bytes" and get.call_count == 2
