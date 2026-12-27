from types import SimpleNamespace

import pytest

import evileye.capture.gstreamer_capture_pipeline as pipeline_module
from evileye.capture.gstreamer_capture_pipeline import GStreamerCapturePipelineMixin


def test_rtsp_tcp_is_per_source_and_survives_candidate_rebuild(monkeypatch):
    from evileye.capture.video_capture_base import CaptureDeviceType, VideoCaptureBase
    from evileye.capture.video_capture_gstreamer import VideoCaptureGStreamer

    monkeypatch.setattr(VideoCaptureBase, "set_params_impl", lambda self: None)
    monkeypatch.setattr(VideoCaptureBase, "get_params_impl", lambda self: {})
    capture = SimpleNamespace(
        params={"rtsp_transport": "tcp"}, source_type=CaptureDeviceType.IpCamera,
        source_address="rtsp://localhost/test", username="", password="",
        recording_params=SimpleNamespace(enabled=False), gstreamer_available=True,
        loop_play=False, split_stream=False, num_split=0, src_coords=[],
    )
    instance = VideoCaptureGStreamer.__new__(VideoCaptureGStreamer)
    instance.__dict__.update(vars(capture))
    for _ in range(2):
        instance.set_params_impl()
        assert instance.get_params_impl()["rtsp_transport"] == "tcp"
        assert all("protocols=tcp " in s for s in instance._build_pipeline_candidates())
    instance.params = {}
    instance.set_params_impl()
    assert all("protocols=udp+tcp " in s for s in instance._build_pipeline_candidates())
    instance.params = {"rtsp_transport": "invalid"}
    with pytest.raises(ValueError):
        instance.set_params_impl()


@pytest.mark.parametrize("initial,other", [("h265", "h264"), ("h264", "h265")])
def test_rtsp_async_link_failure_retries_other_codec_until_first_sample(initial, other):
    from threading import RLock
    from unittest.mock import Mock

    from evileye.capture.video_capture_base import CaptureDeviceType
    from evileye.capture.video_capture_gstreamer import VideoCaptureGStreamer

    capture = VideoCaptureGStreamer.__new__(VideoCaptureGStreamer)
    capture.source_type = CaptureDeviceType.IpCamera
    capture.source_address = "rtsp://localhost/test"
    capture.username = capture.password = "test" if initial == "h265" else ""
    capture.source_names = ["test"]
    capture.recording_params = SimpleNamespace(enabled=False)
    capture.logger = Mock()
    capture.conn_mutex = RLock()
    capture.bus = object()
    capture._rtsp_protocol = "tcp"
    capture._pending_rtsp_codec = initial
    failure = "streaming stopped, reason not-linked (-1)"
    assert f"rtp{initial}depay" in capture._build_pipeline_candidates()[0]
    assert not capture._retry_other_rtsp_codec(object(), failure)
    assert not capture._retry_other_rtsp_codec(capture.bus, "UDP timeout")
    assert capture._retry_other_rtsp_codec(capture.bus, failure)
    assert not capture._retry_other_rtsp_codec(capture.bus, failure)
    candidates = capture._build_pipeline_candidates()
    assert f"rtp{other}depay" in candidates[0]
    assert all("protocols=tcp " in s for s in candidates)
    capture._pending_rtsp_codec = other
    assert capture._note_capture_up()
    assert not capture._retry_other_rtsp_codec(capture.bus, failure)
    assert f"rtp{other}depay" in capture._build_pipeline_candidates()[0]


class _Pipeline:
    def __init__(self, set_state_result, get_state_result=None):
        self.set_state_result = set_state_result
        self.get_state_result = get_state_result
        self.get_state_timeouts = []

    def set_state(self, state):
        assert state == "playing"
        return self.set_state_result

    def get_state(self, timeout):
        self.get_state_timeouts.append(timeout)
        return self.get_state_result


@pytest.fixture
def fake_gst(monkeypatch):
    state_change = SimpleNamespace(FAILURE="failure", ASYNC="async", SUCCESS="success")
    gst = SimpleNamespace(
        State=SimpleNamespace(PLAYING="playing"),
        StateChangeReturn=state_change,
        SECOND=1_000_000_000,
    )
    monkeypatch.setattr(pipeline_module, "Gst", gst)
    return gst


def _capture(pipeline):
    return SimpleNamespace(pipeline=pipeline)


def test_live_pipeline_start_does_not_block_on_rtsp_state(fake_gst):
    pipeline = _Pipeline(fake_gst.StateChangeReturn.ASYNC)

    GStreamerCapturePipelineMixin._set_pipeline_playing(
        _capture(pipeline), wait_for_async=False
    )

    assert pipeline.get_state_timeouts == []


def test_finite_pipeline_state_wait_has_a_ten_second_bound(fake_gst):
    pipeline = _Pipeline(
        fake_gst.StateChangeReturn.ASYNC,
        (fake_gst.StateChangeReturn.SUCCESS, "playing", "void-pending"),
    )

    GStreamerCapturePipelineMixin._set_pipeline_playing(
        _capture(pipeline), wait_for_async=True
    )

    assert pipeline.get_state_timeouts == [10 * fake_gst.SECOND]


def test_finite_pipeline_start_timeout_is_reported(fake_gst):
    pipeline = _Pipeline(
        fake_gst.StateChangeReturn.ASYNC,
        (fake_gst.StateChangeReturn.ASYNC, "paused", "playing"),
    )

    with pytest.raises(TimeoutError, match="exceeded 10 seconds"):
        GStreamerCapturePipelineMixin._set_pipeline_playing(
            _capture(pipeline), wait_for_async=True
        )


def test_pipeline_state_failure_is_reported_without_wait(fake_gst):
    pipeline = _Pipeline(fake_gst.StateChangeReturn.FAILURE)

    with pytest.raises(RuntimeError, match="Failed to start"):
        GStreamerCapturePipelineMixin._set_pipeline_playing(
            _capture(pipeline), wait_for_async=False
        )

    assert pipeline.get_state_timeouts == []


def test_rtsp_uses_direct_gio_proxy_resolver_by_default(monkeypatch):
    import evileye.capture.video_capture_gstreamer as capture_module

    monkeypatch.delenv("GIO_USE_PROXY_RESOLVER", raising=False)
    capture_module._configure_direct_rtsp_proxy_resolver()

    assert __import__("os").environ["GIO_USE_PROXY_RESOLVER"] == "dummy"


def test_rtsp_preserves_an_explicit_gio_proxy_resolver(monkeypatch):
    import evileye.capture.video_capture_gstreamer as capture_module

    monkeypatch.setenv("GIO_USE_PROXY_RESOLVER", "custom")
    capture_module._configure_direct_rtsp_proxy_resolver()

    assert __import__("os").environ["GIO_USE_PROXY_RESOLVER"] == "custom"
