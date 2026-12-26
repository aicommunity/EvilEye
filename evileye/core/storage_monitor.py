"""Manage the lifetime and telemetry of the recording retention worker."""
from __future__ import annotations

import os
import threading
import time
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path

from evileye.core.logger import get_module_logger
from evileye.core.stream_retention import (
    Policy,
    normalize_config,
    run_cycle,
    volume_status,
)


class StorageMonitor:
    """One loop per controller, with a cross-process lease per archive."""

    def __init__(self, image_dir: str, config: dict | None = None):
        self.logger = get_module_logger("storage_monitor")
        self.image_dir = Path(image_dir).resolve()
        cfg = normalize_config(config or {})
        self.enabled = cfg.get("enabled", True)
        self.check_interval_seconds = max(1, int(cfg.get("check_interval_seconds", 300)))
        self.initial_delay_seconds = max(0, float(cfg.get("initial_delay_seconds", os.environ.get(
            "EVILEYE_STORAGE_INITIAL_DELAY_SEC", "0"))))
        self.stop_timeout_seconds = float(os.environ.get("EVILEYE_STORAGE_MONITOR_STOP_TIMEOUT_SEC", "20"))
        self.mount = cfg.get("required_mount")
        self.conflicts = list(cfg.get("conflicts", []))
        self.retention_days = cfg["retention_days"]
        self.policy = Policy(
            days=self.retention_days.get("streaming_video", 30),
            reserve=float(cfg.get("min_free_space_percent", 10)),
            apply=cfg.get("mode") == "apply" and not self.conflicts,
            segment_seconds=float(cfg.get("segment_length_sec", 1800)),
            grace=float(cfg.get("active_file_age_seconds", 120)),
            limit=int(cfg.get("max_files_per_cycle", 500)),
            seconds=float(cfg.get("max_cleanup_seconds", 120)),
        )
        self.active_file_age_seconds = self.policy.grace
        self.dir_size_cache_ttl_seconds = float(cfg.get("dir_size_cache_ttl_seconds", 60))
        self._last_status = {}
        self._blocked_at_free = None
        self._lifecycle = threading.Lock()
        self._stop_event = threading.Event()
        self._monitor_thread: threading.Thread | None = None
        self._dir_size_cache_bytes: int | None = None
        self._dir_size_cache_time = 0.0
        self._newest_streaming_files = {}
        self.logger.info("StorageMonitor initialized for directory: %s (%s)", self.image_dir,
                         "apply" if self.policy.apply else "preview")
        if self.conflicts:
            self.logger.warning("Storage conflicts, preview only: %s", self.conflicts)

    def start(self) -> None:
        with self._lifecycle:
            if not self.enabled or (self._monitor_thread and self._monitor_thread.is_alive()):
                return
            self._stop_event.clear()
            self._monitor_thread = threading.Thread(
                target=self._monitor_loop, daemon=True, name="StorageMonitor"
            )
            self._monitor_thread.start()
            self.logger.info("Storage monitor started")

    def get_runtime_stats(self) -> dict:
        return {**self._last_status, "enabled": self.enabled,
                "running": bool(self._monitor_thread and self._monitor_thread.is_alive()),
                "conflicts": self.conflicts, "path": str(self.image_dir),
                "target_days": self.policy.days, "reserve_percent": self.policy.reserve,
                "mode": "apply" if self.policy.apply else "preview"}

    def preflight(self) -> dict:
        info = volume_status(self.image_dir, self.mount)
        self._last_status = {**info, "degraded": not info["writable"] or bool(self.conflicts)}
        return info

    def stop(self) -> None:
        with self._lifecycle:
            self._stop_event.set()
            thread = self._monitor_thread
            if thread and thread is not threading.current_thread():
                thread.join(timeout=self.stop_timeout_seconds)
                if thread.is_alive():
                    self.logger.warning("Storage monitor did not stop in time")

    def _monitor_loop(self) -> None:
        if self._stop_event.wait(self.initial_delay_seconds):
            return
        while not self._stop_event.is_set():
            try:
                if self._blocked_at_free is not None:
                    free = volume_status(self.image_dir, self.mount)["free_bytes"]
                    if free <= self._blocked_at_free:
                        self._last_status = {**self._last_status, "free_bytes": free, "degraded": True,
                                             "checked_at": time.time()}
                        if self._stop_event.wait(self.check_interval_seconds):
                            return
                        continue
                    self._blocked_at_free = None
                status = run_cycle(self.image_dir, self.policy, mount=self.mount,
                                   stop=self._stop_event.is_set)
                if status.get("no_space_reclaimed"):
                    self._blocked_at_free = status["free_bytes"]
                status["degraded"] = bool(self.conflicts or status.get("errors") or
                                          status.get("reserve_unmet") or not status["writable"])
                self._last_status = status
                self.logger.info("Storage cycle: %s", status)
            except BlockingIOError:
                self._last_status = {"another_owner": True}
            except (OSError, ValueError, RuntimeError) as exc:
                self._last_status = {"degraded": True, "error": str(exc), "checked_at": time.time()}
                self.logger.warning("Storage check failed: %s", exc)
            if self._stop_event.wait(self.check_interval_seconds):
                return

    # Legacy flat layouts used by offline maintenance. Never run these helpers
    # from the continuous video worker or descend into metadata directories.
    def _begin_cleanup_cycle(self):
        self._deadline = time.monotonic() + self.policy.seconds
        self._remaining = self.policy.limit
        self._refresh_newest_streaming_files()

    def _delete_legacy_images_by_date(self, retention_days: int, now: datetime) -> None:
        root = self.image_dir / "images"
        if retention_days <= 0 or root.is_symlink() or not root.is_dir():
            return
        for day in root.iterdir():
            try:
                if day.is_symlink() or datetime.strptime(day.name, "%Y_%m_%d") >= now - timedelta(days=retention_days):
                    continue
            except ValueError:
                continue
            self._delete_oldest_files(day)
            if day.is_dir() and not any(day.iterdir()):
                day.rmdir()

    def _delete_oldest_files(self, base_dir: Path, check_constraints: bool = False) -> tuple[int, int]:
        if (check_constraints or not base_dir.is_dir() or base_dir.is_symlink()
                or not base_dir.resolve().is_relative_to(self.image_dir)):
            return 0, 0
        streams = base_dir.parent == self.image_dir / "Streams"
        if not streams and base_dir != self.image_dir / "Detections" and base_dir.parent != self.image_dir / "images":
            return 0, 0
        count = size = 0
        for path in sorted(base_dir.iterdir(), key=lambda p: p.lstat().st_mtime):
            if self._remaining <= 0 or time.monotonic() >= self._deadline or self._stop_event.is_set():
                break
            if (path.is_symlink() or not path.is_file() or self._is_file_active(path)
                    or path.suffix.lower() not in ({".mp4"} if streams else {".jpg", ".jpeg"})
                    or Path(str(path) + ".keep").exists()):
                continue
            size += path.stat().st_size
            path.unlink()
            count += 1
            self._remaining -= 1
        self._dir_size_cache_bytes = None
        return count, size

    def _refresh_newest_streaming_files(self) -> None:
        self._newest_streaming_files = {}
        for folder in (self.image_dir / "Streams").glob("*"):
            if not folder.is_symlink() and folder.is_dir():
                self._newest_streaming_files[folder] = max(
                    (p.stat().st_mtime for p in folder.glob("*.mp4")), default=0)

    def _is_file_active(self, file_path: Path) -> bool:
        mtime = file_path.stat().st_mtime
        return time.time() - mtime < self.policy.grace or mtime == self._newest_streaming_files.get(file_path.parent)

    def _get_dir_size(self, directory: Path, force_refresh: bool = False) -> int:
        now = time.time()
        if (
            not force_refresh
            and self._dir_size_cache_bytes is not None
            and now - self._dir_size_cache_time < self.dir_size_cache_ttl_seconds
        ):
            return self._dir_size_cache_bytes

        total_size = 0
        try:
            for file_path in self._iter_files(directory):
                try:
                    total_size += file_path.stat().st_size
                except (OSError, PermissionError):
                    pass
        except OSError as e:
            self.logger.debug(f"Error calculating directory size: {e}")

        self._dir_size_cache_bytes = total_size
        self._dir_size_cache_time = now
        return total_size

    def _iter_files(self, base_dir: Path) -> Iterator[Path]:
        if not base_dir.exists():
            return
        for root, _, files in os.walk(base_dir):
            if self._stop_event.is_set():
                return
            for name in files:
                yield Path(root) / name
