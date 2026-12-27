"""Linux watchdog policy, exercised without a real systemd, GPU, camera or signal."""

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from evileye import watchdog_native as native
from evileye.deploy_monitor import linux_watchdog as wd
from evileye.deploy_monitor import probes


@pytest.fixture
def site(tmp_path, monkeypatch):
    # Never create fixture streams inside a configured deployment archive.
    for key in ("EVILEYE_DATA_DIR", "EVILEYE_DATA_ROOT"):
        monkeypatch.delenv(key, raising=False)
    tmp_path = tmp_path / "watchdog"
    tmp_path.mkdir()
    (tmp_path / "monitor").mkdir()
    (tmp_path / "configs").mkdir()
    (tmp_path / "logs").mkdir()
    (tmp_path / "configs" / "lab.json").write_text('{"record": {"enabled": false}}')
    return tmp_path


@pytest.mark.parametrize("streak,expected", [(1, 300), (2, 600), (4, 2400), (5, 3600),
                                             (55, 3600), (56, 3600), (63, 3600), (2336, 3600),
                                             (10**12, 3600)])
def test_saturates_before_shift(monkeypatch, streak, expected):
    monkeypatch.setattr(native, "RESTART_BACKOFF_BASE", 300)
    monkeypatch.setattr(native, "RESTART_BACKOFF_MAX", 3600)
    assert native.restart_delay(streak) == expected


def test_old_shell_counter_respected_then_migrated(site):
    monitor = site / "monitor"
    marker = monitor / ".restart_backoff"
    marker.write_text("2336\n")
    assert native._backoff_blocked(monitor)
    now = time.time()
    os.utime(marker, (now - 3601, now - 3601))
    assert not native._backoff_blocked(monitor)
    native._bump_backoff(monitor)
    assert json.loads(marker.read_text())["streak"] == 2337
    assert native._backoff_blocked(monitor)


def test_separate_recording_volume_and_split_camera(site):
    cfg = {
        "database": {"image_dir": "metadata"},
        "record": {"enabled": True, "out_dir": "archive", "allow_custom_out_dir": True},
        "pipeline": {"sources": [{"source_names": ["Cam1", "Cam2"]},
                                 {"source_names": ["Cam3"], "record": {"enabled": False}}],
                     "trackers": [{}]},
    }
    out = probes.output_paths(site, cfg)
    assert out.volumes == {site / "metadata", site / "archive"}
    assert out.streams == {(site / "archive", "Cam1-Cam2")}
    assert out.uses_shm
    cfg["record"]["allow_custom_out_dir"] = False
    assert probes.output_paths(site, cfg).volumes == {site / "metadata"}


def test_shm_and_data_free_blocks_are_checked_independently(site, monkeypatch):
    cfg = {"database": {"image_dir": "db"}, "pipeline": {"detectors": [{"execution_mode": "process"}]}}
    outputs = probes.output_paths(site, cfg)
    available = {site: 63, Path("/dev/shm"): 127}
    monkeypatch.setattr(Path, "is_dir", lambda path: path in available)
    monkeypatch.setattr(os, "access", lambda *_args: True)
    monkeypatch.setattr(os, "statvfs", lambda path: SimpleNamespace(
        f_flag=0, f_bavail=available[path], f_bfree=800, f_frsize=1024**2, f_files=1000, f_favail=20,
    ), raising=False)
    monkeypatch.setenv("EVILEYE_WATCHDOG_SHM_MIN_MIB", "128")
    monkeypatch.setenv("EVILEYE_WATCHDOG_DATA_MIN_MIB", "64")
    assert probes.capacity(outputs)[0] == ["data_low_space", "shm_low_space"]
    available[site] = 64
    assert probes.capacity(outputs)[0] == ["shm_low_space"]
    available[Path("/dev/shm")] = 128
    assert not probes.capacity(outputs)[0]


