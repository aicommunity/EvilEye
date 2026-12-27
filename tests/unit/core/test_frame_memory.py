"""Frame admission, accounting, ACK races and Linux crash recovery."""

import errno
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from evileye.core import frame_memory as memory, frame_transport as transport
from evileye.core.frame_memory import FrameCapacityError, FrameMemoryBudget
from evileye.core.frame_transport import SharedFrameTransport


@pytest.fixture
def budget(monkeypatch):
    monkeypatch.setenv("EVILEYE_SHM_MAX_BYTES", "128")
    monkeypatch.setenv("EVILEYE_SHM_POOL_MAX_BYTES", "64")
    return FrameMemoryBudget()


def test_shared_budget_across_transports_and_resolution_change(budget):
    a = SharedFrameTransport(pool_segments=True, budget=budget)
    b = SharedFrameTransport(pool_segments=True, budget=budget)
    image = np.zeros((8, 8), dtype=np.uint8)
    try:
        first = a.alloc_frame(image, 0, 0)
        second = b.alloc_frame(image, 0, 0)
        with pytest.raises(FrameCapacityError):
            a.alloc_frame(image, 1, 1)
        assert a.stats()["capacity_drops"] == 1
        assert a.stats()["active_bytes"] == 64
        assert b.stats()["process_bytes"] == 128
        a.release_frame(first)
        b.release_frame(second)
        assert a.stats()["process_idle_bytes"] == 64
        assert b.stats()["idle_bytes"] == 0
        # A new shape can reclaim this transport's idle pool to make room.
        bigger = a.alloc_frame(np.zeros((12, 8), dtype=np.uint8), 2, 2)
        assert a.stats()["process_bytes"] == 96
        a.release_frame(bigger)
    finally:
        a.release_all_owned()
        b.release_all_owned()
    assert budget.stats()["process_bytes"] == 0
    assert budget.stats()["process_idle_bytes"] == 0
    assert budget.stats()["process_peak_bytes"] == 128


def test_late_ack_and_foreign_release_leave_reused_frame_intact(budget):
    tr = SharedFrameTransport(pool_segments=True, budget=budget)
    peer = SharedFrameTransport(budget=budget)
    image = np.ones((8, 8), dtype=np.uint8)
    try:
        first = tr.alloc_frame(image, 1, 0)
        tr.release_frame(first)
        tr.release_frame(first)
        second = tr.alloc_frame(image * 2, 1, 0)
        assert first.shm_name == second.shm_name
        assert first.generation != second.generation
        tr.release_frame(first)
        peer.release_frame(second)
        assert tr.stats()["active_bytes"] == 64
        np.testing.assert_array_equal(peer.get_frame_view(second), image * 2)
        tr.relinquish_frame(second)
        np.testing.assert_array_equal(peer.consume_frame(second), image * 2)
        tr.release_frame(second)
        assert tr.stats()["process_bytes"] == 0
    finally:
        tr.release_all_owned()


def test_pool_reuses_reservation_and_stop_reclaims_lost_ack(monkeypatch, budget):
    reservations = []
    reserve = transport.reserve_pages

    def observe(shm, size):
        reservations.append(size)
        reserve(shm, size)

    monkeypatch.setattr(transport, "reserve_pages", observe)
    image = np.zeros((8, 8), dtype=np.uint8)
    tr = SharedFrameTransport(pool_segments=True, budget=budget)
    for i in range(100):
        first = tr.alloc_frame(image, i, 0)
        tr.release_frame(first)
        lost = tr.alloc_frame(image, i, 0)
        assert first.shm_name == lost.shm_name
        tr.release_all_owned()
        tr.release_all_owned()
        assert tr.stats()["process_bytes"] == 0
        with pytest.raises(FileNotFoundError):
            transport.shared_memory.SharedMemory(name=lost.shm_name)
    assert len(reservations) == tr.stats()["reuse_count"] == 100


