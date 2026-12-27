"""Linux-only restart qualification in a private, unprivileged mount namespace.

Run as an ordinary user from the checkout with a Python environment containing
NumPy: python -B scripts/qualify_frame_shm.py --cycles 100

The launcher fails closed if private user/mount namespaces are unavailable.
No GPU, camera, application services, system cleanup or real disk exhaustion.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[1]
SHM = Path("/dev/shm")
CAP = 1024 * 1024
FS_SIZE = 8 * CAP
sys.path.insert(0, str(ROOT))


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def _isolation_check():
    require(os.readlink("/proc/self/ns/mnt") != os.environ["EE_PARENT_MNT"], "shared mount namespace")
    uid_map = Path("/proc/self/uid_map").read_text().split()
    require(uid_map == ["0", os.environ["EE_PARENT_UID"], "1"] and uid_map[1] != "0",
            "expected one unprivileged UID mapping")
    propagation = subprocess.check_output(
        ["findmnt", "-n", "-o", "PROPAGATION", "-T", str(SHM)], text=True,
    )
    require(set(propagation.split()) == {"private"}, "mount propagation is not private")


def _private_mount():
    _isolation_check()
    previous_device = SHM.stat().st_dev
    subprocess.run([
        "mount", "-n", "-t", "tmpfs", "-o", f"size={FS_SIZE},mode=0700,nosuid,nodev,noexec",
        "evileye-qualification-" + secrets.token_hex(8), str(SHM),
    ], check=True)
    require(SHM.stat().st_dev != previous_device and not any(SHM.iterdir()), "private tmpfs unavailable")
    os.environ["EE_TMPFS_DEVICE"] = str(SHM.stat().st_dev)


def _transport():
    require(str(SHM.stat().st_dev) == os.environ["EE_TMPFS_DEVICE"], "unexpected SHM mount")
    fs = os.statvfs(SHM)
    require(fs.f_blocks * fs.f_frsize == FS_SIZE, "unexpected tmpfs capacity")
    from evileye.core.resource_tracker_patch import apply_resource_tracker_patch

    apply_resource_tracker_patch()
    from evileye.core import frame_memory, frame_transport

    for module in (frame_memory, frame_transport):
        require(Path(module.__file__).resolve().is_relative_to(ROOT), "unexpected EvilEye import")
    return frame_transport.SharedFrameTransport(pool_segments=True)


def _produce(pipe, iteration, previous):
    tr = _transport()
    import numpy as np
    from evileye.core.frame_memory import FrameCapacityError

    height, width = (180, 320) if iteration % 2 else (160, 288)
    small = np.full((height, width, 3), 9, np.uint8)
    large = np.full((360, 640, 3), iteration % 256, np.uint8)
    first = tr.alloc_frame(small, 1, 0)
    require(all(not (SHM / name).exists() for name in previous), "startup left stale segments")
    tr.release_frame(first)
    current = tr.alloc_frame(small, 1, 0)
    require(current.shm_name == first.shm_name, "segment was not reused")
    tr.release_frame(first)  # Delayed ACK cannot free a reused generation.
    active = tr.alloc_frame(large, 2, 1)
    try:
        tr.alloc_frame(large, 3, 2)
    except FrameCapacityError as exc:
        require("budget exceeded" in str(exc), f"unexpected admission failure: {exc}")
    else:
        raise RuntimeError("private byte cap did not reject another frame")
    tr.release_frame(current)
    stats = tr.stats()
    require(stats["process_limit_bytes"] == CAP and stats["capacity_drops"] == 1, "incorrect budget")
    require(stats["active_bytes"] == large.nbytes and stats["idle_bytes"] == small.nbytes,
            "incorrect active or pooled byte count")
    for handle, array in ((current, small), (active, large)):
        require((SHM / handle.shm_name).stat().st_blocks * 512 >= array.nbytes, "sparse mapping")
    pipe.send((active, current.shm_name, stats["process_peak_bytes"]))
    require(pipe.poll(30) and pipe.recv() == "ack", "consumer acknowledgement timed out")
    tr.release_frame(active)
    tr.release_all_owned()
    require(tr.stats()["process_bytes"] == 0, "graceful stop leaked frame budget")
    pipe.close()


def _cycle(ctx, receiver, sentinel, iteration, *, crash, previous=()):
    from evileye.core.frame_memory import collect_orphaned_frames

    parent, child = ctx.Pipe()
    worker = ctx.Process(target=_produce, args=(child, iteration, previous))
    worker.start()
    child.close()
    try:
        require(parent.poll(30), "producer startup timeout")
        active, idle, peak = parent.recv()
        names = {active.shm_name, idle}
        lease, = SHM.glob(f".evileye_frame_v1_{worker.pid}_*.owner")
        names.add(lease.name)
        require(not collect_orphaned_frames(), "collector touched a live owner")
        require(all((SHM / name).exists() for name in names), "live segments missing")
        pixels = receiver.get_frame_view(active)
        require(pixels.shape == (360, 640, 3) and (pixels == iteration % 256).all(), "bad IPC frame")
        require(receiver.get_frame_view(sentinel).item() == 47, "second producer was affected")
        if crash:
            worker.kill()  # This child only, while one ACK is outstanding.
        else:
            parent.send("ack")
        worker.join(timeout=30)
        require(worker.exitcode == (-signal.SIGKILL if crash else 0), f"unexpected exit {worker.exitcode}")
        require(all((SHM / name).exists() == crash for name in names), "unexpected teardown state")
        return names, peak
    finally:
        parent.close()
        if worker.is_alive():
            worker.kill()
            worker.join(timeout=10)
        worker.close()


def _run(count):
    _private_mount()
    receiver = _transport()
    import multiprocessing as mp
    import numpy as np
    from evileye.core.frame_memory import FrameCapacityError, collect_orphaned_frames

    ctx = mp.get_context("spawn")
    sentinel = receiver.alloc_frame(np.array([47], np.uint8), 0, 0)
    unrelated = SHM / "psm_qualification_sentinel"
    unrelated.write_bytes(b"untouched")
    baseline = set(SHM.iterdir())
    available = os.statvfs(SHM).f_bavail
    started = time.monotonic()
    peak = 0
    for iteration in range(1, count + 1):
        stale, used = _cycle(ctx, receiver, sentinel, iteration, crash=True)
        _cycle(ctx, receiver, sentinel, iteration, crash=False, previous=stale)
        peak = max(peak, used)
        require(set(SHM.iterdir()) == baseline, "unexpected files after restart")
        require(os.statvfs(SHM).f_bavail == available, "unlinked pages remain allocated")
        require(unrelated.read_bytes() == b"untouched", "unrelated name modified")
    require(not collect_orphaned_frames(), "unexpected final orphan")
    # Force the preflight refusal with private headroom, without filling tmpfs.
    os.environ["EVILEYE_SHM_MIN_FREE_BYTES"] = str(FS_SIZE)
    try:
        receiver.alloc_frame(np.zeros((8, 8), np.uint8), 1, 0)
    except FrameCapacityError as exc:
        require("reserve=" in str(exc), "headroom failure was not observed")
    else:
        raise RuntimeError("headroom was not enforced")
    os.environ["EVILEYE_SHM_MIN_FREE_BYTES"] = "0"
    time.sleep(0.3)
    receiver.alloc_frame(np.zeros((8, 8), np.uint8), 2, 0)
    receiver.release_all_owned()
    require(receiver.stats()["process_bytes"] == 0, "receiver budget not released")
    require(not list(SHM.glob("evileye_frame_v1_*")), "remaining frame segments")
    print(json.dumps({
        "cycles": count, "child_starts": 2 * count, "forced_kills": count, "graceful_exits": count,
        "reclaimed_segments": count * 2, "private_limit_rejections": 2 * count, "headroom_recovered": True,
        "peak_payload_bytes": peak, "private_tmpfs_bytes": FS_SIZE, "remaining_segments": 0,
        "seconds": round(time.monotonic() - started, 3),
    }))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cycles", type=int, default=100)
    parser.add_argument("--isolated", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    require(sys.platform.startswith("linux") and args.cycles > 0, "requires Linux and a positive cycle count")
    if args.isolated:
        _run(args.cycles)
    else:
        require(os.getuid() != 0, "run as an ordinary user")
        env = dict(os.environ, EE_PARENT_UID=str(os.getuid()), EE_PARENT_MNT=os.readlink("/proc/self/ns/mnt"),
                   EVILEYE_SHM_MAX_BYTES=str(CAP), EVILEYE_SHM_POOL_MAX_BYTES=str(CAP),
                   EVILEYE_SHM_POOL_MAX_FREE="2", EVILEYE_SHM_MIN_FREE_BYTES="0",
                   CUDA_VISIBLE_DEVICES="", OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1")
        os.execvpe("unshare", [
            "unshare", "-Ur", "-m", "--propagation", "private", "--",
            sys.executable, "-B", str(Path(__file__).resolve()), "--isolated", "--cycles", str(args.cycles),
        ], env)
