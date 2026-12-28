import copy
import datetime
import time
from abc import abstractmethod
import threading
from queue import Empty
from enum import Enum
from urllib.parse import urlparse, ParseResult
from threading import RLock
from collections import deque

try:
    import numpy as np
except ImportError:
    np = None  # Type: ignore
from ..core.base_class import EvilEyeBase
from ..video_recorder.recording_params import RecordingParams
from ..video_recorder.recorder_manager import RecorderManager
from ..core.frame import CaptureImage, Frame
from ..core.frame_transport import FrameHandle, SharedFrameTransport
from .constants import CaptureConstants, CaptureConfig
from .queue_utils import DropOldestQueue
from .exceptions import CaptureConnectionError

from ..core.processor_base import (
    DEFAULT_EXECUTION_MODE,
    EXEC_MODE_PROCESS,
    EXEC_MODE_THREAD,
)


class CaptureDeviceType(Enum):
    VideoFile = "VideoFile"
    IpCamera = "IpCamera"
    Device = "Device"
    ImageSequence = "ImageSequence"
    NotSet = "NotSet"


class VideoCaptureBase(EvilEyeBase):
    def __init__(self, plugin_config: dict | None = None):
        super().__init__()
        self._plugin_source_config = dict(plugin_config or {})
        self._plugin_source_opened = False
        self._plugin_pending_frames = deque()
        self._plugin_last_frame_ids = {}
        # Raw parameters passed from configuration / controller
        # Initialized here to avoid hasattr checks in methods
        self.params: dict | None = None
        self.source_address = None
        self.username = None
        self.password = None
        self.pure_url = None
        self.run_flag = False
        # Use optimized drop-oldest queue with deque for better performance
        # Size remains intentionally small to avoid stale frames
        self.capture_config = CaptureConfig()
        self.frames_queue = DropOldestQueue(maxsize=self.capture_config.queue_size)
        self.frame_id_counter = 0
        self.source_type = CaptureDeviceType.NotSet
        self.source_fps = None
        self.desired_fps = None
        self.split_stream = False
        self.num_split = 0
        self.src_coords = None
        self._latest_full_frame = None
        self._latest_full_frame_ts = 0.0
        self.source_ids = None
        self.source_names = None
        self.finished = False
        self.loop_play = True
        self.video_duration = None
        self.video_length = None
        self.video_current_frame = None
        self.video_current_position = None
        self.is_working = False
        self.stop_event = threading.Event()
        self.dropped_frames = 0
        self.last_frame_time: datetime.datetime | None = None
        # Use RLock for connection mutex to allow nested locking if needed
        self.conn_mutex = RLock()
        self.disconnects = []
        self.reconnects = []
        self._disconnect_count = 0
        self._reconnect_count = 0
        self._last_connection_transition = None
        self.subscribers = []
        self._first_pts_ns: int | None = None

        # Recording
        self.recording_params: RecordingParams | None = None
        self.recorder_manager: RecorderManager | None = None

        self.capture_thread = None
        self.grab_thread = None
        self.retrieve_thread = None

        # Multiprocessing support (execution_mode == "process")
        self.execution_mode = DEFAULT_EXECUTION_MODE
        self._mp_control = None
        self._capture_dispatch_thread: threading.Thread | None = None
        self._frame_transport = SharedFrameTransport()
        # Process mode: parent tracks frame flow from child worker (is_working lives in worker).
        self._mp_last_frame_mono: float = 0.0
        self._mp_worker_started_mono: float = 0.0
        self._mp_backend_connection_generation = 0
        self._mp_frame_decode_errors = 0

    def open(self, config: dict | None = None) -> bool:
        """Configure and initialize a capture source for the source SPI."""
        source_config = dict(self._plugin_source_config)
        if config is not None:
            source_config.update(dict(config))
        if not source_config:
            raise ValueError("Capture source requires a configuration")
        if self._plugin_source_opened:
            return True
        self._plugin_pending_frames.clear()
        self._plugin_last_frame_ids.clear()

        source_config.setdefault("execution_mode", "thread")
        self.set_params(**source_config)
        try:
            initialized = self.init()
        except CaptureConnectionError as exc:
            if self.source_type != CaptureDeviceType.IpCamera:
                raise
            self.logger.warning("Initial camera connection failed; source will retry: %s", exc)
            initialized = False
        if not initialized and self.source_type != CaptureDeviceType.IpCamera:
            raise CaptureConnectionError(
                f"Could not initialize source {self.source_names}"
            )
        self._plugin_source_opened = True
        return True

    def _accept_plugin_frame(self, frame) -> bool:
        """Validate the surveillance frame identity and reject repeated snapshots."""
        if not isinstance(frame, Frame):
            raise TypeError(
                f"Capture source returned {type(frame).__name__}; expected Frame"
            )
        if frame.source_id is None or frame.frame_id is None:
            raise ValueError("Capture source Frame must define source_id and frame_id")
        try:
            frame_id = int(frame.frame_id)
            source_id = int(frame.source_id)
            generation = int(frame.connection_generation)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "Capture source Frame IDs and connection_generation must be integers"
            ) from exc
        key = (source_id, generation)
        previous = self._plugin_last_frame_ids.get(key)
        if previous is not None and frame_id <= previous:
            return False
        self._plugin_last_frame_ids[key] = frame_id
        return True

    def read(self):
        """Block until one new frame is available or a finite source reaches EOF."""
        if not self._plugin_source_opened:
            raise RuntimeError("Capture source must be opened before reading")
        while not self.stop_event.is_set():
            if self._plugin_pending_frames:
                frame = self._plugin_pending_frames.popleft()
                if self._accept_plugin_frame(frame):
                    return frame
                if self.is_finished() and not self._plugin_pending_frames:
                    return None
                if self.stop_event.wait(0.01):
                    return None
                continue
            if not self.get_init_flag():
                # The OpenCV file-loop reset temporarily clears capture after
                # release(). Only the reset owner may reinitialize it then.
                if getattr(self, "_reset_in_progress", False):
                    if self.stop_event.wait(0.01):
                        return None
                    continue
                if getattr(self, "_reconnecting", False):
                    if self.stop_event.wait(1.0):
                        return None
                    continue
                try:
                    initialized = self.init()
                except CaptureConnectionError as exc:
                    if self.source_type != CaptureDeviceType.IpCamera:
                        raise
                    self.logger.warning("Camera connection retry failed: %s", exc)
                    if self.stop_event.wait(1.0):
                        return None
                    continue
                if not initialized:
                    if self.source_type != CaptureDeviceType.IpCamera:
                        raise CaptureConnectionError(
                            f"Could not initialize source {self.source_names}"
                        )
                    if self.stop_event.wait(1.0):
                        return None
                    continue

            if not self.run_flag:
                self.start()
            frames = self.get()
            if frames:
                self._plugin_pending_frames.extend(frames)
                continue
            if self.is_finished():
                return None
            if self.stop_event.wait(0.01):
                return None
        return None

    def close(self) -> None:
        """Stop capture workers and release the source resources."""
        self.stop()
        self.release()
        self.is_inited = False
        self._plugin_pending_frames.clear()
        self._plugin_source_opened = False

    def _record_mp_frame_decode_error(self, detail: str) -> None:
        self._mp_frame_decode_errors += 1
        if self._mp_frame_decode_errors == 1:
            self.logger.error("Could not decode process capture frame: %s", detail)

    def _send_capture_worker_command(self, command) -> bool:
        """Send control/ack commands without silently leaking shared frames."""
        control = self._mp_control
        while self.run_flag and control is not None:
            try:
                if not control.is_alive():
                    return False
                control.input_queue.put(command, timeout=0.1)
                return True
            except Exception:
                continue
        return False

    def is_opened(self) -> bool:
        return False

    def is_working(self) -> bool:
        return self.is_working

    def is_finished(self) -> bool:
        return self.finished

    def is_running(self) -> bool:
        return self.run_flag

    def init(self, **kwargs):
        """Override to handle process-mode capture before subclass init."""
        if (
            self.execution_mode == EXEC_MODE_PROCESS
            and not self.get_init_flag()
            and not self._running_inside_mp_worker()
        ):
            self.is_inited = self._init_process_mode()
            if self.is_inited:
                self.sync_process_mode_health()
            return self.is_inited
        return super().init(**kwargs)

    @staticmethod
    def _running_inside_mp_worker() -> bool:
        """True when already inside an MpControl worker (no nested spawn)."""
        try:
            import multiprocessing as mp

            return mp.parent_process() is not None
        except Exception:
            return False

    def get(self) -> list[CaptureImage]:
        self.sync_process_mode_health()
        captured_images: list[CaptureImage] = []
        if self.get_init_flag():
            if self.execution_mode == EXEC_MODE_PROCESS:
                captured_images = self._get_frames_from_queue()
            else:
                captured_images = self.get_frames_impl()
        return captured_images

    def _get_frames_from_queue(self) -> list[CaptureImage]:
        """Read from frames_queue (process mode).

        Drains all immediately available items but returns at most one frame per
        ``source_id`` per pipeline tick. Extra frames for the same source are
        re-queued so split capture (e.g. Cam1+Cam2 on one worker) matches
        thread-mode GStreamer behaviour, which returns every split region per
        ``get_frames_impl()`` call.
        """
        frames: list[CaptureImage] = []
        seen_source_ids: set[int] = set()
        deferred: list[CaptureImage] = []
        max_drain = max(32, int(self.capture_config.queue_size or 2) * 4)

        for _ in range(max_drain):
            try:
                frame = self.frames_queue.get_nowait()
            except Empty:
                break
            if frame is None:
                continue
            sid = getattr(frame, "source_id", None)
            if sid is not None:
                try:
                    sid = int(sid)
                except (TypeError, ValueError):
                    sid = None
            if sid is not None and sid in seen_source_ids:
                deferred.append(frame)
                continue
            if sid is not None:
                seen_source_ids.add(sid)
            frames.append(frame)

        for frame in deferred:
            try:
                self.frames_queue.put_nowait(frame)
            except Exception:
                try:
                    self.frames_queue.put(frame)
                except Exception:
                    pass
        return frames

    def _start_capture_threads(self) -> None:
        """Start capture threads (grab and retrieve).
        
        Always starts threads, even if not initialized - reconnect logic will handle it.
        This allows reconnect logic to work from the start.
        """
        self.stop_event.clear()
        self.run_flag = True
        self.grab_thread = threading.Thread(target=self._grab_frames, daemon=True)
        self.retrieve_thread = threading.Thread(target=self._retrieve_frames, daemon=True)
        self.grab_thread.start()
        self.retrieve_thread.start()

    def _start_recording(self) -> None:
        """Start recording if configured.
        
        For GStreamer backend, recording is integrated into capture pipeline via tee.
        For OpenCV backend, uses separate recorder.
        """
        if not self.recording_params:
            return

        try:
            # `enabled` is a master switch. Continuous recording must be explicitly enabled.
            continuous_enabled = bool(
                self.recording_params.enabled and self.recording_params.continuous_recording_enabled
            )

            if not continuous_enabled:
                return

            # Check if recording is integrated in pipeline (GStreamer) or separate (OpenCV)
            is_gstreamer = 'gstreamer' in self.__class__.__name__.lower()
            if is_gstreamer:
                # GStreamer: recording is integrated in capture pipeline via tee
                self.logger.info(f"Recording integrated in GStreamer capture pipeline for {self.source_names}")
            else:
                # OpenCV: use separate recorder
                self._start_opencv_recording()
        except Exception as e:
            self.logger.error(f"Error starting recording: {e}", exc_info=True)

    def _start_opencv_recording(self) -> None:
        """Start OpenCV recording with separate recorder."""
        backend = "opencv"
        from ..video_recorder.recorder_base import SourceMeta
        from ..video_recorder.continuous_recorder_manager import ContinuousRecorderManager

        meta = SourceMeta(
            source_name=(self.source_names[0] if self.source_names else "source"),
            source_address=self.source_address,
            source_type=str(self.source_type.value) if hasattr(self.source_type, 'value') else str(self.source_type),
            width=None,
            height=None,
            fps=self.source_fps,
            username=getattr(self, 'username', None),
            password=getattr(self, 'password', None),
            source_names=getattr(self, 'source_names', None),
            source_ids=getattr(self, 'source_ids', None),
        )

        try:
            ok, reason = self.recording_params.check_out_dir_writable()
            if not ok:
                self.logger.error(
                    "Recording disabled for %s: out_dir is not writable (%s): %s",
                    meta.source_name,
                    getattr(self.recording_params, "out_dir", None),
                    reason,
                )
                return
        except Exception as exc:
            self.logger.warning(
                "Could not verify recording out_dir for %s: %s",
                meta.source_name,
                exc,
            )

        try:
            url = self._sanitize_url_for_logging(str(meta.source_address))
            self.logger.info(
                "Starting recording: backend=%s name=%s url=%s out_dir=%s",
                backend,
                meta.source_name,
                url,
                getattr(self.recording_params, "out_dir", None),
            )
        except Exception as e:
            self.logger.error(f"Error logging recording start: {e}")

        try:
            if self.recorder_manager is None:
                self.recorder_manager = ContinuousRecorderManager(self.recording_params)
            self.recorder_manager.configure(self.recording_params)
            self.recorder_manager.start(backend, meta)
            self.logger.info(f"Recording started successfully for {meta.source_name}")
        except Exception as e:
            self.logger.error(f"Failed to start recording for {meta.source_name}: {e}", exc_info=True)

    def _sanitize_url_for_logging(self, url: str) -> str:
        """Sanitize URL by masking credentials for safe logging.
        
        Args:
            url: URL string that may contain credentials
            
        Returns:
            URL with credentials masked
        """
        try:
            import re
            # Mask rtsp://user:pass@host → rtsp://****:****@host
            url = re.sub(r"rtsp:\/\/[^:@\/]+:[^@]+@", "rtsp://****:****@", url)
            # Mask rtsp://user@host → rtsp://****@host
            url = re.sub(r"rtsp:\/\/[^:@\/]+@", "rtsp://****@", url)
        except Exception:
            pass
        return url

    def _notify_subscribers(self) -> None:
        """Notify all subscribers about state changes.
        
        This method can be overridden by subclasses for custom notification logic.
        """
        for sub in self.subscribers:
            try:
                if hasattr(sub, 'update'):
                    sub.update()
            except Exception:
                pass

    def _recording_config_dict(self) -> dict | None:
        """Serialize active recording settings for MP worker / get_params round-trip."""
        if isinstance(self.params, dict):
            record_cfg = self.params.get("record")
            if isinstance(record_cfg, dict) and record_cfg:
                return dict(record_cfg)
        if not self.recording_params:
            return None
        rp = self.recording_params
        return {
            "enabled": rp.enabled,
            "continuous_recording_enabled": rp.continuous_recording_enabled,
            "event_recording_enabled": rp.event_recording_enabled,
            "event_pre_seconds": rp.event_pre_seconds,
            "event_post_seconds": rp.event_post_seconds,
            "event_buffer_fps": rp.event_buffer_fps,
            "container": rp.container,
            "segment_length_sec": rp.segment_length_sec,
            "retention_days": rp.retention_days,
            "min_free_space_pct": rp.min_free_space_pct,
            "min_file_size_kb": rp.min_file_size_kb,
            "out_dir": rp.out_dir,
            "required_mount": getattr(rp, "required_mount", None),
            "filename_tmpl": rp.filename_tmpl,
            "validate_video_integrity": rp.validate_video_integrity,
            "video_validation_timeout": rp.video_validation_timeout,
        }

    def _worker_capture_params(self) -> dict:
        """Params passed to MpWorkerCapture; must include record for child-process recording."""
        params = dict(self.params or {})
        record_cfg = self._recording_config_dict()
        if record_cfg is not None:
            params["record"] = record_cfg
        return params

    def _init_process_mode(self) -> bool:
        """Initialise MpControl + MpWorkerCapture for process-based capture."""
        from ..core.mp_control import MpControl, parse_mp_restart_policy
        from .mp_worker_capture import MpWorkerCapture
        # Capture init failures use exit code 2; never restart-loop by default.
        restart_on_exit, no_restart_exit_codes = parse_mp_restart_policy(
            self.params,
            default_restart_on_exit=False,
            default_no_restart_exit_codes={2, -15},
        )
        no_restart_exit_codes.add(2)

        self._mp_control = MpControl(
            max_input_size=4,
            max_output_size=max(2, int(self.capture_config.queue_size or 2)),
            name=f"capture-{'_'.join(str(s) for s in (self.source_ids or [0]))}",
            restart_on_exit=restart_on_exit,
            no_restart_exit_codes=no_restart_exit_codes,
        )
        worker = self._mp_control.add_worker(MpWorkerCapture)
        worker.set_params(self._worker_capture_params())
        self._mp_control.start()
        self._mp_worker_started_mono = time.monotonic()
        self._mp_last_frame_mono = 0.0
        self._mp_backend_connection_generation = 0
        self.logger.info("Capture initialised in PROCESS mode")
        return True

    def sync_process_mode_health(self) -> None:
        """Refresh parent ``is_working`` for process-mode capture (runtime snapshot / web health).

        The real capture backend runs in a child process; without this sync the parent proxy
        stays at the default ``is_working=False`` and web marks every camera as reconnecting.
        """
        if self.execution_mode != EXEC_MODE_PROCESS or self._mp_control is None:
            return
        try:
            if not self._mp_control.is_alive():
                self._set_process_mode_working(False)
                return
        except Exception:
            self._set_process_mode_working(False)
            return

        timeout_sec = float(
            getattr(self.capture_config, "frame_timeout_seconds", None)
            or CaptureConstants.FRAME_TIMEOUT_SECONDS
        )
        now_mono = time.monotonic()

        if self._mp_last_frame_mono > 0.0:
            if (now_mono - self._mp_last_frame_mono) <= timeout_sec:
                self._set_process_mode_working(True)
            elif self.source_type == CaptureDeviceType.IpCamera:
                self._set_process_mode_working(False)
            return

        # Worker alive, no frames yet: optimistic during init grace, then down for IP cameras.
        grace_sec = float(
            getattr(self.capture_config, "init_grace_period_seconds", None)
            or CaptureConstants.INIT_GRACE_PERIOD_SECONDS
        )
        started_mono = self._mp_worker_started_mono or now_mono
        if (now_mono - started_mono) <= grace_sec:
            self._set_process_mode_working(True)
        elif self.source_type == CaptureDeviceType.IpCamera:
            self._set_process_mode_working(False)

    def _set_process_mode_working(self, working: bool) -> None:
        """Update parent health and publish observed process-mode transitions."""
        transition = None
        with self.conn_mutex:
            was_working = self.is_working
            self.is_working = working
            # The init grace period is optimistic, so only count transitions
            # after the worker has produced at least one frame.
            has_received_frame = self._mp_last_frame_mono > 0.0
            if not was_working and working and has_received_frame:
                transition = "reconnect"
            elif was_working and not working and has_received_frame:
                transition = "disconnect"
        if transition == "reconnect":
            self._record_reconnect()
        elif transition == "disconnect":
            self._record_disconnect()

    def _touch_process_mode_frame_activity(self, frame=None) -> None:
        """Mark capture healthy and sync child reconnect metadata from a frame."""
        if self.execution_mode != EXEC_MODE_PROCESS:
            return
        had_received_frame = self._mp_last_frame_mono > 0.0
        self._mp_last_frame_mono = time.monotonic()
        connection_generation = getattr(frame, "connection_generation", None)
        should_record_reconnect = False
        with self.conn_mutex:
            was_working = self.is_working
            self.is_working = True
            if isinstance(connection_generation, int) and connection_generation >= 0:
                self._mp_backend_connection_generation = max(
                    self._mp_backend_connection_generation, connection_generation
                )
            should_record_reconnect = had_received_frame and not was_working
        if should_record_reconnect:
            self._record_reconnect()
        self.is_inited = True
        self.last_frame_time = datetime.datetime.now()

    def _capture_dispatch_loop(self) -> None:
        """Read CaptureImage objects from child process and put them into frames_queue."""
        from .mp_worker_capture import (
            CAPTURE_DONE_MESSAGE,
            CAPTURE_DRAIN_ACK_MESSAGE,
            CAPTURE_FRAME_ACK_MESSAGE,
        )

        while self.run_flag:
            try:
                payload = self._mp_control.get(timeout=0.5)
            except Exception:
                self._mark_finished_if_worker_stopped()
                continue
            if (
                isinstance(payload, tuple)
                and payload
                and payload[0] == CAPTURE_DONE_MESSAGE
            ):
                if not self._send_capture_worker_command((CAPTURE_DRAIN_ACK_MESSAGE,)) and self.run_flag:
                    self.logger.error(
                        "Could not acknowledge capture frame drain for %s", self.source_names
                    )
                self.finished = True
                self.is_working = False
                continue
            frame = self._unpack_capture_payload(payload)
            if isinstance(payload, dict) and payload.get("frame_handle") is not None:
                if not self._send_capture_worker_command(
                    (CAPTURE_FRAME_ACK_MESSAGE, payload["frame_handle"])
                ) and self.run_flag:
                    self.logger.warning(
                        "Could not acknowledge process frame for %s", self.source_names
                    )
            if frame is None:
                # full_frame payloads return None after stashing; only probe worker exit
                # when the queue item was not a usable processing frame.
                if isinstance(payload, dict) and (payload.get("frame_meta") or {}).get("kind") == "full_frame":
                    continue
                self._mark_finished_if_worker_stopped()
                continue
            self._touch_process_mode_frame_activity(frame)
            try:
                self.frames_queue.put(frame)
            except Exception:
                pass

    def _unpack_capture_payload(self, payload):
        """Convert descriptor payload from capture worker to CaptureImage.

        Payloads with ``frame_meta.kind == "full_frame"`` stash the uncropped
        image on this parent proxy for split-editor preview and return None
        so they are not queued as processing frames.
        """
        if isinstance(payload, dict) and "frame_handle" in payload:
            try:
                handle = payload.get("frame_handle")
                if not isinstance(handle, FrameHandle):
                    self._record_mp_frame_decode_error(
                        f"invalid frame handle ({type(handle).__name__})"
                    )
                    return None
                meta = payload.get("frame_meta", {}) or {}
                image = self._frame_transport.consume_frame(handle)
                if image is None or getattr(image, "size", 0) == 0:
                    self._record_mp_frame_decode_error(
                        f"shared frame segment unavailable (name={handle.shm_name!r})"
                    )
                    return None
                if meta.get("kind") == "full_frame":
                    self._latest_full_frame = image
                    try:
                        self._latest_full_frame_ts = float(meta.get("time_stamp") or time.time())
                    except Exception:
                        self._latest_full_frame_ts = time.time()
                    return None
                frame = Frame()
                frame.source_id = meta.get("source_id")
                frame.frame_id = meta.get("frame_id")
                frame.connection_generation = meta.get("connection_generation", 0)
                frame.current_video_frame = meta.get("current_video_frame")
                frame.current_video_position = meta.get("current_video_position")
                frame.source_video_duration = meta.get("source_video_duration")
                frame.time_stamp = meta.get("time_stamp")
                frame.pts_ns = meta.get("pts_ns")
                frame.media_pts_sec = meta.get("media_pts_sec")
                frame.image = image
                return frame
            except Exception as exc:
                self._record_mp_frame_decode_error(f"{type(exc).__name__}: {exc}")
                return None
        return payload

    def _mark_finished_if_worker_stopped(self) -> None:
        """Mark source as finished when process-mode worker exited and queue is drained."""
        try:
            if self._mp_control is None:
                return
            if self.finished:
                return
            if self._mp_control.is_alive():
                return
            if not self._mp_control.output_empty():
                return
            self.finished = True
            self.is_working = False
            try:
                self.logger.info(
                    "Capture worker stopped and output queue drained; marking source as finished"
                )
            except Exception:
                pass
        except Exception:
            pass

    def start(self) -> None:
        """Start video capture threads and recording."""
        if self.execution_mode == EXEC_MODE_PROCESS and self._mp_control is not None:
            self.finished = False
            self.run_flag = True
            self._capture_dispatch_thread = threading.Thread(
                target=self._capture_dispatch_loop, daemon=True,
            )
            self._capture_dispatch_thread.start()
            return
        self._start_capture_threads()
        self._start_recording()

    def stop(self) -> None:
        """Stop capture threads and recording, cleanup queues."""
        self.run_flag = False
        self.stop_event.set()

        if self._mp_control is not None:
            try:
                # Keep source shutdown bounded: ProcessorBase stop timeout is 8s.
                # Capture stop path must complete faster to avoid container-level timeouts.
                self._mp_control.stop(timeout=2.0)
            except Exception:
                pass
            self._mp_control = None
            if self._capture_dispatch_thread is not None:
                try:
                    self._capture_dispatch_thread.join(timeout=1.0)
                except Exception:
                    pass
                self._capture_dispatch_thread = None
            self._cleanup_queue()
            try:
                self.logger.info(f"Capture (process mode) stopped for {self.source_names}")
            except Exception:
                pass
            return

        try:
            if self.recorder_manager:
                self.recorder_manager.stop()
        except Exception:
            pass
        for thread_attr in ("grab_thread", "retrieve_thread"):
            t = getattr(self, thread_attr, None)
            if t:
                try:
                    t.join(timeout=2.0)
                except Exception:
                    pass
            setattr(self, thread_attr, None)
        self._cleanup_queue()
        try:
            self.logger.info(f"Capture stopped for {self.source_names}, dropped_frames={self.dropped_frames}")
        except Exception:
            pass

    def force_stop(self) -> None:
        """Aggressive emergency stop used when normal stop exceeds timeout."""
        self.run_flag = False
        self.stop_event.set()
        try:
            if self._mp_control is not None:
                self._mp_control.stop(timeout=0.5)
        except Exception:
            pass
        self._mp_control = None
        try:
            if self._capture_dispatch_thread is not None:
                self._capture_dispatch_thread.join(timeout=0.2)
        except Exception:
            pass
        self._capture_dispatch_thread = None
        self._cleanup_queue()

    def set_params_impl(self) -> None:
        self.release()
        self.execution_mode = self.params.get('execution_mode', DEFAULT_EXECUTION_MODE)
        self.capture_config = CaptureConfig.from_dict(self.params.get('capture'))
        self.split_stream = self.params.get('split', False)
        self.num_split = self.params.get('num_split', None)
        self.src_coords = self.params.get('src_coords', None)
        self.source_ids = self.params.get('source_ids', None)
        self.desired_fps = self.params.get('desired_fps', None)
        self.source_names = self.params.get('source_names', self.source_ids)
        self.loop_play = self.params.get('loop_play', True)
        source_param = self.params.get('source', "")
        if source_param:
            self.source_type = CaptureDeviceType[source_param]
        else:
            self.source_type = CaptureDeviceType.NotSet
        self.source_address = self.params.get('camera', '')

        # For video files use standard Queue to keep strict frame order (avoid aggressive dropping)
        # DropOldestQueue remains for live sources to prefer fresh frames.
        # NOTE: frames_queue is always DropOldestQueue.
        # Раньше для VideoFile использовался стандартный Queue,
        # теперь тип очереди унифицирован, чтобы не было разнородных реализаций.

        if self.source_type == CaptureDeviceType.IpCamera:
            parsed = urlparse(self.source_address)
            self.username = parsed.username
            self.password = parsed.password
            # Remove only the authority's userinfo. Keep the explicit port and
            # IPv6 brackets: local RTSP servers and non-default camera ports
            # otherwise silently fall back to port 554.
            authority = parsed.netloc.rsplit("@", 1)[-1]
            replaced_url = parsed._replace(netloc=authority)
            self.pure_url = replaced_url.geturl()
            self.username = self.params.get('username', self.username)
            self.password = self.params.get('password', self.password)
            self.source_address = self.reconstruct_url(replaced_url, self.username, self.password)
        else:
            self.username = None
            self.password = None
            self.pure_url = None
        # Recording params
        try:
            rec_cfg = self.params.get('record', None)
            if isinstance(rec_cfg, dict):
                self.recording_params = RecordingParams.from_config({'record': rec_cfg})
        except Exception:
            self.recording_params = None

    def get_params_impl(self):
        params = dict()
        params['execution_mode'] = self.execution_mode
        params['split'] = self.split_stream
        params['num_split'] = self.num_split
        params['src_coords'] = self.src_coords
        params['source_ids'] = self.source_ids
        params['desired_fps'] = self.desired_fps
        params['source_names'] = self.source_names
        params['loop_play'] = self.loop_play
        params['source'] = self.source_type.name
        params['camera'] = self.source_address
        # CRITICAL: Save 'type' field to preserve VideoCaptureGStreamer vs VideoCaptureOpencv
        # Use class name from registry if available, otherwise use __class__.__name__
        # Prefer saved type from params if it was explicitly set
        if self.params and 'type' in self.params:
            params['type'] = self.params['type']
        else:
            # Use module id - factories are resolved through PluginRegistry
            params['type'] = self.__class__.__name__
        record_cfg = self._recording_config_dict()
        if record_cfg is not None:
            params['record'] = record_cfg
        return params

    def get_disconnects_info(self) -> list[tuple[str, datetime.datetime, bool]]:
        with self.conn_mutex:
            disconnects = copy.deepcopy(self.disconnects)
            self.disconnects.clear()
            return disconnects

    def get_reconnects_info(self) -> list[tuple[str, datetime.datetime, bool]]:
        with self.conn_mutex:
            reconnects = copy.deepcopy(self.reconnects)
            self.reconnects.clear()
            return reconnects

    def _camera_event_identity(self) -> str:
        """Stream name(s) for CameraEvent; never embed RTSP credentials."""
        from evileye.utils.camera_event_label import camera_event_identity

        return camera_event_identity(
            source_names=getattr(self, "source_names", None),
            address=getattr(self, "source_address", None) or (self.params or {}).get("camera"),
        )

    def get_capture_health(self) -> dict:
        """Return persistent connection counters without consuming event queues."""
        with self.conn_mutex:
            transition = copy.deepcopy(self._last_connection_transition)
            teardown_pending_since = getattr(self, '_reconnect_release_started_at', None)
            pipeline_abandoned = bool(getattr(self, '_pipeline_null_abandoned', False))
            # A source is not healthy while native teardown is still running or was abandoned mid-NULL.
            working = bool(self.is_working) and teardown_pending_since is None and not pipeline_abandoned
            last_sample = float(getattr(self, "_last_sample_wall_ts", 0.0) or 0.0)
            # Time spent inside the teardown budget is not an outage. The down
            # clock starts when that budget is abandoned, not at the first RTSP error.
            down_since = getattr(self, "_capture_down_since", None)
            if teardown_pending_since is not None:
                down_since = None
            return {
                "working": working,
                "teardown_pending_since": teardown_pending_since,
                "last_sample_wall_ts": last_sample or None,
                "capture_down_since": down_since,
                "disconnect_count": self._disconnect_count,
                "reconnect_count": self._reconnect_count,
                "backend_connection_generation": (
                    self._mp_backend_connection_generation
                    if self.execution_mode == EXEC_MODE_PROCESS
                    else self._reconnect_count
                ),
                "last_transition": transition,
                "dropped_frames": int(self.dropped_frames),
            }

    def _record_disconnect(self, timestamp: datetime.datetime | None = None) -> None:
        ts = timestamp or datetime.datetime.now()
        identity = self._camera_event_identity()
        with self.conn_mutex:
            self.disconnects.append((identity, ts, self.is_working))
            self._disconnect_count += 1
            self._last_connection_transition = {
                "kind": "disconnect",
                "timestamp": ts.isoformat(),
            }
        self._notify_subscribers()

    def _record_reconnect(self, timestamp: datetime.datetime | None = None) -> None:
        ts = timestamp or datetime.datetime.now()
        identity = self._camera_event_identity()
        with self.conn_mutex:
            self.reconnects.append((identity, ts, self.is_working))
            self._reconnect_count += 1
            self._last_connection_transition = {
                "kind": "reconnect",
                "timestamp": ts.isoformat(),
            }
        self._notify_subscribers()

    @staticmethod
    def reconstruct_url(url_parsed_info: ParseResult, username: str | None, password: str | None) -> str:
        processed_username = username if (username and username != "") else None
        processed_password = password if (password and password != "") else None
        if not processed_password and not processed_username:
            return url_parsed_info.geturl()

        # Keep the original host authority intact. Rebuilding it from .hostname
        # drops both non-default ports and IPv6 brackets.
        authority = url_parsed_info.netloc.rsplit("@", 1)[-1]
        userinfo = processed_username or ""
        if processed_password is not None:
            userinfo = f"{userinfo}:{processed_password}"
        reconstructed_url = url_parsed_info._replace(
            netloc=f"{userinfo}@{authority}"
        )
        return reconstructed_url.geturl()

    def get_ip_camera_init_hint(self, last_error: Exception | str | None = None) -> str:
        """Return a human-readable hint for common RTSP configuration mistakes.

        Hints are attached only when the failure looks RTSP/GStreamer-related,
        so filesystem/import bugs are not misdiagnosed as bad camera URLs.
        """
        if self.source_type != CaptureDeviceType.IpCamera:
            return ""

        if last_error is not None:
            err_name = type(last_error).__name__ if isinstance(last_error, BaseException) else ""
            err_text = f"{err_name}: {last_error}".lower()
            non_rtsp_markers = (
                "permission denied",
                "not defined",
                "not writable",
                "recordingfilesystem",
                "no such file",
                "read-only",
                "disk quota",
                "nameerror",
                "filesystem",
            )
            if any(tok in err_text for tok in non_rtsp_markers):
                return ""
            rtsp_markers = (
                "rtsp",
                "gst",
                "pipeline",
                "candidate",
                "appsink",
                "unauthorized",
                "401",
                "403",
                "timeout",
                "connection refused",
                "connection reset",
                "not-negotiated",
                "could not connect",
            )
            if not any(tok in err_text for tok in rtsp_markers):
                return ""

        hints: list[str] = []
        try:
            parsed = urlparse(self.source_address or "")
        except Exception:
            parsed = None

        has_username = bool(getattr(self, "username", None))
        has_password = bool(getattr(self, "password", None))
        has_credentials = has_username and has_password

        if not has_credentials:
            hints.append(
                "RTSP source is configured without username/password. "
                "If the camera requires authentication, add `username` and `password` to the source config "
                "or create `credentials.json` with credentials for this camera."
            )

        try:
            path = (parsed.path or "") if parsed is not None else ""
            if path in {"", "/"}:
                if last_error is not None and "250" in err_text:
                    hints.append(
                        "The RTSP server returned status 250 during pipeline startup. "
                        "Check the camera-specific stream URI, supported transport, and codec."
                    )
                else:
                    hints.append(
                        "RTSP URL points to the server root. Some cameras require a "
                        "device-specific stream path; verify the URI and playback support."
                    )
        except Exception:
            pass

        return " ".join(hints)

    def subscribe(self, *subscribers):
        self.subscribers = list(subscribers)

    def _process_frame_metadata(self, frame_read: bool) -> None:
        """Update frame counters and positions after frame retrieval.
        
        Args:
            frame_read: Whether the frame was successfully read
        """
        if not frame_read:
            return

        if self.source_type == CaptureDeviceType.VideoFile:
            if self.video_current_frame is None:
                self.video_current_frame = 0
            else:
                self.video_current_frame += 1
            if self.source_fps and self.source_fps > 0.0:
                self.video_current_position = (self.video_current_frame * 1000.0) / self.source_fps
        elif self.source_type == CaptureDeviceType.IpCamera:
            self.last_frame_time = datetime.datetime.now()

    def _create_capture_image(
            self,
            image: np.ndarray,
            frame_id: int,
            timestamp: float,
            source_id: int,
            current_video_frame: int | None = None,
            current_video_position: float | None = None,
            pts_ns: int | None = None,
            media_pts_sec: float | None = None,
    ) -> CaptureImage:
        """Create a CaptureImage object with metadata.
        
        Args:
            image: Image data (numpy array)
            frame_id: Frame ID counter value
            timestamp: Timestamp in seconds
            source_id: Source ID for this frame
            current_video_frame: Current video frame number (for video files)
            current_video_position: Current video position in milliseconds (for video files)
            
        Returns:
            CaptureImage instance with all metadata set
        """
        capture_image = CaptureImage()
        capture_image.image = image
        capture_image.frame_id = frame_id
        capture_image.connection_generation = self._reconnect_count
        capture_image.time_stamp = timestamp
        capture_image.source_id = source_id
        capture_image.current_video_frame = current_video_frame if current_video_frame is not None else self.video_current_frame
        capture_image.current_video_position = current_video_position if current_video_position is not None else self.video_current_position
        capture_image.source_video_duration = self.video_duration
        capture_image.pts_ns = pts_ns
        capture_image.media_pts_sec = media_pts_sec
        return capture_image

    def _pts_clock_fields(self, pts_ns: int | None) -> tuple[int | None, float | None]:
        from evileye.core.frame_pts import media_pts_sec, valid_pts_ns

        if not valid_pts_ns(pts_ns):
            return None, None
        pts_int = int(pts_ns)
        if getattr(self, "_first_pts_ns", None) is None:
            self._first_pts_ns = pts_int
        first = self._first_pts_ns
        if first is None:
            return pts_int, None
        return pts_int, media_pts_sec(pts_int, first)

    def _handle_split_stream(
            self,
            src_image: any,
            frame_id: int,
            timestamp: float,
            current_video_frame: int | None = None,
            current_video_position: float | None = None,
            pts_ns: int | None = None,
            media_pts_sec: float | None = None,
    ) -> list[CaptureImage]:
        """Handle split stream processing - create multiple CaptureImage objects from single frame.
        
        Args:
            src_image: Source image to split
            frame_id: Frame ID counter value
            timestamp: Timestamp in seconds
            current_video_frame: Current video frame number (for video files)
            current_video_position: Current video position in milliseconds (for video files)
            
        Returns:
            List of CaptureImage objects, one for each split region
        """
        captured_images: list[CaptureImage] = []

        if not self.split_stream or not self.src_coords or not self.num_split:
            return captured_images

        # Throttled stash of the uncropped frame for web split-editor preview.
        try:
            now = time.time()
            last = float(getattr(self, "_latest_full_frame_ts", 0.0) or 0.0)
            if (now - last) >= 0.5:
                self._latest_full_frame = src_image.copy()
                self._latest_full_frame_ts = now
        except Exception:
            pass

        for stream_cnt in range(self.num_split):
            if stream_cnt >= len(self.src_coords):
                continue

            # Extract region coordinates
            x, y, w, h = self.src_coords[stream_cnt]
            x, y, w, h = int(x), int(y), int(w), int(h)

            # Copy is necessary: extracted region must be independent from source image
            # Source image may be reused/modified, and split regions need to persist independently
            region = src_image[y:y + h, x:x + w].copy()

            # Get source ID for this split
            source_id = self.source_ids[stream_cnt] if self.source_ids and stream_cnt < len(
                self.source_ids) else stream_cnt

            # Create CaptureImage for this split region
            capture_image = self._create_capture_image(
                image=region,
                frame_id=frame_id,
                timestamp=timestamp,
                source_id=source_id,
                current_video_frame=current_video_frame,
                current_video_position=current_video_position,
                pts_ns=pts_ns,
                media_pts_sec=media_pts_sec,
            )
            captured_images.append(capture_image)

        return captured_images

    def _cleanup_queue(self) -> None:
        """Clear all frames from the queue.
        
        This method is called when stopping capture to ensure no stale frames remain.
        """
        if not self.run_flag:
            # frames_queue всегда DropOldestQueue, у неё есть clear()
            self.frames_queue.clear()

    def _calculate_sleep_seconds(
            self,
            elapsed_seconds: float,
            fps: float | None = None,
            source_type: CaptureDeviceType | None = None
    ) -> float:
        """Calculate sleep interval based on FPS and elapsed time.
        
        Args:
            elapsed_seconds: Time elapsed during frame processing
            fps: Frames per second (uses source_fps if None)
            source_type: Source type (uses self.source_type if None)
            
        Returns:
            Sleep interval in seconds
        """
        if fps is None:
            fps = self.source_fps
        if source_type is None:
            source_type = self.source_type

        if fps and fps > 0:
            fps_multiplier = CaptureConstants.FPS_MULTIPLIER_IP_CAMERA if source_type == CaptureDeviceType.IpCamera else CaptureConstants.FPS_MULTIPLIER_DEFAULT
            sleep_seconds = 1.0 / (fps_multiplier * fps) - elapsed_seconds
            if sleep_seconds <= 0.0:
                sleep_seconds = self.capture_config.min_sleep_seconds
        else:
            sleep_seconds = self.capture_config.default_sleep_seconds

        return sleep_seconds

    # @abstractmethod
    # def _capture_frames(self):
    #     pass

    @abstractmethod
    def get_frames_impl(self) -> list[CaptureImage]:
        pass

    @abstractmethod
    def _grab_frames(self):
        pass

    @abstractmethod
    def _retrieve_frames(self):
        pass