def test_missing_mount_must_not_fall_back_to_root(site, monkeypatch):
    archive = site / "disk" / "data"
    archive.mkdir(parents=True)
    cfg = {"database": {"image_dir": str(archive)}, "storage_monitor": {"required_mount": str(archive.parent)}}
    out = probes.output_paths(site, cfg)
    monkeypatch.setattr(Path, "is_mount", lambda path: False)
    assert probes.capacity(out)[0] == ["data_mount_unavailable"]
    cfg["pipeline"] = {"sources": [{"type": "VideoCaptureGStreamer"}]}
    assert probes.output_paths(site, cfg).uses_shm


@pytest.mark.parametrize("record", [
    {"enabled": False},
    {"enabled": True, "event_recording_enabled": True, "continuous_recording_enabled": False},
    {"enabled": True, "enabled_sources": {"0": False}},
])
def test_no_growth_required_for_disabled_and_event_only(site, record):
    out = probes.output_paths(site, {"record": record})
    assert not out.streams
    assert not out.uses_shm


def test_stream_progress_ignores_index_sidecars_and_empty_video(site):
    out = probes.output_paths(site, {"record": {"enabled": True}})
    assert out.journal.is_relative_to(site)
    now = time.time()
    folder = out.journal / "Streams" / time.strftime("%Y-%m-%d") / "Cam1"
    folder.mkdir(parents=True)
    (folder / "x.session.json").write_text("{}")
    (folder / "y.mp4.tmp").write_text("bytes")
    clip = folder / "x.mp4"
    clip.touch()
    assert not probes.stream_files(out, now)
    clip.write_bytes(b"frame")
    before = probes.stream_files(out, now)
    clip.touch()
    assert not probes.has_growth(before, probes.stream_files(out, now))
    clip.write_bytes(b"two frames")
    assert probes.has_growth(before, probes.stream_files(out, now))


def test_api_is_not_a_pipeline_log_and_similar_name_is_not_a_match(site):
    logs = site / "logs"
    pipeline = logs / "20261226_110000_evileye_main.log"
    pipeline.write_text("Starting system with CLI arguments: Namespace(config='configs/lab.json', gui=False)")
    (logs / "20261226_110001_evileye_main.log").write_text(
        "Starting system with CLI arguments: Namespace(config='configs/lab-other.json', gui=False)")
    (logs / "20261226_110002_evileye_main.log").write_text("playback_index warm cycle")
    assert probes.pipeline_log(site, "lab") == pipeline
    assert probes.pipeline_log(site, "missing") is None


def test_process_matching_requires_real_argv_and_same_site(site):
    prefix = ["python3", "/pkg/evileye/process.py", "--config"]
    for config in ("configs/lab.json", str(site / "configs" / "lab.json")):
        assert probes.role([*prefix, config], site, site, "lab.json") == "child"
    assert probes.role([*prefix, "configs/lab.json"], site / "another", site, "lab.json") is None
    assert probes.role([*prefix, "configs/lab.2.json"], site, site, "lab.json") is None
    assert probes.role(["/venv/evileye", "run", "lab.json"], site, site, "lab.json") == "cli"
    assert probes.role(["bash", "-c", "evileye run lab.json"], site, site, "lab.json") is None
    assert probes.role(["python", "-c", "from multiprocessing.spawn import spawn_main"], site, site, "lab.json") is None


