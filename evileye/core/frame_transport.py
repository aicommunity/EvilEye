from __future__ import annotations

import os
import time
from dataclasses import dataclass
from multiprocessing import shared_memory
from threading import Lock
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from .frame_memory import (
    PROCESS_BUDGET, FrameCapacityError, FrameMemoryBudget,
    reserve_pages, segment_name, sweep_on_pressure,
)


@dataclass(frozen=True)
class FrameHandle:
    frame_id: int
    shm_name: str
    shape: Tuple[int, ...]
    dtype: str
    stride: Tuple[int, ...]
    timestamp: float
    generation: int = 0


def _pool_max_free_default() -> int:
    try:
        return max(0, int(os.getenv("EVILEYE_SHM_POOL_MAX_FREE", "16")))
    except ValueError:
        return 16


class SharedFrameTransport:
    """Simple shared-memory transport for frame descriptors.

    With ``pool_segments=True`` released segments are kept mapped and reused
    for later ``alloc_frame`` calls instead of being unlinked and recreated
    per frame (TD-PS-D2): the per-frame ``SharedMemory(create=True)`` syscall
    pair and the two extra copies of allocator churn disappear; only the
    unavoidable pixel copy into the segment remains. Reuse is safe because the
    caller releases a handle only after the consumer is done with the segment
    (request completion / worker envelope received).
    """

    def __init__(
        self, pool_segments: bool = False, pool_max_free: Optional[int] = None,
        *, budget: FrameMemoryBudget = PROCESS_BUDGET,
    ):
        self._segments: Dict[str, tuple[shared_memory.SharedMemory, FrameHandle]] = {}
        self._transferred: set[str] = set()
        self._budget = budget
        self._generation = 0
        self._retry_after = 0.0
        self._failures = self._reused = 0
        self._active_bytes = self._idle_bytes = 0
        self._lock = Lock()
        self._pool_enabled = bool(pool_segments)
        self._pool_max_free = (
            _pool_max_free_default() if pool_max_free is None else max(0, int(pool_max_free))
        )
        # Idle segments available for reuse, keyed by (shape, dtype).
        self._free_segments: Dict[Tuple[Tuple[int, ...], str], List[shared_memory.SharedMemory]] = {}

    def _allocate(self, size: int) -> shared_memory.SharedMemory:
        if self._retry_after > time.monotonic():
            raise FrameCapacityError("frame SHM allocation cooling down")
        try:
            self._budget.acquire(size)
        except FrameCapacityError:
            if not self._idle_bytes:
                raise
            self._clear_pool()
            self._budget.acquire(size)
        shm = None
        try:
            shm = shared_memory.SharedMemory(name=segment_name(), create=True, size=size)
            reserve_pages(shm, size)
            return shm
        except BaseException as exc:
            if shm is not None:
                self._close_quietly(shm)
            self._budget.release(size)
            if isinstance(exc, (OSError, MemoryError, FrameCapacityError)):
                self._clear_pool()
                sweep_on_pressure()
                self._retry_after = time.monotonic() + 0.25
                raise FrameCapacityError(f"cannot reserve {size} frame SHM bytes: {exc}") from exc
            raise

    def alloc_frame(self, image: np.ndarray, frame_id: int, timestamp: float) -> FrameHandle:
        arr = np.ascontiguousarray(image)
        if not arr.nbytes or arr.dtype.hasobject:
            raise ValueError("frame must be a non-empty numeric array")
        key = (arr.shape, str(arr.dtype))
        # A concurrent shutdown must not unmap a segment while numpy is
        # copying into it. Other transports can still copy independently.
        with self._lock:
            free = self._free_segments.get(key)
            if free:
                shm = free.pop()
                self._budget.reuse(shm.size)
                self._idle_bytes -= shm.size
                self._reused += 1
            else:
                try:
                    shm = self._allocate(arr.nbytes)
                except FrameCapacityError:
                    self._failures += 1
                    raise
            try:
                np.ndarray(arr.shape, dtype=arr.dtype, buffer=shm.buf)[...] = arr
                self._generation += 1
                handle = FrameHandle(
                    frame_id=frame_id, shm_name=shm.name, shape=arr.shape, dtype=key[1],
                    stride=arr.strides, timestamp=float(timestamp), generation=self._generation,
                )
                self._segments[shm.name] = (shm, handle)
                self._active_bytes += shm.size
                return handle
            except BaseException:
                self._close_quietly(shm)
                self._budget.release(shm.size)
                raise

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "active_segments": len(self._segments), "active_bytes": self._active_bytes,
                "idle_bytes": self._idle_bytes, "reuse_count": self._reused,
                "capacity_drops": self._failures, **self._budget.stats(),
            }

    @staticmethod
    def _close_quietly(shm: shared_memory.SharedMemory) -> None:
        try:
            shm.close()
        except Exception:
            pass
        try:
            shm.unlink()
        except Exception:
            pass

    def get_frame_view(self, handle: FrameHandle) -> np.ndarray:
        shm = shared_memory.SharedMemory(name=handle.shm_name)
        try:
            view = np.ndarray(handle.shape, dtype=np.dtype(handle.dtype), buffer=shm.buf)
            return np.array(view, copy=True)
        finally:
            try:
                shm.close()
            except Exception:
                pass

    def relinquish_frame(self, handle: FrameHandle) -> None:
        """Mark a frame as transferred while keeping the creator mapping open.

        Windows removes a named shared-memory object after its last handle closes,
        even if a consumer has not opened the name yet. Keep the creator handle
        pinned until the consumer acknowledges the transfer; then call
        ``release_frame`` (or ``release_all_owned``). The consumer unlinks the name.
        """
        with self._lock:
            entry = self._segments.get(handle.shm_name)
            if entry is not None and entry[1] == handle:
                self._transferred.add(handle.shm_name)

    def consume_frame(self, handle: FrameHandle) -> Optional[np.ndarray]:
        """Copy pixels from a foreign handle and unlink the segment (IPC consumer).

        Returns ``None`` when the SHM segment is missing or empty so callers can
        drop the frame instead of feeding a zero-size array into OpenCV/YOLO.
        """
        try:
            shm = shared_memory.SharedMemory(name=handle.shm_name)
        except FileNotFoundError:
            return None
        try:
            view = np.ndarray(
                handle.shape, dtype=np.dtype(handle.dtype), buffer=shm.buf
            )
            image = np.array(view, copy=True)
        finally:
            try:
                shm.unlink()
            except FileNotFoundError:
                pass
            try:
                shm.close()
            except Exception:
                pass
        if image is None or getattr(image, "size", 0) == 0:
            return None
        return image

    def release_frame(self, handle: FrameHandle) -> None:
        with self._lock:
            entry = self._segments.get(handle.shm_name)
            if entry is None or entry[1] != handle:
                # Duplicate, foreign, or late ACK for a previous pool generation.
                return
            shm, _ = self._segments.pop(handle.shm_name)
            self._active_bytes -= shm.size
            transferred = handle.shm_name in self._transferred
            self._transferred.discard(handle.shm_name)
            if self._pool_enabled and not transferred and self._pool_max_free:
                key = (handle.shape, handle.dtype)
                if (len(self._free_segments.get(key, ())) < self._pool_max_free
                        and self._budget.park(shm.size)):
                    self._free_segments.setdefault(key, []).append(shm)
                    self._idle_bytes += shm.size
                    return
        self._close_quietly(shm)
        self._budget.release(shm.size)

    def _clear_pool(self) -> None:
        for segments in self._free_segments.values():
            for shm in segments:
                self._close_quietly(shm)
        self._free_segments.clear()
        self._budget.release(self._idle_bytes, idle=True)
        self._idle_bytes = 0

    def release_all_owned(self) -> None:
        """Close and unlink all segments owned by this transport instance."""
        with self._lock:
            self._clear_pool()
            for shm, _ in self._segments.values():
                self._close_quietly(shm)
            self._segments.clear()
            self._transferred.clear()
            self._budget.release(self._active_bytes)
            self._active_bytes = 0


def materialize_payload_item(
        item: Any,
        transport: Optional[SharedFrameTransport] = None,
) -> Any:
    """Resolve FrameHandle to ndarray; pass through other items."""
    if not isinstance(item, FrameHandle):
        return item
    tr = transport or SharedFrameTransport()
    try:
        return tr.get_frame_view(item)
    except Exception:
        return None


def materialize_payload_list(
        data: List[Any],
        transport: Optional[SharedFrameTransport] = None,
) -> List[Any]:
    """Materialize a list of queue payloads that may contain FrameHandle entries."""
    return [materialize_payload_item(x, transport) for x in data]
