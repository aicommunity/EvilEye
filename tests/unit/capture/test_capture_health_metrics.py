from datetime import datetime, timedelta

import numpy as np
import pytest

from evileye.capture.video_capture_base import VideoCaptureBase


class _CaptureForHealth(VideoCaptureBase):
    def default(self):
        pass

    def init_impl(self, **kwargs):
        return True

    def release_impl(self):
        pass

    def reset_impl(self):
        pass

    def get_params_impl(self):
        return {}

    def get_frames_impl(self):
        return []

    def _grab_frames(self):
        pass

    def _retrieve_frames(self):
        pass



@pytest.mark.parametrize("split", [False, True])
def test_first_sample_after_async_init_rearms_disconnect_events(monkeypatch, split):
    from threading import Lock
    from types import SimpleNamespace
    from unittest.mock import Mock
    from evileye.capture import gstreamer_capture_frames as gst_frames
    from evileye.capture.video_capture_base import CaptureDeviceType

    class LiveSource(gst_frames.GStreamerCaptureFramesMixin, _CaptureForHealth):
        pass

    monkeypatch.setattr(gst_frames, "Gst", SimpleNamespace(FlowReturn=SimpleNamespace(OK=1, ERROR=-1)))
    s = LiveSource()
    s.source_type = CaptureDeviceType.IpCamera
    s.source_names = ["Cam4", "Cam5"] if split else ["Cam1"]
    s.source_ids = [0, 1] if split else [0]
    s.split_stream, s.src_coords, s.num_split = split, [[0, 0, 2, 2]], 2
    s._init_time, s.source_fps, s._udp_error_count = 1, 10, 0
    s._callback_count = s._callback_last_log = s.frame_id_counter = 0
    s._pipeline_generation = s._appsink_generation = 1
    s.frame_lock = Lock()
    s.subscribers = []
    s.appsink = Mock()
    s._extract_frame_data = Mock(return_value=(np.zeros((2, 2, 3), dtype=np.uint8), 2, 2, None))
    s._handle_split_stream = Mock(return_value=[Mock(), Mock()])
    s._store_frame = Mock()
    s._record_perf_metrics = Mock()
    s.run_flag = True
    s._reconnecting = False
    s.params = {"reconnect": {"max_attempts": 2, "min_first_backoff_sec": 0}}
    s.stop_event = Mock()
    s.stop_event.wait.return_value = s.stop_event.is_set.return_value = False
    s._begin_reconnect_release = Mock()
    s._noframes_restart_last_ts = 0

    def negotiate():
        s.appsink = Mock()
        s._pipeline_generation += 1
        s._appsink_generation = s._pipeline_generation
        s.is_inited = s.is_working = True
        return True

    s.init = negotiate
    for i in (1, 2):
        s.is_working = False
        s._note_capture_down()
        s._note_capture_down()
        assert [x[2] for x in s.get_disconnects_info()] == [False]
        old = s.appsink
        assert s._on_new_sample(old) == 1
        assert not s.is_working
        assert not s.get_reconnects_info()
        last_success = s._noframes_restart_last_ts
        s._reconnect_loop()
        assert s.is_inited and s.is_working
        assert s._noframes_restart_last_ts == last_success
        assert s._on_new_sample(old) == 1
        assert s.get_capture_health()["capture_down_since"] is not None
        assert not s.get_reconnects_info()
        assert s._on_new_sample(s.appsink) == 1
        assert s._on_new_sample(s.appsink) == 1
        health = s.get_capture_health()
        assert s._noframes_restart_last_ts > 0
        assert health["capture_down_since"] is None
        assert health["disconnect_count"] == health["reconnect_count"] == i
        assert [x[2] for x in s.get_reconnects_info()] == [True]


def test_idle_notify_worker_wakes_on_stop_and_drains_queue():
    from queue import Queue
    from threading import Event
    from evileye.capture.gstreamer_capture_diagnostics import GStreamerCaptureDiagnosticsMixin

    waiting = Event()
    received = []

    class ObservedQueue(Queue):
        def get(self, block=True, timeout=None):
            waiting.set()
            item = super().get(block, timeout)
            received.append(item)
            return item

    source = GStreamerCaptureDiagnosticsMixin()
    source._notify_thread = None
    source._notify_queue = ObservedQueue(maxsize=3)
    source._notify_stop = Event()
    source._start_notify_worker()
    worker = source._notify_thread
    assert waiting.wait(2)
    source._stop_notify_worker()
    assert received == [None]
    assert not worker.is_alive()
    assert source._notify_queue.unfinished_tasks == 0


def test_capture_health_counters_persist_after_event_queues_are_drained():
    capture = _CaptureForHealth()
    start = datetime(2026, 10, 10, 12, 0, 0)
    capture._record_disconnect(start)
    capture._record_reconnect(start + timedelta(seconds=4))

    assert len(capture.get_disconnects_info()) == 1
    assert len(capture.get_reconnects_info()) == 1
    assert len(capture.get_disconnects_info()) == 0
    assert len(capture.get_reconnects_info()) == 0

    health = capture.get_capture_health()
    assert health["disconnect_count"] == 1
    assert health["reconnect_count"] == 1
    assert health["last_transition"] == {
        "kind": "reconnect",
        "timestamp": "2026-10-10T12:00:04",
    }


def test_capture_frame_carries_connection_generation():
    capture = _CaptureForHealth()
    capture._reconnect_count = 3

    frame = capture._create_capture_image(
        image=np.zeros((2, 2, 3), dtype=np.uint8),
        frame_id=7,
        timestamp=123.0,
        source_id=4,
    )

    assert frame.connection_generation == 3


def test_process_capture_ipc_preserves_connection_generation():
    import multiprocessing as mp
    import queue

    from evileye.capture.mp_worker_capture import MpWorkerCapture
    from evileye.core.frame import Frame

    worker = MpWorkerCapture(
        queue.Queue(), queue.Queue(), stop_event=mp.get_context("spawn").Event()
    )
    capture = _CaptureForHealth()
    capture._frame_transport = worker._frame_transport
    frame = Frame()
    frame.image = np.zeros((2, 2, 3), dtype=np.uint8)
    frame.frame_id = 8
    frame.connection_generation = 4

    packed = worker._pack_frame_for_ipc(frame)
    try:
        unpacked = capture._unpack_capture_payload(packed)
        assert unpacked.connection_generation == 4
        assert unpacked.frame_id == 8
    finally:
        worker._frame_transport.release_frame(packed["frame_handle"])
        worker._frame_transport.release_all_owned()