def test_one_bundle_during_outage_then_single_recovery(site, monkeypatch):
    running = {}
    pulse = [0]
    monitor = site / "monitor"
    monkeypatch.setattr(wd, "target_processes", lambda *_args: running)
    monkeypatch.setattr(wd, "capacity", lambda out: (["shm_low_space"] if not running else [], []))
    monkeypatch.setattr(wd, "_high_memory", lambda *_args: False)
    monkeypatch.setattr(wd, "heartbeat", lambda *_args: pulse[0])
    runner = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(wd.subprocess, "run", runner)

    def check():
        return wd._inspect(site, "lab.json", monitor, True, False)

    opened = check()
    assert "shm_low_space" in opened["reason"] and opened["transition"] == "opened"
    ongoing = check()
    assert ongoing["transition"] == "ongoing" and ongoing["incident_id"] == opened["incident_id"]
    assert runner.call_count == 1 and runner.call_args.args[0][1].endswith("collect_incident.sh")
    assert not (monitor / ".restart_backoff").exists()
    running["child"] = SimpleNamespace(pid=112, environ=dict)
    pulse[0] = 1234
    assert check()["status"] == "starting"
    pulse[0] = 1239
    recovered = check()
    assert recovered["transition"] == "recovered"
    assert recovered["incident_id"] == opened["incident_id"]
    assert "transition" not in check()
    assert runner.call_count == 1


def test_single_heartbeat_followed_by_exit_is_not_a_success(site, monkeypatch):
    targets = iter([{"child": SimpleNamespace(pid=42)}, {}])
    monkeypatch.setattr(wd, "target_processes", lambda *_args: next(targets))
    monkeypatch.setattr(wd, "heartbeat", lambda *_args: 12345)
    monkeypatch.setattr(wd.time, "sleep", lambda *_args: None)
    with pytest.raises(RuntimeError, match="disappeared"):
        wd.wait_ready(site, "lab.json", 12300)
    assert not (site / "monitor" / ".restart_grace_until").exists()


def test_morning_report_counts_one_incident_and_recovery(site):
    monitor = site / "monitor"
    for change in ("opened", "ongoing", "ongoing", "recovered"):
        native._append_journal(monitor, {
            "timestamp": native._now_iso(), "transition": change,
            "status": "ok" if change == "recovered" else "incident",
        })
    report = native.morning_report(root=site).read_text(encoding="utf-8")
    assert "Incidents today: **1**" in report
    assert report.count("recovered") == 1


def test_heartbeat_must_match_pid_and_launch_time(site):
    monitor = site / "monitor"
    now = time.time()
    p = monitor / "event_heartbeat.json"
    p.write_text(json.dumps({"pid": 7, "updated_at": now}))
    assert not probes.heartbeat(monitor, 8)
    assert not probes.heartbeat(monitor, 7, now + 1)
    assert probes.heartbeat(monitor, 7, now - 1) == now


def test_linux_uninstall_only_own_units_and_idempotent(site, monkeypatch):
    monkeypatch.setattr(native.sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(site / ".config"))
    units = site / ".config/systemd/user"
    units.mkdir(parents=True)
    names = ("evileye-watchdog", "evileye-event-health", "evileye-morning-report")
    for name in names:
        (units / f"{name}.service").write_text(f"[Service]\nWorkingDirectory={site}\n")
        (units / f"{name}.timer").write_text("[Timer]\n")
    foreign = units / "evileye.service"
    foreign.touch()
    runner = Mock()
    monkeypatch.setattr(native.subprocess, "run", runner)
    assert native.uninstall_watchdog(root=site, dry_run=True)
    with pytest.raises(RuntimeError, match="Cannot verify"):
        native.uninstall_watchdog(root=site / "other")
    runner.assert_not_called()
    assert native.uninstall_watchdog(root=site)
    assert set(units.iterdir()) == {foreign}
    assert [c.args[0][-1] for c in runner.call_args_list if "disable" in c.args[0]] == [n + ".timer" for n in names]
    runner.reset_mock()
    assert native.uninstall_watchdog(root=site)
    runner.assert_not_called()


def test_checkout_monitor_assets_match_packaged_version():
    repo = Path(__file__).resolve().parents[3]

    def assets(path):
        return {p.relative_to(path): p.read_bytes() for sub in ("scripts", "systemd")
                for p in (path / sub).iterdir() if p.is_file()}

    assert assets(repo / "deploy/monitor") == assets(repo / "evileye/deploy_monitor")