def test_reservation_enospc_before_copy_releases_mapping_and_recovers(monkeypatch, budget):
    names = []
    tr = SharedFrameTransport(pool_segments=True, budget=budget)
    image = np.ones((8, 8), dtype=np.uint8)

    def reject(shm, size):
        names.append(shm.name)
        raise OSError(errno.ENOSPC, "tmpfs full")

    with monkeypatch.context() as m:
        m.setattr(transport, "reserve_pages", reject)
        m.setattr(transport, "time", SimpleNamespace(monotonic=lambda: 0.0))
        m.setattr(transport, "np", SimpleNamespace(
            ascontiguousarray=np.ascontiguousarray,
            ndarray=lambda *a, **kw: pytest.fail("unreserved mapping touched"),
        ))
        with pytest.raises(FrameCapacityError, match="tmpfs full"):
            tr.alloc_frame(image, 1, 0)
        with pytest.raises(FrameCapacityError, match="cooling down"):
            tr.alloc_frame(image, 2, 0)
        assert len(names) == 1
        assert tr.stats()["process_bytes"] == 0
        with pytest.raises(FileNotFoundError):
            transport.shared_memory.SharedMemory(name=names[0])

    try:
        recovered = tr.alloc_frame(image, 3, 0)
        np.testing.assert_array_equal(tr.get_frame_view(recovered), image)
        assert tr.stats()["capacity_drops"] == 2
    finally:
        tr.release_all_owned()


def test_linux_preflight_and_fallocate_race(monkeypatch):
    calls = []
    fs = SimpleNamespace(f_blocks=128, f_frsize=4096, f_bavail=4)
    shm = SimpleNamespace(_fd=12)

    def fallocate(fd, start, size):
        calls.append((fd, start, size))
        raise OSError(errno.ENOSPC, "another producer won")

    monkeypatch.setattr(memory, "_LINUX", True)
    monkeypatch.setattr(memory, "os", SimpleNamespace(
        environ={"EVILEYE_SHM_MIN_FREE_BYTES": "4096"},
        fstatvfs=lambda fd: fs, posix_fallocate=fallocate,
    ))
    with pytest.raises(OSError, match="reserve=4096"):
        memory.reserve_pages(shm, 4 * 4096)
    assert not calls
    with pytest.raises(OSError, match="another producer"):
        memory.reserve_pages(shm, 3 * 4096)
    assert calls == [(12, 0, 3 * 4096)]
    with pytest.raises(FrameCapacityError, match="unavailable"):
        memory.reserve_pages(object(), 4096)


@pytest.mark.skipif(not memory._LINUX, reason="Linux tmpfs and POSIX locks")
def test_linux_crash_sweep_keeps_live_and_unrelated_names(tmp_path, monkeypatch):
    # Scope the collector to a private fixture directory. Child deliberately
    # bypasses atexit and leaves a real locked lease and matching fixture file.
    monkeypatch.setattr(memory, "_SHM_DIR", tmp_path)
    child_script = """
import os, sys
from pathlib import Path
from evileye.core import frame_memory as m
m._SHM_DIR = Path(sys.argv[1])
segment = m._SHM_DIR / m.segment_name()
segment.touch(mode=0o600)
print(segment.name, flush=True)
sys.stdin.readline()
os._exit(0)
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", child_script, str(tmp_path)], text=True,
        cwd=Path(__file__).resolve().parents[3], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )
    try:
        segment = tmp_path / proc.stdout.readline().strip()
        assert segment.is_file()
        unrelated = [
            tmp_path / "psm_12345678",
            tmp_path / ("evileye_frame_v1_1_" + "a" * 32 + "_" + "b" * 16),
            tmp_path / (segment.name + ".keep"),
        ]
        for path in unrelated:
            path.touch(mode=0o600)
        link = tmp_path / (segment.name[:-16] + "c" * 16)
        link.symlink_to(unrelated[0])
        assert memory.collect_orphaned_frames() == 0
        with monkeypatch.context() as m:
            def missing_pid(*args):
                raise ProcessLookupError
            m.setattr(memory.os, "kill", missing_pid)
            assert memory.collect_orphaned_frames() == 0  # lock still held
        assert segment.exists()
    finally:
        proc.communicate("exit\n", timeout=10)
    assert proc.returncode == 0
    assert memory.collect_orphaned_frames() == 1
    assert not segment.exists()
    assert link.is_symlink() and all(path.exists() for path in unrelated)
    assert memory.collect_orphaned_frames() == 0


@pytest.mark.skipif(not memory._LINUX, reason="Linux POSIX SHM descriptor")
def test_linux_backing_pages_allocated_before_first_write(monkeypatch):
    monkeypatch.setenv("EVILEYE_SHM_MIN_FREE_BYTES", "0")
    shm = transport.shared_memory.SharedMemory(create=True, size=8192)
    try:
        memory.reserve_pages(shm, shm.size)
        assert os.fstat(shm._fd).st_blocks * 512 >= shm.size
    finally:
        shm.close()
        shm.unlink()
