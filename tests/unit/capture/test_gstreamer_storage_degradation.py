import errno
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from evileye.capture import gstreamer_capture_frames as frames
from evileye.capture import gstreamer_capture_pipeline as pipeline
from evileye.capture import gstreamer_capture_recording as recording
from evileye.capture.video_capture_base import CaptureDeviceType
from evileye.video_recorder.continuous_recorder_gst import _ArchiveMount
from evileye.video_recorder.recording_params import RecordingParams


class Capture(pipeline.GStreamerCapturePipelineMixin, recording.GStreamerCaptureRecordingMixin):
    pass


@pytest.fixture()
def capture(tmp_path, monkeypatch):
    cap = Capture()
    cap.recording_params = SimpleNamespace(enabled=True, continuous_recording_enabled=True,
                                           out_dir=str(tmp_path / "mount" / "data"))
    cap.params = {"record": {"required_mount": str(tmp_path / "mount")}}
    cap.logger = Mock()
    cap.source_type = CaptureDeviceType.IpCamera
    cap.source_names = ["sample"]
    cap.source_address = "rtsp://localhost"
    cap.source_ids = [0]
    cap.source_fps = 25
    cap.username, cap.password = None, None
    cap.bus = Mock()
    cap.pipeline = cap.appsink = None
    cap.pipeline_lock = threading.Lock()
    cap._reconnect_teardown_still_running = Mock(return_value=False)
    cap._connect_appsink_callback = Mock()
    cap._set_gst_state_null_bounded = Mock()
    cap._gst_continuous_recorder = Mock(_refs=None)
    cap.clock = 100.0
    cap.storage = {"free_bytes": 512 * 1024**2, "writable": True, "inodes_free": 1}
    cap.probe = Mock(return_value=cap.storage)
    monkeypatch.setattr(recording, "volume_status", cap.probe)
    monkeypatch.setattr(recording, "time", SimpleNamespace(monotonic=lambda: cap.clock))
    gst = SimpleNamespace(MessageType=SimpleNamespace(ERROR=1, EOS=2),
                          ResourceError=SimpleNamespace(NO_SPACE_LEFT=14))
    monkeypatch.setattr(pipeline, "Gst", gst)
    monkeypatch.setattr(recording, "Gst", gst)
    return cap


@pytest.mark.parametrize("shortage", [{"free_bytes": 0}, {"inodes_free": 0}, {"writable": False}])
def test_preflight_leaves_capture_and_requested_flags_intact(capture, shortage, tmp_path):
    capture.storage.update(shortage)
    recording.prepare_recording(capture)
    capture.probe.assert_called_once_with(tmp_path / "mount" / "data", str(tmp_path / "mount"))
    assert capture.recording_params.enabled and capture.recording_params.continuous_recording_enabled
    assert all("recording_queue" not in candidate for candidate in capture._build_pipeline_candidates())
    assert all("appsink" in candidate for candidate in capture._build_pipeline_candidates())
    assert not recording.needs_recording_rebuild(capture, live=True)
    capture.clock += 60
    assert not recording.needs_recording_rebuild(capture, live=True)
    assert capture.logger.warning.call_count == 1


def test_recovery_rechecks_mount_after_teardown_and_backs_off(capture):
    capture.probe.side_effect = OSError("wrong mount")
    recording.prepare_recording(capture)
    capture.clock += 60
    assert not recording.needs_recording_rebuild(capture, live=True)
    capture.probe.side_effect = None
    capture.clock += 60
    capture.storage["free_bytes"] = 100 * 1024**2
    assert not recording.needs_recording_rebuild(capture, live=True)
    capture.clock += 60
    capture.storage["free_bytes"] = 128 * 1024**2
    assert not recording.needs_recording_rebuild(capture, live=False)
    assert recording.needs_recording_rebuild(capture, live=True)
    capture.storage["free_bytes"] = 0
    recording.prepare_recording(capture)
    assert not recording.recording_enabled(capture)
    capture.storage["free_bytes"] = 128 * 1024**2
    capture.clock += 60
    recording.prepare_recording(capture)
    assert all("recording_queue" in candidate for candidate in capture._build_pipeline_candidates())
    for delay in (120, 240, 480, 960, 1920, 3600, 3600):
        recording.suspend_recording(capture)
        assert capture._recording_retry_at == capture.clock + delay
        capture.clock += delay
        recording.prepare_recording(capture)
        assert recording.recording_enabled(capture)


def test_recording_options_keep_mount_through_overrides(tmp_path):
    root = str(tmp_path / "mount")
    cfg = {"out_dir": str(tmp_path / "mount/data"), "required_mount": root}
    for data in (cfg, {"record": cfg}):
        params = RecordingParams.from_config(data)
        assert params.required_mount == root
        assert params.merge_overrides({"segment_length_sec": 60}).required_mount == root


def test_mount_check_stops_writing_even_without_a_gst_error(capture):
    pin = Mock()
    pin.current.side_effect = [True, False]
    capture._gst_continuous_recorder._archive_mount = pin
    assert not recording.needs_recording_rebuild(capture, live=True)
    capture.clock += 1
    assert not recording.needs_recording_rebuild(capture, live=True)
    assert pin.current.call_count == 1
    capture.clock += 1
    assert recording.needs_recording_rebuild(capture, live=True)
    assert not recording.recording_enabled(capture)
    assert not recording.needs_recording_rebuild(capture, live=True)
    assert capture.recording_params.enabled


