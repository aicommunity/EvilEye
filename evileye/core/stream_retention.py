"""Continuous recording retention. Never expand cleanup to other file trees."""
from __future__ import annotations

import heapq
import math
import os
import re
import shutil
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from evileye.video_recorder.mp4_metadata import _mp4_duration_sec
from evileye.video_recorder.session_sidecar import (
    read_session_sidecar,
    sidecar_path_for_segment,
)


@dataclass(frozen=True)
class Policy:
    days: int = 30
    reserve: float = 10
    apply: bool = False
    grace: float = 120
    segment_seconds: float = 1800
    limit: int = 500
    seconds: float = 120

    def __post_init__(self):
        if not (1 <= self.days <= 36500 and 0 <= self.reserve < 100 and self.limit > 0):
            raise ValueError("Invalid retention period, reserve or file budget")
        if not all(math.isfinite(x) and x > 0 for x in (self.grace, self.seconds, self.segment_seconds)):
            raise ValueError("Invalid cleanup time budget, segment duration or active age")


def normalize_config(raw: dict) -> dict:
    """Read both generations of Web settings. Never auto-enable deletion on upgrade."""
    cfg = dict(raw)
    for old, new in (("check_interval_sec", "check_interval_seconds"),
                     ("min_free_space_pct", "min_free_space_percent"),
                     ("max_size_gb", "max_dir_size_gb")):
        if old in cfg:
            if new in cfg and cfg[old] != cfg[new]:
                raise ValueError(f"Conflicting storage fields: {old}, {new}")
            cfg[new] = cfg.pop(old)
    days = cfg.get("retention_days", {})
    if type(days) is int:
        days = {"streaming_video": days}
    if not isinstance(days, dict):
        raise TypeError("retention_days must be a mapping or an integer")
    cfg["retention_days"] = dict(days)
    if type(days.get("streaming_video", 30)) is not int:
        raise ValueError("streaming_video retention must be an integer")
    if cfg.get("mode", "preview") not in ("preview", "apply"):
        raise ValueError("storage_monitor.mode must be preview or apply")
    if "min_free_space_percent" in cfg and type(cfg["min_free_space_percent"]) not in (int, float):
        raise ValueError("min_free_space_percent must be numeric")
    for key in ("check_interval_seconds", "max_files_per_cycle", "max_cleanup_seconds", "active_file_age_seconds"):
        if key in cfg and (type(cfg[key]) not in (int, float) or not math.isfinite(cfg[key]) or cfg[key] < 1):
            raise ValueError(f"{key} must be a positive number")
    if type(cfg.get("enabled", True)) is not bool:
        raise ValueError("storage_monitor.enabled must be a boolean")
    return cfg


def storage_settings(params: dict) -> tuple[Path, dict]:
    """Resolve the same recording volume as ConfigService before it fills defaults."""
    cfg = normalize_config(params.get("storage_monitor") or {})
    db = params.get("database") or {}
    record = params.get("record") or {}
    root = Path(db.get("image_dir") or "EvilEyeData").resolve()
    records = [record] + [s.get("record") or {} for s in
                          (params.get("pipeline") or {}).get("sources", []) if isinstance(s, dict)]
    if record.get("allow_custom_out_dir"):
        root = Path(record.get("out_dir") or root).resolve()
    conflicts = []
    if cfg.get("max_dir_size_gb") and cfg.get("mode") == "apply":
        conflicts.append("max_dir_size_gb")
    if cfg.get("path") and Path(cfg["path"]).resolve() != root:
        conflicts.append("storage_monitor.path")
    for i, rec in enumerate(records):
        if record.get("allow_custom_out_dir") and rec.get("out_dir") and Path(rec["out_dir"]).resolve() != root:
            conflicts.append(f"record[{i}].out_dir")
        if rec.get("enabled") is False:
            continue
        for key, value in (("retention_days", cfg["retention_days"].get("streaming_video", 30)),
                           ("min_free_space_pct", cfg.get("min_free_space_percent", 10))):
            if key in rec and rec[key] != value:
                conflicts.append(f"record[{i}].{key}")
    if conflicts:
        cfg["mode"] = "preview"
    cfg["conflicts"] = conflicts
    cfg["segment_length_sec"] = record.get("segment_length_sec") or 300
    return root, cfg


def set_stream_policy(params: dict, cfg: dict) -> None:
    """Apply a deliberate Web/CLI edit to legacy fields, keeping other categories intact."""
    cfg = normalize_config(cfg)
    days = cfg["retention_days"].setdefault("streaming_video", 30)
    reserve = cfg.setdefault("min_free_space_percent", 10)
    Policy(days=days, reserve=reserve)
    cfg.setdefault("mode", "preview")
    cfg.pop("max_dir_size_gb", None)
    params["storage_monitor"] = cfg
    for target in [params, *(params.get("pipeline") or {}).get("sources", [])]:
        if isinstance(target, dict) and isinstance(target.get("record"), dict):
            target["record"].update(retention_days=days, min_free_space_pct=reserve)


