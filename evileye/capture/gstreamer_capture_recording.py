"""GStreamer continuous recording branch lifecycle."""

from __future__ import annotations

import errno
import time
from pathlib import Path

from evileye.core.stream_retention import volume_status

from .gstreamer_capture_common import Gst, GstContinuousRecorder, SourceMeta

_PROBE_INTERVAL = 60.0
_MIN_FREE_BYTES = 64 * 1024**2


class _RecordingFilesystemError(RuntimeError):
    """Raised when the configured recording destination is unavailable."""


def _requested(capture) -> bool:
    params = getattr(capture, "recording_params", None)
    return bool(params and params.enabled and params.continuous_recording_enabled)


def recording_enabled(capture) -> bool:
    return _requested(capture) and not getattr(capture, "_recording_disabled_due_to_fs", False)


def _storage_ready(capture) -> bool:
    root = Path(capture.recording_params.out_dir or "EvilEyeData")
    record = (getattr(capture, "params", None) or {}).get("record") or {}
    try:
        status = volume_status(root, getattr(capture.recording_params, "required_mount", None)
                               or record.get("required_mount"))
        # A higher recovery threshold avoids flapping near the working reserve.
        recovering = getattr(capture, "_recording_disabled_due_to_fs", False)
        floor = _MIN_FREE_BYTES * (2 if recovering else 1)
        return (status["writable"] and status["inodes_free"] != 0 and status["free_bytes"] >= floor
                and (not root.exists() or root.is_dir()))
    except OSError:
        return False


def suspend_recording(capture, *, rebuild: bool = False) -> None:
    """Keep requested parameters intact. Only the monitor may rebuild a live source."""
    if getattr(capture, "_recording_disabled_due_to_fs", False):
        return
    now = time.monotonic()
    previous = getattr(capture, "_recording_retry_started", None)
    rapid_failure = previous is not None and now - previous < 300
    delay = min(3600.0, capture._recording_retry_delay * 2) if rapid_failure else _PROBE_INTERVAL
    capture._recording_retry_delay = delay
    capture._recording_retry_at = now + delay
    capture._recording_disabled_due_to_fs = True
    capture._recording_rebuild_pending = rebuild
    capture.logger.warning(
        "Recording suspended for %s due to unavailable storage. Capture will continue without recording.",
        capture.source_names,
    )


def prepare_recording(capture) -> None:
    """Check only at construction or a bounded recovery poll, never per frame."""
    capture._recording_rebuild_pending = False
    if not _requested(capture):
        return
    disabled = getattr(capture, "_recording_disabled_due_to_fs", False)
    now = time.monotonic()
    if disabled and now < capture._recording_retry_at:
        return
    if not _storage_ready(capture):
        if disabled:
            capture._recording_retry_at = now + _PROBE_INTERVAL
        else:
            suspend_recording(capture)
    elif disabled:
        capture._recording_disabled_due_to_fs = False
        capture._recording_retry_started = now
        capture.logger.info("Storage available for %s. Retrying recording.", capture.source_names)


def needs_recording_rebuild(capture, *, live: bool) -> bool:
    """Request a single ordinary reconnect. Never splice a live tee or rewind a file on recovery."""
    if getattr(capture, "_recording_rebuild_pending", False):
        capture._recording_rebuild_pending = False
        return True
    if not getattr(capture, "_recording_disabled_due_to_fs", False):
        # An already open file can keep accepting writes on a detached mount.
        # Detect replacement even when no new fragment is due for many minutes.
        recorder = getattr(capture, "_gst_continuous_recorder", None)
        mount = getattr(recorder, "_archive_mount", None)
        if mount is not None and time.monotonic() >= getattr(capture, "_recording_mount_check_at", 0):
            capture._recording_mount_check_at = time.monotonic() + 2
            if not mount.current():
                suspend_recording(capture)
                return True
        return False
    if not live or not _requested(capture):
        return False
    now = time.monotonic()
    if now < capture._recording_retry_at:
        return False
    if _storage_ready(capture):
        return True  # prepare_recording rechecks after bounded teardown
    capture._recording_retry_at = now + _PROBE_INTERVAL
    return False


def recording_storage_error(capture, error, debug) -> bool:
    """Separate sink write failures from RTSP, decoder and unrelated source failures."""
    if not recording_enabled(capture):
        return False
    text = f"{error} {debug}".lower()
    if (getattr(error, "errno", None) in (errno.ENOSPC, getattr(errno, "EDQUOT", -1))
            or "enospc" in text or "no space left" in text or "disk quota exceeded" in text):
        return True
    if (Gst is not None and getattr(error, "domain", None) == "gst-resource-error-quark"
            and error.code == Gst.ResourceError.NO_SPACE_LEFT):
        return True
    sink = any(token in text for token in ("recording_splitmuxsink", "gstfilesink", "gst_file_sink"))
    return sink and (any(token in text for token in (
        "permission denied", "read-only file system", "could not write", "error while writing",
    )) or not _storage_ready(capture))


def raise_on_recording_start_failure(capture) -> None:
    """A synchronous state failure can precede the GLib main loop."""
    if not recording_enabled(capture):
        return
    bus = getattr(capture, "bus", None)
    if bus is not None and Gst is not None:
        message = bus.pop_filtered(Gst.MessageType.ERROR)
        if message is not None:
            err, debug = message.parse_error()
            if recording_storage_error(capture, err, debug):
                raise _RecordingFilesystemError("Recording sink unavailable during startup")
    if not _storage_ready(capture):
        raise _RecordingFilesystemError("Recording storage unavailable during startup")


class GStreamerCaptureRecordingMixin:
    def _setup_recording_branch(self) -> None:
        """Attach the shared recorder to the capture pipeline's recording queue."""
        params = self.recording_params
        if not recording_enabled(self):
            return

        recording_queue = self.pipeline.get_by_name("recording_queue")
        if recording_queue is None:
            raise RuntimeError(
                "Continuous recording is enabled but the pipeline has no recording_queue"
            )

        source_name = self.source_names[0] if self.source_names else "source"
        source = SourceMeta(
            source_name=source_name,
            source_address=self.source_address,
            source_type=str(self.source_type),
            width=None,
            height=None,
            fps=self.source_fps,
            source_names=self.source_names,
            source_ids=self.source_ids,
        )
        recorder = self._gst_continuous_recorder
        if recorder is None:
            recorder = GstContinuousRecorder()
            self._gst_continuous_recorder = recorder

        try:
            recorder.start(source, params)
            self._recording_queue_elem = recording_queue
            recorder.start_with_pipeline(
                pipeline=self.pipeline,
                recording_queue_elem=recording_queue,
                Gst=Gst,
            )
        except OSError as exc:
            self._recording_queue_elem = None
            recorder.is_running = False
            raise _RecordingFilesystemError(str(exc)) from exc

        if recorder._refs is None:
            raise RuntimeError(
                "Continuous recording was enabled but no recording branch was attached"
            )

    def _cleanup_recording_branch(self, *, pipeline=None) -> None:
        """Finalize and detach the shared recorder branch."""
        active_pipeline = self.pipeline if pipeline is None else pipeline
        recorder = self._gst_continuous_recorder
        if recorder is None or active_pipeline is None or recorder._refs is None:
            self._recording_queue_elem = None
            return

        recorder.stop_with_pipeline(pipeline=active_pipeline, Gst=Gst)
        self._recording_queue_elem = None
