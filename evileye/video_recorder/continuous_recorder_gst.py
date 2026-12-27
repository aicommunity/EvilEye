from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional
import datetime as _dt
import os
import sys
import threading
import time
import atexit
import weakref

from evileye.core.logger import get_module_logger
from evileye.video_recorder.recording_params import RecordingParams
from evileye.video_recorder.recorder_base import VideoRecorderBase, SourceMeta
from evileye.video_recorder.session_sidecar import (
    sidecar_path_from_splitmux_location,
    write_session_sidecar,
)


class _ArchiveMount:
    """Keep splitmux opens on the selected Linux filesystem across lazy unmount.

    The sink opens a filename *after* format-location returns. Checking a mount
    before mkdir alone would leave a race and could write to the system disk.
    """

    def __init__(self, mount: str, root: Path) -> None:
        self.path = Path(mount).resolve()
        root = root.resolve()
        if not self.path.is_mount() or not root.is_relative_to(self.path):
            raise OSError("Required archive mount unavailable or outside recording path")
        self.fd = os.open(self.path, os.O_DIRECTORY | os.O_PATH | os.O_NOFOLLOW)
        # A detached splitmux may still finalize after capture teardown. Keep the
        # descriptor until the native callbacks and their recorder are released.
        close = weakref.finalize(self, os.close, self.fd)
        pinned = Path("/proc/self/fd") / str(self.fd)
        if not self.current() or not pinned.is_dir():
            close()
            raise OSError("Cannot pin the recording mount")
        self.root = pinned / root.relative_to(self.path)

    def current(self) -> bool:
        try:
            return self.path.is_mount() and os.path.samestat(self.path.stat(), os.fstat(self.fd))
        except OSError:
            return False


@dataclass
class GstBranchRefs:
    """References to elements created by GstContinuousRecorder."""

    recording_queue: object
    videoconvert: object
    capsfilter: object
    x264enc: object
    h264parse: object
    queue_before_mux: object
    splitmuxsink: object


def push_eos_to_detached_branch(queue, splitmux, gst=None) -> bool:
    """Deliver EOS after the branch has been removed from the capture bin.

    ``bin.remove()`` unlinks pads, so ``queue.src.push_event(EOS)`` is rejected.
    The muxer element can still take the event directly.
    """
    if gst is None:
        from evileye.capture.gstreamer_capture_common import Gst as gst
    if gst is None:
        return False
    try:
        event = gst.Event.new_eos()
    except Exception:
        return False
    if splitmux is not None and hasattr(splitmux, "send_event"):
        try:
            if splitmux.send_event(event):
                return True
        except Exception:
            pass
    if queue is None or not hasattr(queue, "get_static_pad"):
        return False
    try:
        pad = queue.get_static_pad("src")
    except Exception:
        pad = None
    if pad is None:
        return False
    try:
        peer = pad.get_peer() if hasattr(pad, "get_peer") else None
    except Exception:
        peer = None
    if peer is None and splitmux is not None and hasattr(splitmux, "get_static_pad"):
        sink = None
        for pad_name in ("video", "sink"):
            try:
                sink = splitmux.get_static_pad(pad_name)
            except Exception:
                sink = None
            if sink is not None:
                break
        if sink is not None and hasattr(pad, "link"):
            try:
                pad.link(sink)
            except Exception:
                pass
    try:
        return bool(pad.push_event(gst.Event.new_eos()))
    except Exception:
        return False