def volume_status(root: Path, mount: str | None = None) -> dict:
    """Use space available to the service account, not privileged reserved blocks."""
    if mount:
        expected = Path(mount).resolve()
        if not expected.is_mount() or not root.resolve().is_relative_to(expected):
            raise OSError("Required archive mount is unavailable")
    path = root
    while not path.exists() and path.parent != path:
        path = path.parent
    if mount and path.stat().st_dev != expected.stat().st_dev:
        raise OSError("Unexpected archive filesystem")
    usage = shutil.disk_usage(path)
    inode_free = None
    if hasattr(os, "statvfs"):
        fs = os.statvfs(path)
        if fs.f_files:
            inode_free = fs.f_favail
    return {"free_bytes": usage.free, "total_bytes": usage.total,
            "free_percent": 100 * usage.free / max(1, usage.total), "inodes_free": inode_free,
            "writable": os.access(path, os.W_OK) and usage.free > 0 and inode_free != 0}


@contextmanager
def archive_lease(root: Path) -> Iterator[None]:
    """Kernel-released, nonblocking exclusion across controllers and scheduled jobs."""
    if os.name == "posix":
        import fcntl
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)
    else:
        import msvcrt
        with (root / ".evileye-retention.lock").open("a+b") as lock:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


_NAME = re.compile(r".+_(\d{8}_\d{6})_\d+_(\d{5,})\.mp4", re.IGNORECASE)


@dataclass(frozen=True)
class Segment:
    path: Path
    info: os.stat_result
    end: float
    duration: float
    side_signature: tuple | None


def _safe_dir(path: Path, device: int) -> bool:
    info = path.lstat()
    return (stat.S_ISDIR(info.st_mode) and info.st_dev == device
            and not getattr(path, "is_junction", lambda: False)())


def _protected(path: Path) -> bool:
    return any(os.path.lexists(p) for p in (path.with_suffix(".mp4.keep"), path.parent / ".keep",
                                            path.parent.parent / ".keep"))


@lru_cache(maxsize=32768)
def _duration(path: str, identity: tuple) -> float | None:
    # Cache only the immutable media header. Always re-check leases and file identity.
    return _mp4_duration_sec(path, cache=False, strict=True)


