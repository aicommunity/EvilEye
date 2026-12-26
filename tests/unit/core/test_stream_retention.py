"""Destructive cases operate exclusively on the pytest temporary tree."""
import os
import struct
from datetime import datetime
from types import SimpleNamespace

import pytest

from evileye.core import stream_retention as sr
from evileye.core.storage_monitor import StorageMonitor
from evileye.video_recorder.session_sidecar import sidecar_path_for_segment

NOW = datetime(2026, 12, 26, 12).timestamp()
DAY = 86400


def segment(root, age, camera="Cam1", *, part=0, duration=60):
    start = NOW - age * DAY - duration
    stamp = datetime.fromtimestamp(start)
    directory = root / "Streams" / stamp.strftime("%Y-%m-%d") / camera
    directory.mkdir(parents=True, exist_ok=True)
    file = directory / f"{camera}_{stamp:%Y%m%d_%H%M%S}_0_{part:05d}.mp4"
    header = struct.pack(">BBBBIIII", 0, 0, 0, 0, 0, 0, 1000, duration * 1000)
    file.write_bytes(struct.pack(">I4sI4sI4sI4s", 16, b"mdat", 0, b"data", 36, b"moov", 28, b"mvhd") + header)
    os.utime(file, (start + duration,) * 2)
    return file


def disk(monkeypatch, fn):
    monkeypatch.setattr(sr.shutil, "disk_usage", lambda _: SimpleNamespace(total=1000, free=fn()))


def test_preview_matches_apply_and_preserves_cutoff(tmp_path, monkeypatch):
    disk(monkeypatch, lambda: 150)
    old = segment(tmp_path, 31)
    boundary = segment(tmp_path, 30)
    crossing = segment(tmp_path, 30 - 15 / DAY)
    young = segment(tmp_path, 29)
    selected = []
    preview = sr.run_cycle(tmp_path, sr.Policy(), now=NOW, report=lambda i, r: selected.append((i.path, r)))
    assert old.exists() and preview["deleted"] == 0
    assert selected == [(old, "expired")]
    result = sr.run_cycle(tmp_path, sr.Policy(apply=True), now=NOW)
    assert result["deleted_bytes"] == preview["selected_bytes"] == 52
    assert not old.exists() and boundary.exists() and crossing.exists() and young.exists()
    assert result["days_to_reserve"] > 0


def test_pressure_stops_at_exact_reserve_then_archive_grows_again(tmp_path, monkeypatch):
    newest = segment(tmp_path, 1, "Cam1")
    middle = segment(tmp_path, 2, "Cam2")
    oldest = segment(tmp_path, 3, "Cam4")
    disk(monkeypatch, lambda: 80 if oldest.exists() else 100)
    policy = sr.Policy(days=7, apply=True)
    result = sr.run_cycle(tmp_path, policy, now=NOW)
    assert result["expired"] == 0 and result["pressure"] == 1
    assert result["target_days"] == 7 and not result["reserve_unmet"]
    assert not oldest.exists() and newest.exists() and middle.exists()
    assert sr.run_cycle(tmp_path, policy, now=NOW)["deleted"] == 0


def test_retention_uses_real_free_space_and_limits_batch(tmp_path, monkeypatch):
    files = [segment(tmp_path, i) for i in [31, 29, 1]]
    disk(monkeypatch, lambda: 80)  # space not reclaimed, e.g. open readers
    result = sr.run_cycle(tmp_path, sr.Policy(apply=True, limit=2), now=NOW)
    assert result["no_space_reclaimed"] and result["reserve_unmet"]
    assert result["expired"] == result["pressure"] == 1
    assert [f.exists() for f in files] == [False, False, True]


def test_excludes_active_unrecognized_marked_and_metadata(tmp_path, monkeypatch):
    disk(monkeypatch, lambda: 0)
    marked = segment(tmp_path, 45)
    keep = marked.with_suffix(".mp4.keep")
    keep.touch()
    active = segment(tmp_path, 0)
    sidecar = sidecar_path_for_segment(segment(tmp_path, 40))
    sidecar.write_text("{", encoding="utf-8")
    broken = segment(tmp_path, 41)
    broken.write_bytes(b"unfinished")
    os.utime(broken, (NOW - 40 * DAY,) * 2)
    for name in ("notes.mp4", "metadata.json", "other.jpg"):
        (marked.parent / name).write_bytes(b"data")
    for tree in ("Events", "Detections", "spool"):
        dst = tmp_path / tree / "2026-01-01" / "Cam1"
        dst.mkdir(parents=True)
        (dst / marked.name).write_bytes(marked.read_bytes())
    before = {p for p in tmp_path.rglob("*") if p.is_file()}
    result = sr.run_cycle(tmp_path, sr.Policy(apply=True), now=NOW)
    assert result["reserve_unmet"] and result["protected"] == 1 and not result["deleted"]
    assert active.exists() and all(p.exists() for p in before)