@pytest.mark.skipif(sys.platform != "linux", reason="Linux /proc/self/fd semantics")
def test_mount_pin_survives_path_replacement(tmp_path, monkeypatch):
    mount = tmp_path / "mount"
    original = tmp_path / "original"
    mount.mkdir()
    monkeypatch.setattr(Path, "is_mount", lambda path: path == mount)
    pin = _ArchiveMount(str(mount), mount / "archive")
    assert pin.current()
    mount.rename(original)
    mount.mkdir()
    assert not pin.current()
    pin.root.mkdir()
    assert (original / "archive").is_dir()
    assert not (mount / "archive").exists()


@pytest.mark.parametrize("error, debug", [
    (OSError(errno.ENOSPC, "disk"), ""),
    ("No space left on device", ""),
    (SimpleNamespace(domain="gst-resource-error-quark", code=14), ""),
    ("Could not write to resource", "GstFileSink"),
])
def test_bus_posts_one_rebuild_request_without_teardown(capture, error, debug):
    msg = SimpleNamespace(type=1, parse_error=lambda: (error, debug))
    capture._on_bus_message(object(), msg)
    assert recording.recording_enabled(capture)
    capture._on_bus_message(capture.bus, msg)
    capture._on_bus_message(capture.bus, msg)
    assert not recording.recording_enabled(capture)
    assert recording.needs_recording_rebuild(capture, live=True)
    assert not recording.needs_recording_rebuild(capture, live=True)
    capture._set_gst_state_null_bounded.assert_not_called()
    capture.logger.warning.assert_called_once()
    capture.logger.error.assert_not_called()


def test_unrelated_errors_and_disabled_recording(capture):
    assert not recording.recording_storage_error(capture, "Internal data stream error", "udpsrc")
    assert not recording.recording_storage_error(capture, "Permission denied", "rtspsrc")
    capture.recording_params.enabled = False
    recording.prepare_recording(capture)
    assert not recording.recording_storage_error(capture, "ENOSPC", "GstFileSink")
    assert not recording.needs_recording_rebuild(capture, live=True)
    capture.probe.assert_not_called()


@pytest.mark.parametrize("during", ["start", "link"])
def test_failed_recording_setup_retries_all_codecs_without_tee(capture, during):
    recorder = capture._gst_continuous_recorder
    method = recorder.start if during == "start" else recorder.start_with_pipeline
    method.side_effect = OSError(errno.ENOSPC, "no space")
    capture.bus = None
    pipeline.Gst.parse_launch = Mock(side_effect=[Mock(), Mock(), Mock()])
    capture._set_pipeline_playing = Mock(side_effect=[RuntimeError("first codec unavailable"), None])
    capture._init_pipeline()
    candidates = [call.args[0] for call in pipeline.Gst.parse_launch.call_args_list]
    assert len(candidates) == 3
    assert "recording_queue" in candidates[0]
    assert all("recording_queue" not in candidate for candidate in candidates[1:])
    assert "rtph264depay" in candidates[1] and "rtph265depay" in candidates[2]
    assert capture.recording_params.enabled
    assert not recorder.is_running


def test_storage_failure_at_playing_is_identified_before_bus_loop(capture):
    capture.bus.pop_filtered.return_value.parse_error.return_value = ("ENOSPC", "")
    with pytest.raises(recording._RecordingFilesystemError):
        recording.raise_on_recording_start_failure(capture)


def test_splitmux_failure_at_end_of_file_never_replays_source(capture):
    capture.source_type = CaptureDeviceType.VideoFile
    capture.loop_play = capture.finished = False
    capture.video_duration = 12000.0
    capture._recording_next_file_ns = 12000 * 10**6
    capture.run_flag = capture.is_working = capture.is_inited = True
    capture._reconnecting = False
    capture.stop_event = threading.Event()
    capture.pipeline = Mock()
    recording.suspend_recording(capture, rebuild=True)
    frames.GStreamerCaptureFramesMixin._grab_frames(capture)
    assert capture.finished and not capture.is_working
    assert not capture.pipeline.mock_calls


@pytest.mark.parametrize("seek_ok", [False, True])
def test_file_resume_uses_stream_time_and_suppresses_duplicate_frames(capture, monkeypatch, seek_ok):
    gst = SimpleNamespace(Format=SimpleNamespace(TIME="time"), SeekFlags=SimpleNamespace(FLUSH=1, ACCURATE=2),
                          SECOND=10**9, CLOCK_TIME_NONE=2**64 - 1, State=SimpleNamespace(PAUSED="paused"),
                          StateChangeReturn=SimpleNamespace(SUCCESS="success", ASYNC="async"))
    monkeypatch.setattr(pipeline, "Gst", gst)
    monkeypatch.setattr(frames, "Gst", gst)
    sample = Mock()
    sample.get_segment.return_value.to_stream_time.side_effect = lambda _fmt, pts: pts - 200
    accept = frames.GStreamerCaptureFramesMixin._file_sample_after_restart
    assert accept(capture, sample, SimpleNamespace(pts=1200, duration=100))
    capture._recording_resume_ns = capture._recording_next_file_ns
    capture.pipeline = Mock()
    capture.pipeline.set_state.return_value = "success"
    capture.pipeline.seek_simple.return_value = seek_ok
    capture._resume_file_before_play()
    capture.pipeline.set_state.assert_called_once_with("paused")
    capture.pipeline.seek_simple.assert_called_once_with("time", 3, 1100)
    assert not accept(capture, sample, SimpleNamespace(pts=1200, duration=100))
    assert accept(capture, sample, SimpleNamespace(pts=1300, duration=100))
    assert capture._recording_skip_before is None