def _signature(path: Path) -> tuple | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _inspect(path: Path, now: float, policy: Policy, device: int) -> Segment | None:
    match = _NAME.fullmatch(path.name)
    if not match:
        return None
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_dev != device or info.st_nlink != 1
            or info.st_size == 0 or now - info.st_mtime < policy.grace):
        return None
    duration = _duration(str(path), (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    if not duration or not 0 < duration <= max(86400, policy.segment_seconds * 2):
        return None  # unfinished or damaged, never infer closure just from age
    stem_time = datetime.strptime(match[1], "%Y%m%d_%H%M%S").timestamp()
    side_path = sidecar_path_for_segment(path)
    sidecar = None
    signature = _signature(side_path)
    if signature is not None:
        if side_path.is_symlink() or not side_path.is_file() or side_path.stat().st_size > 65536:
            return None
        sidecar = read_session_sidecar(side_path)
        if sidecar is None:
            return None
    # mtime on finalized splitmux parts follows the last frame. Do not advance
    # expiry on a backdated mtime, or count a midnight rotation index twice.
    start = stem_time
    if sidecar is not None:
        anchor = float(sidecar["start_ts"])
        if not math.isfinite(anchor) or anchor <= 0:
            return None
        start = max(start, anchor)
        nominal = anchor + int(match[2]) * policy.segment_seconds
        if nominal <= info.st_mtime + policy.segment_seconds:
            start = max(start, nominal)
    end = max(start + duration, info.st_mtime)
    if end > now:
        return None
    return Segment(path, info, end, duration, signature)


def _unchanged(item: Segment, root: Path, device: int) -> bool:
    path = item.path
    if any(not _safe_dir(p, device) for p in (root, *path.parents[:3])):
        return False
    before, after = item.info, path.lstat()
    return (path.resolve().is_relative_to(root) and stat.S_ISREG(after.st_mode)
            and os.path.samestat(before, after) and after.st_nlink == 1
            and before.st_size == after.st_size and before.st_mtime_ns == after.st_mtime_ns
            and before.st_ctime_ns == after.st_ctime_ns and not _protected(path)
            and item.side_signature == _signature(sidecar_path_for_segment(path)))


def run_cycle(root: Path, policy: Policy, *, mount: str | None = None,
              stop: Callable[[], bool] = lambda: False, now: float | None = None,
              report: Callable[[Segment, str], None] | None = None) -> dict:
    """Choose globally by end time, including segments spanning midnight."""
    now = time.time() if now is None else now
    deadline = time.monotonic() + policy.seconds
    cutoff = now - policy.days * 86400
    root = root.resolve()
    usage = volume_status(root, mount)
    result = dict(usage, mode="apply" if policy.apply else "preview", target_days=policy.days,
                  reserve_percent=policy.reserve, checked_at=now, scanned=0, skipped=0, errors=0,
                  expired=0, pressure=0, selected_bytes=0, deleted=0, deleted_bytes=0,
                  budget_reached=False, cameras={})
    streams = root / "Streams"
    needed = math.ceil(usage["total_bytes"] * policy.reserve / 100)
    projected = usage["free_bytes"]
    result.update(reserve_unmet=projected < needed, protected=0, inspected=0)
    if not streams.exists():
        return result
    device = root.stat().st_dev
    if not _safe_dir(streams, device):
        raise OSError("Unexpected Streams directory")
    inventory = []
    daily = {}
    today = datetime.fromtimestamp(now).date()

    def finished() -> bool:
        if stop() or time.monotonic() >= deadline or result["expired"] + result["pressure"] >= policy.limit:
            result["budget_reached"] = True
            return True
        return False

    @lru_cache(maxsize=1024)
    def inspect(path: Path) -> Segment | None:
        result["inspected"] += 1
        try:
            if _protected(path):
                result["protected"] += 1
                return None
            item = _inspect(path, now, policy, device)
            if not item:
                result["skipped"] += 1
            return item
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            result["errors"] += 1
            return None

    def oldest_first() -> Iterator[Segment]:
        # mtime is a lower bound on end. A checked item can be yielded as
        # soon as no unseen file could be older (even across midnight).
        heap = []
        for lower, path in inventory:
            while heap and heap[0][0] <= lower:
                yield heapq.heappop(heap)[2]
            if finished() or (lower >= cutoff and projected >= needed):
                break
            item = inspect(path)
            if item and item.end >= lower:
                heapq.heappush(heap, (item.end, path, item))
        while heap and not finished():
            yield heapq.heappop(heap)[2]

    with archive_lease(root):
        for day in streams.iterdir():
            if finished():
                break
            if not re.fullmatch(r"\d{4}-\d\d-\d\d", day.name) or not _safe_dir(day, device):
                continue
            for folder in day.iterdir():
                if finished():
                    break
                if not _safe_dir(folder, device):
                    continue
                with os.scandir(folder) as entries:
                    for entry in entries:
                        if finished():
                            break
                        if not _NAME.fullmatch(entry.name) or not entry.is_file(follow_symlinks=False):
                            continue
                        result["scanned"] += 1
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except OSError:
                            result["errors"] += 1
                            continue
                        if not info.st_size or now - info.st_mtime < policy.grace:
                            result["skipped"] += 1
                            continue
                        inventory.append((info.st_mtime, Path(entry.path)))
                        date = datetime.fromtimestamp(info.st_mtime).date()
                        if date < today:
                            daily[date] = daily.get(date, 0) + info.st_size
        inventory.sort()
        latest = set()
        attempts = {}
        for _, path in reversed(inventory):
            if finished():
                break
            name = path.parent.name
            if name not in latest and attempts.get(name, 0) < 8:
                attempts[name] = attempts.get(name, 0) + 1
                item = inspect(path)
                if item:
                    result["cameras"][name] = {"last_closed": item.end}
                    latest.add(name)

        removed = set()
        for item in oldest_first():
            if finished():
                break
            reason = "expired" if item.end < cutoff else "pressure"
            if reason == "pressure" and projected >= needed:
                break
            try:
                if policy.apply:
                    current = volume_status(root, mount)
                    if reason == "pressure" and current["free_bytes"] >= needed:
                        projected = current["free_bytes"]
                        break
                if finished() or not _unchanged(item, root, device):
                    result["skipped"] += 1
                    continue
                if policy.apply:
                    item.path.unlink()
                    removed.add(item.path)
                    result["deleted"] += 1
                    result["deleted_bytes"] += item.info.st_size
                    projected = volume_status(root, mount)["free_bytes"]
                    if reason == "pressure" and projected <= current["free_bytes"]:
                        result["no_space_reclaimed"] = True
                else:
                    projected += item.info.st_size
                result[reason] += 1
                result["selected_bytes"] += item.info.st_size
                if report:
                    report(item, reason)
                if result.get("no_space_reclaimed"):
                    break
            except OSError:
                result["errors"] += 1
        # A cheap estimate of the retained time span. Only a parsed, closed
        # segment can be the first visible recording of a camera.
        pending = set(latest)
        for _, path in inventory:
            if not pending or finished():
                break
            name = path.parent.name
            if name in pending and path not in removed:
                item = inspect(path)
                if item:
                    camera = result["cameras"][name]
                    camera["first_retained"] = item.end - item.duration
                    camera["depth_days"] = max(0, camera["last_closed"] - camera["first_retained"]) / 86400
                    pending.remove(name)
    result.update(volume_status(root, mount))
    result["reserve_unmet"] = result["free_bytes"] < needed
    result["projected_free_bytes"] = projected
    if daily:
        dates = sorted(daily)[-7:]
        rate = sum(daily[date] for date in dates) / len(dates)
        result["sample_days"] = len(dates)
        result["bytes_per_day"] = rate
        result["days_to_reserve"] = max(0, result["free_bytes"] - needed) / rate
    result["elapsed_seconds"] = policy.seconds + time.monotonic() - deadline
    return result
