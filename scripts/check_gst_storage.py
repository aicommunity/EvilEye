#!/usr/bin/env python3
"""Exercise GStreamer on a generated live stream inside a private Linux mount namespace.

Run from the checkout with an installed environment and a private work directory.
Use --scenario shutdown to send SIGTERM to the synthetic capture process after
several rotations and verify every fragment. All scenarios need unprivileged
user namespaces, the GStreamer x264 plugin and ffprobe.
No real camera, database, network listener or GPU is involved.
"""
from __future__ import annotations

import argparse
import errno
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

MIB = 1024**2
LIMIT = 160 * MIB
MOUNT_LABEL = "evileye-test-archive"


def checked_mount(path: Path) -> int:
    """Never allow the allocation step to touch an inherited filesystem."""
    actual = subprocess.check_output(
        ["findmnt", "-rn", "-o", "SOURCE,FSTYPE,PROPAGATION", "--mountpoint", str(path)], text=True,
    ).split()
    usage = os.statvfs(path)
    if (actual != [MOUNT_LABEL, "tmpfs", "private"] or usage.f_blocks * usage.f_frsize != LIMIT
            or not path.is_mount() or path.is_symlink() or path.stat().st_dev == path.parent.stat().st_dev):
        raise RuntimeError("Not the isolated 160 MiB test tmpfs")
    return path.stat().st_dev


def new_mount(path: Path, label: str, size: int) -> None:
    subprocess.run(["mount", "-t", "tmpfs", "-o", f"size={size},nosuid,nodev,noexec,mode=0700",
                    label, str(path)], check=True)


def fill_private_volume(path: Path, fd: int) -> None:
    if os.fstat(fd).st_dev != checked_mount(path):
        raise RuntimeError("Wrong allocation target")
    free = os.fstatvfs(fd)
    reserve = free.f_bavail * free.f_frsize - 4 * MIB
    if not 0 < reserve < LIMIT:
        raise RuntimeError("Unexpected test archive size")
    os.posix_fallocate(fd, 0, reserve)
    os.lseek(fd, reserve, os.SEEK_SET)
    block = bytes(64 * 1024)
    for _ in range(96):
        try:
            os.write(fd, block)
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                return
            raise
    raise RuntimeError("Did not observe ENOSPC on the isolated tmpfs")


def wait_for(predicate, description: str, timeout: float = 12.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    raise RuntimeError(f"Timed out waiting for {description}")


def verify_clips(data: Path, previous: set[Path]) -> list[int]:
    # Include the last file even if empty. Checking only the first non-empty
    # segment hides shutdowns that never wrote the final MP4 moov atom.
    frames = []
    for clip in sorted(set(data.glob("Streams/*/*/*.mp4")) - previous):
        decoded = subprocess.check_output(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames", "-show_entries",
             "stream=nb_read_frames", "-of", "csv=p=0", str(clip)], text=True, timeout=10,
        ).strip()
        if not decoded.isdecimal() or int(decoded) < 1:
            raise RuntimeError(f"No decodable frames in {clip.name}")
        frames.append(int(decoded))
    if not frames:
        raise RuntimeError("No finalized clips")
    return frames