def test_backoff_blocks_second_restart_and_hold_keeps_incident_open(site, monkeypatch):
    monitor = site / "monitor"
    monkeypatch.setattr(wd, "target_processes", lambda *_args: {})
    monkeypatch.setattr(wd, "capacity", lambda out: ([], []))
    runner = Mock(return_value=SimpleNamespace(returncode=1))
    monkeypatch.setattr(wd.subprocess, "run", runner)
    wd._inspect(site, "lab.json", monitor, True, False)
    wd._inspect(site, "lab.json", monitor, True, False)
    assert runner.call_count == 2  # one bundle, one failed restart
    assert native._backoff_blocked(monitor)
    native.set_manual_stop_cooldown(root=site)
    assert wd._inspect(site, "lab.json", monitor, True, False)["status"] == "restart_suppressed"
    assert (monitor / ".incident-lab.json").exists()


def test_startup_needs_new_heartbeat_and_real_growth(site, monkeypatch):
    (site / "configs" / "lab.json").write_text('{"record": {"enabled": true}}')
    pulse = iter([100, 100, 105, 110])
    sizes = iter([0, 0, 4096])
    monkeypatch.setattr(wd, "target_processes", lambda *_args: {"child": SimpleNamespace(pid=42)})
    monkeypatch.setattr(wd, "heartbeat", lambda *_args: next(pulse))
    files = Mock(side_effect=lambda *args: {"session.mp4": (next(sizes), 0)})
    monkeypatch.setattr(wd, "stream_files", files)
    monkeypatch.setattr(wd.time, "sleep", lambda *_args: None)
    monkeypatch.setenv("POST_BOOT_SETTLE_SEC", "0")
    wd.wait_ready(site, "lab.json", 99)
    assert files.call_count == 3
    assert native.restart_grace_active(site)


def test_installer_rerun_updates_scripts_and_only_expected_timers(site):
    bash = Path("C:/Program Files/Git/bin/bash.exe") if os.name == "nt" else Path(shutil.which("bash") or "")
    if not bash.is_file():
        pytest.skip("Bash unavailable")
    # Use a private config tree and a mock shell function. No real systemctl or bus.
    root = Path(__file__).resolve().parents[3]
    script = (root / "evileye/deploy_monitor/scripts/install_timer.sh").as_posix()
    commands = r"""
set -eu
export HOME=$PWD XDG_CONFIG_HOME=$PWD/.config
export EVILEYE_WATCHDOG_PYTHON=/usr/bin/python3
export DEPLOY_DIR=$PWD EVILEYE_WATCHDOG_SHM_MIN_MIB=192
systemctl() { echo "$*" >>"$HOME/calls"; }
export -f systemctl
bash "$1"
echo "stale" >monitor/scripts/health_check.sh
bash "$1"
"""
    subprocess.run([str(bash), "-c", commands, "test", script], cwd=site, check=True, capture_output=True)
    enabled = [s for s in (site / "calls").read_text().splitlines() if "enable" in s]
    assert len(enabled) == 6
    assert {s.split()[-1] for s in enabled} == {
        "evileye-event-health.timer", "evileye-watchdog.timer", "evileye-morning-report.timer"}
    assert "stale" not in (site / "monitor/scripts/health_check.sh").read_text()
    assert "EVILEYE_WATCHDOG_SHM_MIN_MIB=192" in (
        site / ".config/systemd/user/evileye-watchdog.service").read_text()
    # When both timers fire together, poll must release the shared health lock
    # before the full check starts. A full check alone must not trigger a poll.
    for folder in (site / ".config/systemd/user", site / "monitor/systemd",
                   root / "evileye/deploy_monitor/systemd"):
        unit = (folder / "evileye-watchdog.service").read_text().split("[Service]", 1)[0]
        assert "After=network.target evileye-event-health.service" in unit.splitlines()
        assert not any("evileye-event-health.service" in line for line in unit.splitlines()
                       if line.startswith(("Requires=", "Wants=")))