class GstContinuousRecorder(VideoRecorderBase):
    """

    _instances: "weakref.WeakSet[GstContinuousRecorder]" = weakref.WeakSet()
    Continuous-запись для GStreamer backend.

    Важно: этот класс управляет только веткой записи (от `recording_queue` до splitmuxsink)
    и не владеет главным пайплайном захвата.
    """

    def __init__(self) -> None:
        super().__init__()
        self.invalid_pts_dropped = 0
        self.logger = get_module_logger("gst_continuous_recorder")
        self._refs: Optional[GstBranchRefs] = None
        self._check_thread: Optional[threading.Thread] = None
        self._check_stop = threading.Event()
        self._recording_out_dir: Optional[Path] = None
        self._recording_out_dirs: set[Path] = set()
        self._recording_checked_files: set[Path] = set()
        self._recording_min_file_size_kb: int = 0
        self._recording_container: str = "mp4"
        # Basename prefix of the live splitmux location (without _%05d.ext).
        self._active_splitmux_prefix: Optional[str] = None
        self._lock = threading.RLock()
        self._segments_attached: int = 0
        self._last_stats_ts: float = 0.0
        self._session_date_str: Optional[str] = None
        self._session_stem: Optional[Path] = None
        # Wall-clock of first muxed frame for this splitmux session; kept across
        # midnight day-folder rotates so sidecar start_ts matches continuing fragment_id.
        self._session_start_ts: Optional[float] = None
        self._session_has_buffer = False
        self._camera_folder: str = "source"
        self._source_name: str = "source"
        self._streams_base: Optional[Path] = None
        self._archive_mount: Optional[_ArchiveMount] = None
        try:
            GstContinuousRecorder._instances.add(self)
        except Exception:
            pass

    @classmethod
    def shutdown_all(cls) -> None:
        """Best-effort stop of background check threads (used in tests/atexit)."""
        try:
            items = list(cls._instances)
        except Exception:
            return
        for r in items:
            try:
                r.is_running = False
                r._check_stop.set()
                t = getattr(r, "_check_thread", None)
                if t is not None and t.is_alive():
                    try:
                        t.join(timeout=2.0)
                    except Exception:
                        pass
            except Exception:
                pass

    def start(self, source_meta: SourceMeta, params: RecordingParams) -> None:
        # This start() is for API compatibility; actual wiring requires pipeline.
        self.source = source_meta
        self.params = params
        self.is_running = bool(params.enabled and params.continuous_recording_enabled)

    def start_with_pipeline(self, *, pipeline, recording_queue_elem, Gst) -> None:
        """
        Attach recording branch to an existing pipeline.
        `recording_queue_elem` is expected to exist in the base pipeline.
        """
        if not self.is_running:
            return
        with self._lock:
            if self._refs is not None:
                self.stop_with_pipeline(pipeline=pipeline, Gst=Gst)

            # Create elements
            videoconvert = Gst.ElementFactory.make("videoconvert", "recording_videoconvert")
            # Force I420 so x264enc emits browser-playable High/Main (not High 4:4:4).
            capsfilter = Gst.ElementFactory.make("capsfilter", "recording_i420_caps")
            x264enc = Gst.ElementFactory.make("x264enc", "recording_x264enc")
            h264parse = Gst.ElementFactory.make("h264parse", "recording_h264parse")
            queue_before_mux = Gst.ElementFactory.make("queue", "recording_queue_before_mux")
            splitmuxsink = Gst.ElementFactory.make("splitmuxsink", "recording_splitmuxsink")
            if not (videoconvert and capsfilter and x264enc and h264parse and queue_before_mux and splitmuxsink):
                raise RuntimeError("Failed to create one or more recording elements")

            capsfilter.set_property("caps", Gst.Caps.from_string("video/x-raw,format=I420"))
            x264enc.set_property("tune", "zerolatency")
            x264enc.set_property("speed-preset", "ultrafast")
            x264enc.set_property("bitrate", 2000)
            try:
                # Explicit profile for HTML5 <video> compatibility (Chrome/Firefox).
                x264enc.set_property("profile", "high")
            except Exception:
                pass

            # Bound mux queue. Do not leak until the first muxed buffer so media t=0
            # matches the first appsink frame; leaky is enabled in the first-buffer probe.
            try:
                queue_before_mux.set_property("max-size-buffers", 200)
                queue_before_mux.set_property("max-size-bytes", 5 * 1024 * 1024)
                queue_before_mux.set_property("max-size-time", 2_000_000_000)
                queue_before_mux.set_property("leaky", 0)
            except Exception:
                pass

            splitmuxsink.set_property("max-size-time", self.params.segment_length_sec * 1_000_000_000)
            splitmuxsink.set_property(
                "muxer-factory",
                "mp4mux" if self.params.container.lower() == "mp4" else "matroskamux",
            )
            splitmuxsink.set_property("async-finalize", True)

            # Build output path: base/Streams/YYYY-MM-DD/CameraName/
            # format-location recreates the path per fragment so midnight rotates the day folder.
            camera_folder = (
                "-".join(self.source.source_names)
                if self.source and self.source.source_names
                else (self.source.source_name if self.source else "source")
            )
            base_dir = Path(self.params.out_dir) if self.params.out_dir else Path("EvilEyeData")
            mount = getattr(self.params, "required_mount", None)
            self._archive_mount = _ArchiveMount(mount, base_dir) if mount and sys.platform == "linux" else None
            if self._archive_mount is not None:
                base_dir = self._archive_mount.root
            self._camera_folder = camera_folder
            self._source_name = self.source.source_name if self.source else camera_folder
            self._streams_base = base_dir / "Streams"
            self._session_date_str = None
            self._session_stem = None
            self._session_start_ts = None
            self._session_has_buffer = False
            # Prime session stem/out_dir; property keeps printf pattern as fallback.
            self.fragment_location_for_id(0)
            location = str(self._session_stem) + "_%05d." + self.params.container
            splitmuxsink.set_property("location", location)
            try:
                splitmuxsink.connect("format-location", self._on_format_location)
            except Exception:
                self.logger.exception("Failed to connect splitmux format-location; day folder stays session-sticky")

            self._recording_min_file_size_kb = self.params.min_file_size_kb
            self._recording_container = self.params.container
            self._recording_checked_files = set()
            try:
                self._active_splitmux_prefix = (
                    self._session_stem.name if self._session_stem is not None else None
                )
            except Exception:
                self._active_splitmux_prefix = None

            # Attach as one transaction. A partial branch must not remain in
            # the capture pipeline when a link or element setup fails.
            branch_elements = [
                videoconvert,
                capsfilter,
                x264enc,
                h264parse,
                queue_before_mux,
                splitmuxsink,
            ]
            try:
                for element in branch_elements:
                    pipeline.add(element)

                if not recording_queue_elem.link(videoconvert):
                    raise RuntimeError("Failed to link recording queue to videoconvert")
                if not videoconvert.link(capsfilter):
                    raise RuntimeError("Failed to link videoconvert to I420 caps")
                if not capsfilter.link(x264enc):
                    raise RuntimeError("Failed to link I420 caps to x264enc")
                if not x264enc.link(h264parse):
                    raise RuntimeError("Failed to link x264enc to h264parse")
                if not h264parse.link(queue_before_mux):
                    raise RuntimeError("Failed to link h264parse to mux queue")
                if not queue_before_mux.link(splitmuxsink):
                    raise RuntimeError("Failed to link mux queue to splitmuxsink")

                self._attach_timestamp_guard(Gst, queue_before_mux)
                self._attach_first_mux_probe(
                    Gst,
                    recording_queue_elem=recording_queue_elem,
                    queue_before_mux=queue_before_mux,
                    location=location,
                )

                ret, current_state, _pending = pipeline.get_state(Gst.SECOND)
                if ret != Gst.StateChangeReturn.FAILURE and current_state in (
                    Gst.State.NULL,
                    Gst.State.READY,
                ):
                    for element in branch_elements:
                        element.sync_state_with_parent()

                self._refs = GstBranchRefs(
                    recording_queue=recording_queue_elem,
                    videoconvert=videoconvert,
                    capsfilter=capsfilter,
                    x264enc=x264enc,
                    h264parse=h264parse,
                    queue_before_mux=queue_before_mux,
                    splitmuxsink=splitmuxsink,
                )
                self._start_check_thread()
                self._segments_attached += 1
                self._last_stats_ts = time.time()
                self.logger.info("GstContinuousRecorder branch attached: location=%s", location)
            except Exception:
                self.is_running = False
                self._refs = None
                self._session_has_buffer = False
                self._check_stop.set()
                check_thread = self._check_thread
                self._check_thread = None
                if check_thread is not None and check_thread.is_alive():
                    check_thread.join(timeout=2.0)
                for element in reversed(branch_elements):
                    try:
                        if element.get_parent() == pipeline:
                            element.set_state(Gst.State.NULL)
                            pipeline.remove(element)
                    except Exception as cleanup_error:
                        self.logger.error(
                            "Failed to remove partial GStreamer recorder element %s: %s",
                            element,
                            cleanup_error,
                        )
                raise

    def fragment_location_for_id(
        self,
        fragment_id: int,
        *,
        now: _dt.datetime | None = None,
    ) -> str:
        """Return splitmux path for fragment; rotates Streams day folder at midnight."""
        now = now or _dt.datetime.now()
        date_str = now.strftime("%Y-%m-%d")
        base = self._streams_base or Path("EvilEyeData") / "Streams"
        out_dir = base / date_str / self._camera_folder
        out_dir.mkdir(parents=True, exist_ok=True)
        self._recording_out_dir = out_dir
        self._recording_out_dirs.add(out_dir)

        day_changed = self._session_date_str != date_str
        if day_changed or self._session_stem is None:
            ts = now.strftime("%Y%m%d_%H%M%S")
            name = self.params.filename_tmpl.format(
                source_name=self._source_name,
                start_time=ts,
                seq=0,
                ext=self.params.container,
            )
            self._session_stem = (out_dir / name).with_suffix("")
            self._session_date_str = date_str
            try:
                self._active_splitmux_prefix = self._session_stem.name
            except Exception:
                pass
            if day_changed and fragment_id > 0:
                try:
                    location_pattern = str(self._session_stem) + "_%05d." + self.params.container
                    # Keep original session anchor: fragment_id continues across midnight.
                    anchor = self._session_start_ts if self._session_start_ts is not None else time.time()
                    write_session_sidecar(
                        sidecar_path_from_splitmux_location(location_pattern),
                        anchor,
                        None,
                    )
                    self.logger.info(
                        "Rotated recording day folder to %s (fragment=%s, session_start_ts=%s)",
                        out_dir,
                        fragment_id,
                        anchor,
                    )
                except Exception:
                    self.logger.exception("Failed to write day-rotate session sidecar")

        return f"{self._session_stem}_{int(fragment_id):05d}.{self.params.container}"

    def _on_format_location(self, _splitmux, fragment_id) -> str:
        try:
            return self.fragment_location_for_id(int(fragment_id))
        except Exception:
            self.logger.exception("format-location failed for fragment=%s", fragment_id)
            if self._session_stem is not None:
                return f"{self._session_stem}_{int(fragment_id):05d}.{self.params.container}"
            if self._archive_mount is not None:
                # Fail closed (an existing directory cannot be opened for writing).
                return str(self._archive_mount.root)
            return f"recording_{int(fragment_id):05d}.{self.params.container}"

    def _attach_timestamp_guard(self, Gst, queue_before_mux):
        # qtmux terminates the entire capture pipeline on a buffer without PTS.
        # Discard only malformed encoded buffers; do not invent media timestamps.
        def guard(pad, info):
            buffer = info.get_buffer()
            pts = getattr(buffer, 'pts', None)
            if buffer is not None and (pts is None or pts < 0 or pts == Gst.CLOCK_TIME_NONE):
                self.invalid_pts_dropped += 1
                if self.invalid_pts_dropped == 1 or self.invalid_pts_dropped % 100 == 0:
                    self.logger.warning('Recording dropped encoded buffer without PTS (total=%d)',
                                        self.invalid_pts_dropped)
                return Gst.PadProbeReturn.DROP
            return Gst.PadProbeReturn.OK
        pad = queue_before_mux.get_static_pad('src')
        if pad is not None:
            pad.add_probe(Gst.PadProbeType.BUFFER, guard)

    def _attach_first_mux_probe(self, Gst, *, recording_queue_elem, queue_before_mux, location: str) -> None:
        sidecar = sidecar_path_from_splitmux_location(location)
        state = {"written": False}

        def _on_buffer(pad, info):
            if state["written"]:
                return Gst.PadProbeReturn.OK
            buf = info.get_buffer()
            if buf is None:
                return Gst.PadProbeReturn.OK
            pts = getattr(buf, "pts", None)
            first_pts = None
            try:
                clock_none = getattr(Gst, "CLOCK_TIME_NONE", None)
                if pts is not None and pts >= 0 and (clock_none is None or pts != clock_none):
                    first_pts = int(pts)
            except Exception:
                first_pts = None
            try:
                wall = time.time()
                write_session_sidecar(sidecar, wall, first_pts)
                if self._session_start_ts is None:
                    self._session_start_ts = wall
                self.logger.info("Wrote recording session sidecar %s", sidecar)
            except Exception:
                self.logger.exception("Failed to write session sidecar %s", sidecar)
            state["written"] = True
            self._session_has_buffer = True
            for elem in (recording_queue_elem, queue_before_mux):
                try:
                    elem.set_property("leaky", 2)
                except Exception:
                    pass
            return Gst.PadProbeReturn.REMOVE

        try:
            srcpad = queue_before_mux.get_static_pad("src")
            if srcpad is None:
                return
            srcpad.add_probe(Gst.PadProbeType.BUFFER, _on_buffer)
        except Exception:
            self.logger.exception("Failed to attach first-mux probe")

    def _start_check_thread(self) -> None:
        # Best-effort small/invalid file cleanup, similar to previous in-capture implementation.
        if self._check_thread and self._check_thread.is_alive():
            return
        self._check_stop.clear()

        def _worker():
            # Use Event.wait() so stop() can wake the thread quickly.
            while True:
                if self._check_stop.is_set():
                    break
                try:
                    try:
                        now = time.time()
                        if self._refs is not None and (now - self._last_stats_ts) >= 5.0:
                            self._last_stats_ts = now
                            lvl = None
                            try:
                                lvl = self._refs.recording_queue.get_property("current-level-buffers")
                            except Exception:
                                lvl = None
                            self.logger.debug(
                                "GstContinuousRecorder stats: src=%s segments_attached=%s record_queue_buf=%s",
                                self.source.source_name if self.source else "source",
                                self._segments_attached,
                                lvl if lvl is not None else "n/a",
                            )
                    except Exception:
                        pass

                    dirs = list(self._recording_out_dirs) if self._recording_out_dirs else []
                    if self._recording_out_dir and self._recording_out_dir not in dirs:
                        dirs.append(self._recording_out_dir)
                    if not dirs:
                        if self._check_stop.wait(timeout=5.0):
                            break
                        continue
                    from evileye.video_recorder.utils import check_and_delete_small_files

                    validate_integrity = getattr(self.params, "validate_video_integrity", True)
                    validation_timeout = getattr(self.params, "video_validation_timeout", 2.0)

                    active_prefix = self._active_splitmux_prefix
                    for out_dir in dirs:
                        if not out_dir or not out_dir.exists():
                            continue
                        for fp in out_dir.glob(f"*.{self._recording_container}"):
                            if fp in self._recording_checked_files:
                                continue
                            # Never touch the live splitmux location, even if
                            # truncated to 0 during an abandoned teardown.
                            if active_prefix and fp.name.startswith(active_prefix + "_"):
                                continue
                            deleted = check_and_delete_small_files(
                                fp,
                                self._recording_min_file_size_kb,
                                validate_integrity=validate_integrity,
                                validation_timeout=validation_timeout,
                            )
                            if deleted:
                                reason = getattr(
                                    check_and_delete_small_files, "last_reason", None
                                )
                                self.logger.info(
                                    "GstContinuousRecorder deleted recording file: %s (%s)",
                                    fp,
                                    reason or "unknown",
                                )
                            try:
                                stat = fp.stat()
                                if (time.time() - stat.st_mtime) >= 60.0:
                                    self._recording_checked_files.add(fp)
                            except Exception:
                                pass
                except Exception:
                    pass
                if self._check_stop.wait(timeout=5.0):
                    break

        tname = f"GstRecorderFileCheck-{self.source.source_name if self.source else 'source'}"
        self._check_thread = threading.Thread(target=_worker, name=tname, daemon=True)
        self._check_thread.start()

    @property
    def has_muxed_input(self) -> bool:
        """A buffer has reached the recording queue's output in this session."""
        return self._session_has_buffer

    def on_frame(self, frame) -> None:
        # GStreamer branch records internally; no Python-frame feed required.
        return

    def rotate_segment(self) -> None:
        # splitmuxsink rotates based on max-size-time.
        return

    def _schedule_deferred_splitmux_release(self, refs: GstBranchRefs) -> None:
        """After detach, EOS the branch once its fragment is stable, then drop it."""
        prefix = getattr(self, "_deferred_fragment_prefix", None)
        output_dirs = set(getattr(self, "_deferred_output_dirs", set()) or ())
        container = getattr(self, "_deferred_container", None) or "mp4"
        if not prefix or not output_dirs or refs.splitmuxsink is None:
            return
        try:
            from evileye.capture.gstreamer_capture_pipeline import GStreamerCapturePipelineMixin
        except Exception:
            return
        elements = [
            refs.videoconvert,
            refs.capsfilter,
            refs.x264enc,
            refs.h264parse,
            refs.queue_before_mux,
            refs.splitmuxsink,
        ]
        queue = refs.queue_before_mux
        label = self.source.source_name if self.source else prefix

        def send_eos() -> bool:
            return push_eos_to_detached_branch(queue, refs.splitmuxsink)

        def signature():
            latest = None
            latest_stat = None
            pattern = f"{prefix}*.{container}"
            for out_dir in output_dirs:
                try:
                    candidates = list(Path(out_dir).glob(pattern))
                except Exception:
                    continue
                for path in candidates:
                    try:
                        stat = path.stat()
                    except OSError:
                        continue
                    if latest_stat is None or stat.st_mtime_ns >= latest_stat.st_mtime_ns:
                        latest = path
                        latest_stat = stat
            if latest is None or latest_stat is None:
                return ("", 0, 0)
            return (str(latest), int(latest_stat.st_size), int(latest_stat.st_mtime_ns))

        GStreamerCapturePipelineMixin._register_deferred_splitmux_release(
            elements=elements,
            send_eos=send_eos,
            signature=signature,
            label=str(label),
        )

    def _orphan_recording_branch_refs(self, refs: GstBranchRefs) -> None:
        """Pin recording elements without set_state(NULL) so open fragments stay intact."""
        try:
            from evileye.capture.gstreamer_capture_pipeline import GStreamerCapturePipelineMixin

            orphan = GStreamerCapturePipelineMixin._orphan_gst_native
        except Exception:
            orphan = None
        for elem in (
            refs.videoconvert,
            refs.capsfilter,
            refs.x264enc,
            refs.h264parse,
            refs.queue_before_mux,
            refs.splitmuxsink,
            # recording_queue stays in the capture pipeline and is NULLed with it.
        ):
            if elem is None:
                continue
            if callable(orphan):
                try:
                    orphan(elem)
                except Exception:
                    pass

    def _detach_recording_branch_preserving_splitmux(self, *, pipeline, refs: GstBranchRefs) -> bool:
        """Unlink/remove the recording branch so capture pipeline NULL cannot truncate.

        Leaves splitmux (and upstream encode elements) PLAYING but detached, with
        strong orphan refs. Returns True when splitmux is no longer a pipeline child.
        """
        branch = [
            refs.videoconvert,
            refs.capsfilter,
            refs.x264enc,
            refs.h264parse,
            refs.queue_before_mux,
            refs.splitmuxsink,
        ]
        # Stop new buffers from reaching the muxer before remove().
        try:
            queue = refs.recording_queue
            if queue is not None:
                try:
                    queue.set_property("leaky", 2)  # downstream
                except Exception:
                    pass
                src_pad = None
                try:
                    src_pad = queue.get_static_pad("src")
                except Exception:
                    src_pad = None
                if src_pad is not None:
                    try:
                        peer = src_pad.get_peer()
                    except Exception:
                        peer = None
                    if peer is not None:
                        try:
                            src_pad.unlink(peer)
                        except Exception:
                            pass
        except Exception:
            pass

        for elem in branch:
            if elem is None or pipeline is None:
                continue
            try:
                parent = elem.get_parent()
            except Exception:
                parent = None
            if parent is not pipeline:
                continue
            try:
                pipeline.remove(elem)
            except Exception:
                pass

        self._orphan_recording_branch_refs(refs)
        self._schedule_deferred_splitmux_release(refs)

        try:
            splitmux = refs.splitmuxsink
            if splitmux is None:
                return True
            parent = splitmux.get_parent()
            return parent is not pipeline
        except Exception:
            return False

    def stop_with_pipeline(
        self,
        *,
        pipeline,
        Gst,
        finalize: bool = True,
        pipeline_eos: bool = False,
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        with self._lock:
            self._check_stop.set()
            self.is_running = False
            t = self._check_thread
            self._check_thread = None
            refs = self._refs
            self._refs = None
            output_dirs = set(self._recording_out_dirs)
            if self._recording_out_dir is not None:
                output_dirs.add(self._recording_out_dir)
            container = self._recording_container
            self._deferred_fragment_prefix = self._active_splitmux_prefix
            self._deferred_output_dirs = set(output_dirs)
            self._deferred_container = container
            self._recording_out_dir = None
            self._recording_out_dirs = set()
            self._active_splitmux_prefix = None
            self._session_date_str = None
            self._session_stem = None
            self._session_start_ts = None
            had_media = self._session_has_buffer
            self._session_has_buffer = False
            self._recording_checked_files = set()

        if t and t.is_alive():
            try:
                t.join(timeout=6.0)
            except Exception:
                pass

        # Aggregate pipeline EOS means both sinks have closed. The caller
        # NULLs the entire pipeline once. Never flush or re-send EOS here.
        if not refs or pipeline_eos:
            return

        def _cancelled() -> bool:
            return bool(cancel_event is not None and cancel_event.is_set())

        def _set_null_bounded(elem, *, timeout_sec: float = 1.0) -> None:
            if elem is None:
                return
            done = threading.Event()

            def _worker():
                try:
                    elem.set_state(Gst.State.NULL)
                    try:
                        elem.get_state(max(1, int(timeout_sec * Gst.SECOND)))
                    except Exception:
                        pass
                except Exception:
                    pass
                finally:
                    done.set()

            threading.Thread(target=_worker, daemon=True).start()
            if not done.wait(timeout_sec + 0.5):
                self.logger.warning(
                    "Recording element set_state(NULL) timed out for %s",
                    self.source.source_name if self.source else "source",
                )

        # Abandon / cancel: never EOS+NULL the muxer. Incomplete qtmux/mp4mux
        # finalize via set_state(NULL) rewrites the open fragment to 0 bytes.
        # Detach the branch first so the capture/RTSP pipeline can still be NULLed.
        if (not finalize) or _cancelled():
            detached = self._detach_recording_branch_preserving_splitmux(
                pipeline=pipeline, refs=refs
            )
            self.logger.warning(
                "Preserving open splitmux fragment for %s "
                "(finalize=%s, cancelled=%s, detached=%s); orphaning muxer",
                self.source.source_name if self.source else "source",
                finalize,
                _cancelled(),
                detached,
            )
            return

        # Unblock a full recording queue so muxer teardown cannot hang forever.
        try:
            recording_queue = refs.recording_queue
            if recording_queue is not None:
                try:
                    recording_queue.set_property("leaky", 2)  # downstream
                except Exception:
                    pass
                for pad_name in ("sink", "src"):
                    try:
                        pad = recording_queue.get_static_pad(pad_name)
                        if pad is None:
                            continue
                        pad.send_event(Gst.Event.new_flush_start())
                        pad.send_event(Gst.Event.new_flush_stop(True))
                    except Exception:
                        pass
        except Exception:
            pass

        if _cancelled():
            self.logger.warning(
                "Recording finalize cancelled before EOS for %s; orphaning muxer",
                self.source.source_name if self.source else "source",
            )
            self._detach_recording_branch_preserving_splitmux(pipeline=pipeline, refs=refs)
            return

        # An attached but never-started branch may be blocked in preroll. No
        # segment exists to finalize until the first muxed buffer has arrived.
        eos_sent = False
        if had_media:
            try:
                srcpad = refs.queue_before_mux.get_static_pad("src")
                eos_sent = bool(srcpad and srcpad.push_event(Gst.Event.new_eos()))
            except Exception as exc:
                self.logger.warning("Could not send EOS to recording branch: %s", exc)

        if eos_sent:
            try:
                finalize_sec = float(os.environ.get("EVILEYE_RECORDING_FINALIZE_SEC", "20"))
            except ValueError:
                finalize_sec = 20.0
            deadline = time.monotonic() + max(5.0, finalize_sec)
            last_signature = None
            stable_since = None
            while time.monotonic() < deadline:
                if _cancelled():
                    self.logger.warning(
                        "Recording finalize cancelled for %s; orphaning muxer to preserve fragment",
                        self.source.source_name if self.source else "source",
                    )
                    self._detach_recording_branch_preserving_splitmux(
                        pipeline=pipeline, refs=refs
                    )
                    return
                try:
                    queue_level = refs.queue_before_mux.get_property("current-level-buffers")
                except Exception:
                    queue_level = 0
                files = []
                for out_dir in output_dirs:
                    try:
                        files.extend(out_dir.glob(f"*.{container}"))
                    except Exception:
                        pass
                latest = None
                latest_stat = None
                for path in files:
                    try:
                        stat = path.stat()
                    except OSError:
                        continue
                    if latest_stat is None or stat.st_mtime_ns > latest_stat.st_mtime_ns:
                        latest = path
                        latest_stat = stat
                if latest is None:
                    signature = None
                    file_ready = True
                else:
                    signature = (str(latest), latest_stat.st_size, latest_stat.st_mtime_ns)
                    file_ready = latest_stat.st_size > 0
                if queue_level == 0 and file_ready and signature == last_signature:
                    if stable_since is None:
                        stable_since = time.monotonic()
                    elif time.monotonic() - stable_since >= 0.5:
                        break
                else:
                    stable_since = None
                last_signature = signature
                time.sleep(0.05)
            else:
                self.logger.warning(
                    "Timed out waiting for recording branch to finalize for %s",
                    self.source.source_name if self.source else "source",
                )
                # Incomplete finalize + NULL truncates the open fragment to 0B.
                # On abandon/cancel preserve bytes; clean shutdown still tries NULL.
                if _cancelled():
                    self.logger.warning(
                        "Skipping splitmux NULL after cancelled finalize for %s",
                        self.source.source_name if self.source else "source",
                    )
                    self._detach_recording_branch_preserving_splitmux(
                        pipeline=pipeline, refs=refs
                    )
                    return
        elif had_media:
            self.logger.warning(
                "Recording branch rejected EOS during shutdown for %s",
                self.source.source_name if self.source else "source",
            )

        if _cancelled():
            self._detach_recording_branch_preserving_splitmux(pipeline=pipeline, refs=refs)
            return

        for elem in [
            refs.videoconvert,
            refs.capsfilter,
            refs.x264enc,
            refs.h264parse,
            refs.queue_before_mux,
            refs.splitmuxsink,
            refs.recording_queue,
        ]:
            if _cancelled():
                self._detach_recording_branch_preserving_splitmux(
                    pipeline=pipeline, refs=refs
                )
                return
            _set_null_bounded(elem, timeout_sec=1.0)
            try:
                if pipeline and elem is not None and elem.get_parent() == pipeline:
                    pipeline.remove(elem)
            except Exception:
                pass

    def stop(self) -> None:
        # Need pipeline+Gst to remove elements; caller should use stop_with_pipeline.
        self.is_running = False


try:
    atexit.register(GstContinuousRecorder.shutdown_all)
except Exception:
    pass