def run_case(scenario: str, archive: Path) -> None:
    from evileye.capture.video_capture_gstreamer import Gst, VideoCaptureGStreamer

    bus_errors = []

    class SyntheticCamera(VideoCaptureGStreamer):
        def _build_pipeline_candidates(self):
            # Keep EvilEye's actual queues, tee and appsink, replacing only the camera and decoder.
            tail = super()._build_pipeline_candidates()[0].split(" ! videoconvert", 1)[1]
            return ["videotestsrc is-live=true pattern=ball ! video/x-raw,width=320,height=240,"
                    "framerate=15/1 ! videoconvert" + tail]

        def _setup_recording_branch(self):
            super()._setup_recording_branch()
            # Make keyframes frequent enough to exercise real path rotation in a short test.
            self.pipeline.get_by_name("recording_x264enc").set_property("key-int-max", 15)

        def _on_bus_message(self, bus, message):
            if message.type == Gst.MessageType.ERROR:
                err, _ = message.parse_error()
                bus_errors.append((err.domain, err.code, str(err)))
                print("GStreamer bus", err.domain, err.code, str(err), flush=True)
            return super()._on_bus_message(bus, message)

    source = SyntheticCamera()
    data = archive / scenario
    start = time.monotonic()

    def report(state):
        print(f"{scenario} {time.monotonic()-start:.1f}s {state} frames={source.frame_id_counter} "
              f"generation={source._pipeline_generation} disabled={source._recording_disabled_due_to_fs}",
              flush=True)

    def has_clip():
        return any(f.stat().st_size > 0 for f in data.glob("Streams/*/*/*.mp4"))

    def recording():
        return (source.is_inited and not source._recording_disabled_due_to_fs and source.pipeline is not None
                and source.pipeline.get_by_name("recording_splitmuxsink") is not None)

    def degraded():
        return (source.is_inited and source._recording_disabled_due_to_fs and source.pipeline is not None
                and source.pipeline.get_by_name("recording_queue") is None)

    source.set_params(
        source="IpCamera", camera="rtsp://synthetic.invalid", source_ids=[0], source_names=["synthetic"],
        execution_mode="thread", desired_fps=15, reconnect={"monitor_interval_sec": 0.2},
        record={"enabled": True, "continuous_recording_enabled": True, "out_dir": str(data),
                "required_mount": str(archive), "min_file_size_kb": 0, "segment_length_sec": 1,
                "validate_video_integrity": False},
    )
    if scenario == "shutdown":
        try:
            if not source.init():
                raise RuntimeError("Synthetic camera could not initialize")
            source.start()
            wait_for(lambda: recording() and source.frame_id_counter >= 65, "multiple rotations")
            expected = source.frame_id_counter
            report("SIGTERM")
            stopping = threading.Event()
            previous_handler = signal.signal(signal.SIGTERM, lambda *_: stopping.set())
            try:
                signal.raise_signal(signal.SIGTERM)
                if not stopping.wait(1.0):
                    raise RuntimeError("Signal was not delivered")
            finally:
                signal.signal(signal.SIGTERM, previous_handler)
        finally:
            start_stop = time.monotonic()
            source.stop()
            source.release()
        elapsed = time.monotonic() - start_stop
        decoded = verify_clips(data, set())
        if elapsed > 2.0 or len(decoded) < 2 or sum(decoded) < expected or bus_errors:
            raise RuntimeError(f"Shutdown took {elapsed:.3f}s, expected {expected} frames, decoded {decoded}")
        report(f"PASS stop={elapsed:.3f}s decoded_frames={decoded}")
        return
    try:
        if not source.init():
            raise RuntimeError("Synthetic camera could not initialize")
        source.start()
        wait_for(lambda: recording() and source.frame_id_counter >= 15 and has_clip(), "initial MP4")
        generation = source._pipeline_generation
        report("recording")
        with tempfile.TemporaryFile(dir=archive) as filler:
            if scenario == "enospc":
                fill_private_volume(archive, filler.fileno())
                report("ENOSPC")
            else:
                checked_mount(archive)
                subprocess.run(["umount", "-l", str(archive)], check=True)
                report("mount detached")
            wait_for(degraded, "a capture-only pipeline")
            report("capture only")
            first = source.frame_id_counter
            wait_for(lambda: source.frame_id_counter >= first + 45, "three seconds of live capture")
            if not degraded() or source._pipeline_generation != generation + 1:
                raise RuntimeError("Unexpected reconnect count during storage failure")
            if scenario == "mount" and any(archive.iterdir()):
                raise RuntimeError("Recording leaked to the underlying filesystem")
            if scenario == "enospc" and not any(
                (domain == "gst-resource-error-quark" and code == Gst.ResourceError.NO_SPACE_LEFT)
                or "no space left" in text.lower() for domain, code, text in bus_errors
            ):
                raise RuntimeError("The recorder did not report a real ENOSPC")
        if scenario == "mount":
            new_mount(archive, MOUNT_LABEL, LIMIT)
        checked_mount(archive)
        previous = set(data.glob("Streams/*/*/*.mp4"))
        report("storage restored")
        wait_for(lambda: recording() and any(
            f not in previous and f.stat().st_size for f in data.glob("Streams/*/*/*.mp4")
        ), "new recording after the real retry delay", timeout=85)
        if source._pipeline_generation != generation + 2:
            raise RuntimeError("Unexpected reconnect count after recovery")
        report("recording resumed")
    finally:
        source.stop()
        source.release()
        if scenario == "mount" and not archive.is_mount() and any(archive.iterdir()):
            print("Unexpected fallback paths", [str(p) for p in archive.rglob("*")][:12], flush=True)

    frames = verify_clips(data, previous)
    report(f"PASS decoded_frames={frames}")


def isolated_worker(parent_namespace: str, scenario: str) -> None:
    if os.readlink("/proc/self/ns/mnt") == parent_namespace:
        raise RuntimeError("Mount namespace was not isolated")
    # Even a bug writing through a detached mount can only hit the second private tmpfs.
    scratch = Path.cwd() / "scratch"
    scratch.mkdir(mode=0o700)
    new_mount(scratch, "evileye-test-underlay", 8 * MIB)
    archive = scratch / "archive"
    archive.mkdir(mode=0o700)
    new_mount(archive, MOUNT_LABEL, LIMIT)
    checked_mount(archive)
    run_case(scenario, archive)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--scenario", choices=["enospc", "mount", "both", "shutdown"], default="both")
    args = parser.parse_args()
    if sys.platform != "linux" or os.geteuid() == 0:
        parser.error("Use an unprivileged Linux account")
    parent_namespace = os.readlink("/proc/self/ns/mnt")
    for scenario in (["enospc", "mount"] if args.scenario == "both" else [args.scenario]):
        work = Path(tempfile.mkdtemp(dir=args.work_dir.resolve(), prefix=f"gst-{scenario}-"))
        env = dict(os.environ, HOME=str(work), XDG_RUNTIME_DIR=str(work), TMPDIR=str(work),
                   XDG_CACHE_HOME=str(work / "cache"), EVILEYE_SITE_DIR=str(work),
                   GST_REGISTRY=str(work / "registry.bin"), EVILEYE_GST_FORCE_SW_DECODER="1",
                   CUDA_VISIBLE_DEVICES="", NO_ALBUMENTATIONS_UPDATE="1", YOLO_CONFIG_DIR=str(work / "yolo"),
                   PYTHONDONTWRITEBYTECODE="1")
        here = Path(__file__).resolve().parent
        includes = [str(here)]
        if here.name == "scripts" and (here.parent / "evileye").is_dir():
            includes.append(str(here.parent))
        if os.getenv("PYTHONPATH"):
            includes.append(os.environ["PYTHONPATH"])
        env["PYTHONPATH"] = os.pathsep.join(includes)
        subprocess.run(["unshare", "-Ur", "-m", "--propagation", "private", sys.executable, "-u", "-c",
                        "import sys, check_gst_storage as m; m.isolated_worker(*sys.argv[1:])",
                        parent_namespace, scenario], cwd=work, env=env, timeout=155, check=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
