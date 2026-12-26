"""Memory admission and Linux owner leases for frame IPC.

The lease, not a match on Python's generic psm_ prefix, identifies an EvilEye
session. One locked file per allocating process covers all its transports.
No directory walks, syscalls or reservations on a pooled frame's hot path.
"""

from __future__ import annotations

import atexit
import errno
import logging
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import threading
import time


_LINUX = sys.platform.startswith("linux")
_SHM_DIR = Path("/dev/shm")
_LEASE = re.compile(r"\.(evileye_frame_v1_([1-9][0-9]{0,9})_[0-9a-f]{32})\.owner")
_SEGMENT = re.compile(r"(evileye_frame_v1_[1-9][0-9]{0,9}_[0-9a-f]{32})_[0-9a-f]{16}")
_MIB = 1024 * 1024
_logger = logging.getLogger(__name__)


class FrameCapacityError(RuntimeError):
    """Transient frame admission failure. Drop this input, then retry later."""


def _limit(key: str, default: int) -> int:
    try:
        value = int(os.environ.get(key, default))
        return value if value >= 0 else default
    except ValueError:
        return default


class FrameMemoryBudget:
    """All active and pooled allocations of a process share one byte budget."""

    def __init__(self) -> None:
        self.limit = _limit("EVILEYE_SHM_MAX_BYTES", 2048 * _MIB)
        self.idle_limit = min(self.limit, _limit(
            "EVILEYE_SHM_POOL_MAX_BYTES", min(256 * _MIB, self.limit // 4)
        ))
        self._lock = threading.Lock()
        self._used = self._idle = self._peak = 0

    def acquire(self, size: int) -> None:
        with self._lock:
            if self._used + size > self.limit:
                raise FrameCapacityError(
                    f"frame SHM budget exceeded: requested={size} used={self._used} limit={self.limit}"
                )
            self._used += size
            self._peak = max(self._used, self._peak)

    def park(self, size: int) -> bool:
        with self._lock:
            if self._idle + size > self.idle_limit:
                return False
            self._idle += size
            return True

    def reuse(self, size: int) -> None:
        with self._lock:
            self._idle -= size

    def release(self, size: int, *, idle: bool = False) -> None:
        with self._lock:
            self._used -= size
            if idle:
                self._idle -= size

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "process_bytes": self._used, "process_peak_bytes": self._peak,
                "process_idle_bytes": self._idle, "process_limit_bytes": self.limit,
                "process_idle_limit_bytes": self.idle_limit,
            }


PROCESS_BUDGET = FrameMemoryBudget()


def reserve_pages(shm, size: int) -> None:
    """On tmpfs ftruncate and mmap can succeed even when writing would SIGBUS."""
    if not _LINUX:
        return
    # CPython exposes the shm_open descriptor only on POSIX. Fail closed if
    # another interpreter/filesystem cannot reserve the backing pages.
    fd = getattr(shm, "_fd", -1)
    if fd < 0 or not hasattr(os, "posix_fallocate"):
        raise FrameCapacityError("frame SHM page reservation is unavailable")
    fs = os.fstatvfs(fd)
    headroom = _limit("EVILEYE_SHM_MIN_FREE_BYTES", min(64 * _MIB, fs.f_blocks * fs.f_frsize // 20))
    available = fs.f_bavail * fs.f_frsize
    if available < size + headroom:
        raise OSError(errno.ENOSPC, f"frame SHM requested={size} free={available} reserve={headroom}")
    # The free-space check is advisory. fallocate catches races with other
    # writers and is mandatory even if there is ample reported free space.
    os.posix_fallocate(fd, 0, size)


def _is_private_file(info: os.stat_result) -> bool:
    return (
        stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
        and info.st_nlink == 1 and not (info.st_mode & 0o077)
    )


def _remove_session(lease: Path, prefix: str) -> int:
    """Called only while holding this session's exclusive lease."""
    removed = 0
    complete = True
    # Enumerate after taking the lock. Otherwise the owner could allocate
    # another segment and crash between enumeration and our liveness check.
    for path in _SHM_DIR.glob(prefix + "_*"):
        if not _SEGMENT.fullmatch(path.name):
            continue
        try:
            if _is_private_file(path.lstat()):
                path.unlink()
                removed += 1
        except FileNotFoundError:
            pass
        except OSError:
            complete = False
    if complete:
        lease.unlink(missing_ok=True)
    return removed


def collect_orphaned_frames() -> int:
    """Reclaim only dead owners' locked namespaces, never arbitrary psm_*."""
    if not _LINUX:
        return 0
    import fcntl

    removed = 0
    for path in _SHM_DIR.glob(".evileye_frame_v1_*.owner"):
        match = _LEASE.fullmatch(path.name)
        if not match:
            continue
        try:
            try:
                os.kill(int(match[2]), 0)
                continue  # Live or reused PID. Err on the side of keeping it.
            except ProcessLookupError:
                pass
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                info = os.fstat(fd)
                if _is_private_file(info) and os.path.samestat(info, path.lstat()):
                    removed += _remove_session(path, match[1])
            finally:
                os.close(fd)
        except (OSError, OverflowError):
            continue  # Busy, inaccessible, invalid PID or concurrently reaped.
    if removed:
        _logger.info("Reclaimed %d orphaned EvilEye frame segments", removed)
    return removed


_owner_lock = threading.Lock()
_owner_pid = 0
_prefix = ""
_last_sweep = float("-inf")


def _finish_owner(pid: int, prefix: str, path: Path, fd: int) -> None:
    if os.getpid() != pid:
        return
    try:
        _remove_session(path, prefix)
    finally:
        os.close(fd)


def _sweep_if_due() -> None:
    global _last_sweep
    now = time.monotonic()
    if now - _last_sweep >= 30:
        _last_sweep = now
        try:
            collect_orphaned_frames()
        except OSError:
            _logger.warning("Cannot inspect EvilEye frame leases", exc_info=True)


def segment_name() -> str | None:
    """Lazy startup for allocators. Attach-only workers need no lease."""
    if not _LINUX:
        return None
    global _owner_pid, _prefix
    pid = os.getpid()
    if _owner_pid != pid:
        import fcntl
        with _owner_lock:
            if _owner_pid != pid:
                _sweep_if_due()
                prefix = f"evileye_frame_v1_{pid}_{secrets.token_hex(16)}"
                path = _SHM_DIR / f".{prefix}.owner"
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if not os.path.samestat(os.fstat(fd), path.lstat()):
                        raise OSError(errno.ESTALE, "frame owner lease changed")
                    atexit.register(_finish_owner, pid, prefix, path, fd)
                    _prefix, _owner_pid = prefix, pid
                except BaseException:
                    os.close(fd)
                    raise
    return f"{_prefix}_{secrets.token_hex(8)}"


def sweep_on_pressure() -> None:
    if _LINUX:
        with _owner_lock:
            _sweep_if_due()