def test_recheck_on_replacement_or_late_protection(tmp_path, monkeypatch):
    disk(monkeypatch, lambda: 500)
    item = segment(tmp_path, 40)
    original = sr._unchanged

    def change(*args):
        item.write_bytes(b"live")
        return original(*args)

    monkeypatch.setattr(sr, "_unchanged", change)
    assert sr.run_cycle(tmp_path, sr.Policy(apply=True), now=NOW)["deleted"] == 0
    assert item.read_bytes() == b"live"


def test_exclusive_mount_and_stop(tmp_path):
    item = segment(tmp_path, 40)
    with sr.archive_lease(tmp_path), pytest.raises(OSError):
        sr.run_cycle(tmp_path, sr.Policy(apply=True), now=NOW)
    with pytest.raises(OSError, match="mount"):
        sr.run_cycle(tmp_path, sr.Policy(apply=True), mount=str(tmp_path / "absent"))
    assert sr.run_cycle(tmp_path, sr.Policy(apply=True), stop=lambda: True)["budget_reached"]
    assert item.exists()


def test_explicit_migration_keeps_event_policy_and_reconciles_old_fields(tmp_path):
    params = {"record": {"retention_days": 7, "min_free_space_pct": 80},
              "database": {"image_dir": str(tmp_path)}, "pipeline": {"sources": [{"record": {"retention_days": 7}}]},
              "storage_monitor": {"mode": "apply", "max_dir_size_gb": 200, "check_interval_sec": 900,
                                  "min_free_space_pct": 10, "retention_days": {"streaming_video": 30, "event_videos": 3}}}
    root, cfg = sr.storage_settings(params)
    assert cfg["mode"] == "preview" and cfg["conflicts"]
    sr.set_stream_policy(params, params["storage_monitor"])
    root, cfg = sr.storage_settings(params)
    assert not cfg["conflicts"] and "max_dir_size_gb" not in cfg
    assert root == tmp_path.resolve() and cfg["check_interval_seconds"] == 900
    assert params["record"]["min_free_space_pct"] == 10
    assert params["pipeline"]["sources"][0]["record"]["retention_days"] == 30
    assert cfg["retention_days"]["event_videos"] == 3 and StorageMonitor(str(root), cfg).policy.apply
    assert not StorageMonitor(str(root), {"retention_days": 7}).policy.apply
    with pytest.raises(ValueError):
        sr.normalize_config({"min_free_space_pct": 80, "min_free_space_percent": 10})


def test_first_batch_is_bounded_even_across_days(tmp_path, monkeypatch):
    disk(monkeypatch, lambda: 200)
    files = [segment(tmp_path, age) for age in (34, 33, 32, 31)]
    result = sr.run_cycle(tmp_path, sr.Policy(apply=True, limit=1), now=NOW)
    assert result["budget_reached"] and result["deleted"] == 1
    assert [f.exists() for f in files] == [False, True, True, True]


def test_cross_midnight_and_out_of_order_folders(tmp_path, monkeypatch):
    disk(monkeypatch, lambda: 80)
    earlier = segment(tmp_path, 3.5, "Cam1")
    later = segment(tmp_path, 3.5 - 60 / DAY, "Cam2")
    os.utime(earlier, (later.stat().st_mtime + 90,) * 2)
    selected = []
    sr.run_cycle(tmp_path, sr.Policy(), now=NOW, report=lambda i, r: selected.append(i.path))
    assert selected == [later]


def test_hardlinked_and_protected_day(tmp_path, monkeypatch):
    disk(monkeypatch, lambda: 0)
    item = segment(tmp_path, 35)
    os.link(item, tmp_path / "copy.mp4")
    protected = segment(tmp_path, 40)
    (protected.parent.parent / ".keep").touch()
    result = sr.run_cycle(tmp_path, sr.Policy(apply=True), now=NOW)
    assert result["deleted"] == 0 and item.exists() and protected.exists()


def test_lifecycle_can_stop_during_startup_delay_and_restart(tmp_path):
    monitor = StorageMonitor(str(tmp_path), {"initial_delay_seconds": 3600})
    monitor.start()
    first = monitor._monitor_thread
    monitor.start()
    assert first is monitor._monitor_thread and monitor.get_runtime_stats()["running"]
    monitor.stop()
    assert not monitor.get_runtime_stats()["running"]
    monitor.start()
    assert monitor._monitor_thread is not first
    monitor.stop()


def test_single_survivor_respects_session_offset(tmp_path):
    from evileye.api.core.playback_service import _resolve_segment_starts
    file = segment(tmp_path, 10, part=2)
    anchor = NOW - 10 * DAY - 3660
    sidecar_path_for_segment(file).write_text(f'{{"start_ts": {int(anchor)}}}', encoding="utf-8")
    assert _resolve_segment_starts([(str(file), anchor, 2)], configured_length=1800) == [
        (str(file), anchor + 3600)
    ]
