"""Read-only, bounded host checks used by watchdog timers and CLI checks."""

from __future__ import annotations

import ast
import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import psutil

from evileye.watchdog_native import pipeline_stdout_log_path


def as_path(site: Path, config: str) -> Path:
    path = Path(config)
    if not path.suffix:
        path = path.with_suffix(".json")
    if len(path.parts) == 1:
        path = Path("configs") / path
    return (site / path).resolve()


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (ValueError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


@dataclass(frozen=True)
class Outputs:
    journal: Path
    volumes: frozenset[Path]
    streams: frozenset[tuple[Path, str]]
    uses_shm: bool
    archive_mount: tuple[Path, Path] | None = None


def output_paths(site: Path, config: dict) -> Outputs:
    """Follow ConfigService's source overrides, without creating any files."""
    db = config.get("database") or {}
    root = db.get("image_dir") or db.get("images_dir") or (config.get("controller") or {}).get("image_dir")
    root = root or os.getenv("EVILEYE_DATA_DIR") or (
        os.getenv("EVILEYE_DATA_ROOT") or (config.get("journal") or {}).get("image_dir") or "EvilEyeData"
    )
    journal = (site / root).resolve()
    volumes = {journal}
    streams = set()
    pipeline = config.get("pipeline") or {}
    default = config.get("record") or {}
    mount = (config.get("storage_monitor") or {}).get("required_mount")
    archive_mount = None
    if mount:
        custom = default.get("out_dir") if default.get("allow_custom_out_dir") else None
        archive = (site / custom).resolve() if custom else journal
        volumes.add(archive)
        archive_mount = archive, (site / mount).resolve()
    selected = default.get("enabled_sources")
    for index, source in enumerate(pipeline.get("sources") or [{}]):
        record = {**default, **(source.get("record") or {})}
        names = source.get("source_names") or []
        sid = (source.get("source_ids") or [index])[0]
        enabled = record.get("enabled", "continuous_recording_enabled" in record or "event_recording_enabled" in record)
        if selected:
            keys = (str(sid), sid, *names[:1])
            if isinstance(selected, dict):
                enabled = next((selected[k] for k in keys if k in selected), False)
            elif isinstance(selected, list):
                enabled = any(k in selected for k in keys)
        continuous = record.get("continuous_recording_enabled", "event_recording_enabled" not in record)
        if not enabled or not (continuous or record.get("event_recording_enabled")):
            continue
        path = record.get("out_dir") if not default or default.get("allow_custom_out_dir") else None
        volume = (site / path).resolve() if path else journal
        volumes.add(volume)
        if continuous:
            streams.add((volume, "-".join(names)))
    uses_shm = any(
        item.get("execution_mode", "process" if key in {"sources", "detectors", "trackers"} else "thread")
        in ("process", "mp", "multiprocessing")
        for key, group in pipeline.items() if isinstance(group, list)
        for item in group if isinstance(item, dict)
    )
    return Outputs(journal, frozenset(volumes), frozenset(streams), uses_shm, archive_mount)


def capacity(outputs: Outputs) -> tuple[list[str], list[dict]]:
    """Use blocks available to this user. Do not count root-reserved space."""
    checks = [("data", p, int(os.getenv("EVILEYE_WATCHDOG_DATA_MIN_MIB", "64"))) for p in sorted(outputs.volumes)]
    if outputs.uses_shm:
        checks.append(("shm", Path("/dev/shm"), int(os.getenv("EVILEYE_WATCHDOG_SHM_MIN_MIB", "128"))))
    failures, observations = [], []
    for label, path, mib in checks:
        info = {"kind": label, "path": str(path), "min_bytes": max(1, mib * 1024**2)}
        observations.append(info)
        try:
            # A missing leaf under a mounted volume can be created on startup.
            # Do not silently measure "/" for a missing external mount.
            target = path if path.exists() or label == "shm" else path.parent
            if not target.is_dir():
                failures.append(f"{label}_unavailable")
                continue
            if label == "data" and outputs.archive_mount and path == outputs.archive_mount[0]:
                mount = outputs.archive_mount[1]
                info["required_mount"] = str(mount)
                if (not mount.is_mount() or not path.is_relative_to(mount)
                        or target.stat().st_dev != mount.stat().st_dev):
                    failures.append("data_mount_unavailable")
                    continue
            stat = os.statvfs(target)
            info.update(free_bytes=stat.f_bavail * stat.f_frsize, free_inodes=stat.f_favail)
            if info["free_bytes"] < info["min_bytes"]:
                failures.append(f"{label}_low_space")
            if stat.f_files and stat.f_favail == 0:
                failures.append(f"{label}_no_inodes")
            if stat.f_flag & getattr(os, "ST_RDONLY", 1) or not os.access(target, os.W_OK | os.X_OK):
                failures.append(f"{label}_not_writable")
        except OSError:
            failures.append(f"{label}_unavailable")
    return list(dict.fromkeys(failures)), observations


def stream_files(outputs: Outputs, now: float) -> dict[str, tuple[int, int]]:
    """Only real nonempty clips in today's and yesterday's camera folders."""
    files = {}
    day = datetime.fromtimestamp(now).date()
    for volume, name in outputs.streams:
        for delta in (0, 1):
            folder = volume / "Streams" / str(day - timedelta(days=delta))
            if folder.is_symlink() or (name and (Path(name).name != name or name in (".", ".."))):
                continue
            try:
                folders = [folder / name] if name else folder.iterdir()
                for camera in folders:
                    if camera.is_symlink() or not camera.is_dir():
                        continue
                    for path in camera.iterdir():
                        if path.suffix.lower() not in {".mp4", ".mkv", ".avi", ".ts", ".mov"} or path.is_symlink():
                            continue
                        try:
                            stat = path.stat()
                        except OSError:
                            continue
                        if stat.st_size > 0 and path.is_file():
                            files[str(path)] = (stat.st_size, stat.st_mtime_ns)
            except OSError:
                continue
    return files


def has_growth(before: dict, after: dict) -> bool:
    return any(size > before.get(path, (0, 0))[0] for path, (size, _) in after.items())


def recent_media(files: dict, now: float) -> bool:
    limit = int(os.getenv("STREAMS_GROWTH_SEC", "180"))
    return any(0 <= now - ns / 1e9 <= limit for _, ns in files.values())


def journal_stale(outputs: Outputs, now: float) -> bool:
    day = datetime.fromtimestamp(now).date()
    limit = int(os.getenv("DETECTION_STALE_SEC", "600"))
    for delta in (0, 1):
        folder = outputs.journal / "Detections" / str(day - timedelta(days=delta)) / "Metadata"
        for name in (".journal_writer_alive", "objects_found.json"):
            try:
                if now - (folder / name).stat().st_mtime <= limit:
                    return False
            except OSError:
                continue
    return True


def heartbeat(monitor: Path, pid: int, since: float = 0.0) -> float:
    payload = read_json(monitor / "event_heartbeat.json")
    stamp = payload.get("updated_at")
    if payload.get("pid") != pid or payload.get("failures") or not isinstance(stamp, (int, float)):
        return 0.0
    return stamp if stamp > since and 0 <= time.time() - stamp <= 30 else 0.0


def role(argv: list[str], cwd: Path, site: Path, config: str) -> str | None:
    """Match the actual entry point and config argument, never a regex substring."""
    if not argv:
        return None
    command = list(argv)
    if Path(command[0]).name.startswith("python"):
        command = command[1:]
        if command[:1] == ["-m"]:
            command = command[1:]
    if not command:
        return None
    program = Path(command[0])
    if (program.name == "process.py" and program.parent.name == "evileye") or command[0] in (
        "evileye.process", "evileye.process_wrapper", "evileye-process"
    ):
        kind = "child"
        args = command[1:]
        if "--config" in args:
            args = args[args.index("--config") + 1:]
    elif (program.name == "evileye" or command[0] == "evileye.cli_wrapper") and command[1:2] == ["run"]:
        kind, args = "cli", command[2:]
    else:
        return None
    if not args or args[0].startswith("-"):
        return None
    return kind if as_path(cwd, args[0]) == as_path(site, config) else None


def target_processes(site: Path, config: str) -> dict[str, psutil.Process]:
    targets = {}
    for proc in psutil.process_iter(["cmdline", "uids"]):
        try:
            if proc.info["uids"].effective != os.geteuid():
                continue
            argv = proc.info["cmdline"] or []
            if not any("evileye" in arg for arg in argv[:3]):
                continue
            kind = role(argv, Path(proc.cwd()), site, config)
            if kind:
                if kind in targets:
                    raise RuntimeError("ambiguous_cmdline")
                targets[kind] = proc
        except (psutil.Error, OSError, AttributeError):
            continue
    return targets


def pipeline_log(site: Path, config: str, child: psutil.Process | None = None) -> Path | None:
    if child is not None:
        try:
            session = child.environ().get("EVILEYE_LOG_SESSION_ID", "")
            if re.fullmatch(r"[a-zA-Z0-9_-]+", session):
                path = site / "logs" / f"{session}_evileye_main.log"
                if path.is_file():
                    return path
        except (OSError, psutil.Error):
            pass
    # Name order follows the session start time. Never use global mtime, which
    # is also updated by the API playback index warmer.
    fallback = pipeline_stdout_log_path(site, config)
    candidates = sorted((site / "logs").glob("*_evileye_main.log"), reverse=True)
    for path in candidates[:12]:
        try:
            with path.open("rb") as stream:
                text = stream.read(16384).decode(errors="replace")
            match = re.search(r"Starting system with CLI arguments: Namespace\(config=('[^'\n]+'|\"[^\"\n]+\")", text)
            if match and as_path(site, ast.literal_eval(match[1])) == as_path(site, config):
                return path
        except (OSError, ValueError, SyntaxError):
            continue
    return fallback if fallback.is_file() else None
