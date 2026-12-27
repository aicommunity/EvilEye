"""One Linux policy for the 5-minute timer, the fast event poll and watchdog-check."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import psutil

from evileye.core.runtime_identity import capture_outage_restarts_pipeline
from evileye.deploy_monitor.event_health import evaluate
from evileye.deploy_monitor.probes import (
    as_path,
    capacity,
    has_growth,
    heartbeat,
    journal_stale,
    output_paths,
    pipeline_log,
    read_json,
    recent_media,
    stream_files,
    target_processes,
)
from evileye.watchdog_native import (
    _append_journal,
    _backoff_blocked,
    _bump_backoff,
    _grace_active,
    _log_watchdog,
    _now_iso,
    _reset_backoff,
    _set_grace,
    _write_state,
    config_scope_stem,
    manual_stop_active,
    set_manual_stop_cooldown,
)


def _write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    tmp.replace(path)


def _tail(path: Path | None, length: int = 65536) -> str:
    if path:
        try:
            with path.open("rb") as stream:
                stream.seek(max(0, path.stat().st_size - length))
                return stream.read().decode(errors="replace")
        except OSError:
            pass
    return ""


def _scripts(monitor: Path) -> Path:
    package = Path(__file__).parent / "scripts"
    return package if (package / "restart_evileye.sh").is_file() else monitor / "scripts"


def _event_health(monitor: Path, pid: int, now: float) -> tuple[str, bool]:
    state = monitor / ".event_health_state.json"
    changed, error = evaluate(read_json(monitor / "event_heartbeat.json"), pid, read_json(state), now)
    stamp = heartbeat(monitor, pid)
    if not stamp:
        changed.pop("first_healthy", None)
    first = changed.setdefault("first_healthy", stamp) if stamp else 0
    _write(state, changed)
    return error, bool(first and stamp > first)


def _high_memory(monitor: Path, env: dict, child: int) -> bool:
    # Ignore stale samples from an earlier process even if the collector fails.
    path = Path(env.get("MEMORY_JOURNAL") or monitor / "memory_journal.jsonl")
    try:
        proc = subprocess.run(
            ["bash", str(_scripts(monitor) / "collect_memory_snapshot.sh")],
            env=env, capture_output=True, timeout=30, check=True, text=True,
        )
        _log_watchdog(monitor, proc.stdout.strip())
        entry = json.loads(_tail(path).splitlines()[-1])
        if entry["child_pid"] != child:
            return False
        high = entry["tree"]["rss_gb"] >= float(env.get("EVILEYE_MEMORY_RSS_GB_LIMIT", "28"))
    except (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.SubprocessError):
        _log_watchdog(monitor, "Memory snapshot unavailable")
        return False
    marker = monitor / ".memory_high_water_streak"
    last = read_json(marker)
    streak = (last.get("count", 0) if last.get("pid") == child else 0) + 1 if high else 0
    _write(marker, {"pid": child, "count": streak})
    return streak >= int(env.get("EVILEYE_MEMORY_STREAK", "3"))


def transition(monitor: Path, config: str, entry: dict, *, recovered: bool) -> str | None:
    """Group consecutive failures. A hold, grace period or first pulse cannot close one."""
    marker = monitor / f".incident-{config_scope_stem(config)}.json"
    current = read_json(marker)
    if entry["status"] == "incident":
        first = not current
        if first:
            current = {
                "id": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ"),
                "opened_at": entry["timestamp"], "initial_reason": entry["reason"],
            }
        current.update(last_seen=entry["timestamp"], reason=entry["reason"], checks=current.get("checks", 0) + 1)
        _write(marker, current)
        entry.update(incident_id=current["id"], incident_checks=current["checks"],
                     transition="opened" if first else "ongoing")
        return current["id"] if first else None
    if current and recovered:
        entry.update(incident_id=current["id"], transition="recovered", incident_checks=current["checks"])
        bundle = monitor / "incidents" / current["id"]
        if bundle.is_dir():
            _write(bundle / "recovery.json", {**current, "recovered_at": entry["timestamp"]})
        marker.unlink(missing_ok=True)
        _log_watchdog(monitor, f"Recovered: incident={current['id']} checks={current['checks']}")
    return None


def _manual_or_scheduled(site: Path, monitor: Path, log: Path | None, now: float) -> bool:
    text = _tail(log)
    if not text:
        return False
    marker = monitor / ".watchdog_restarting"
    restarting = marker.is_file() and now - marker.stat().st_mtime < 600
    for line in reversed(text.splitlines()):
        try:
            age = now - datetime.fromisoformat(line[:19]).timestamp()
        except (ValueError, OverflowError, OSError):
            continue
        if 0 <= age < 300:
            if "terminating process pid=" in line and "for scheduled restart" in line:
                return True
            if (not restarting and "Database journal closed" in line
                    and "Events journal closed" in text and "aboutToQuit" in text):
                set_manual_stop_cooldown(root=site, seconds=int(os.getenv("MANUAL_STOP_COOLDOWN_SEC", "3600")))
                return True
    return False


def _inspect(site: Path, config: str, monitor: Path, do_restart: bool, poll: bool) -> dict:
    now = time.time()
    env = dict(os.environ, CONFIG_NAME=config, DEPLOY_DIR=str(site), MONITOR_DIR=str(monitor),
               EVILEYE_SITE_DIR=str(site), EVILEYE_WATCHDOG_PYTHON=sys.executable)
    reasons = []
    try:
        targets = target_processes(site, config)
    except RuntimeError:
        targets = {}
        reasons.append("ambiguous_cmdline")
    child = targets.get("child")
    cli = targets.get("cli")
    pid = child.pid if child else None
    error, progress = _event_health(monitor, pid, now) if pid else ("", False)
    if poll and not error and (not progress or not (monitor / f".incident-{config_scope_stem(config)}.json").exists()):
        return {}
    log = pipeline_log(site, config, child)
    try:
        age = int(now - log.stat().st_mtime) if log else None
    except OSError:
        age = None
    cfg = read_json(as_path(site, config))
    outputs = output_paths(site, cfg)
    blocked, volumes = capacity(outputs) if cfg else (["config_unavailable"], [])
    restart = not pid and not reasons
    fresh = False
    held = manual_stop_active(site) or _grace_active(monitor)
    if not pid:
        if not held and _manual_or_scheduled(site, monitor, log, now):
            held = True
        if not cli:
            reasons.append("cli_process_missing")
        reasons.append("child_process_missing")
    else:
        files = stream_files(outputs, now) if outputs.streams else {}
        media = recent_media(files, now) if files else False
        # A touched old clip or a warm index must never confirm recovery.
        if media:
            baseline_path = monitor / f".media-{config_scope_stem(config)}.json"
            baseline = read_json(baseline_path)
            grew = has_growth(baseline, files) if baseline else False
            _write(baseline_path, files)
        else:
            grew = False
        fresh = bool(progress and (not outputs.streams or grew))
        if error:
            reasons.append("event_health:" + error)
            restart = capture_outage_restarts_pipeline([error]) or bool(outputs.streams and not media)
        elif not progress:
            reasons.append("heartbeat_pending")
        if outputs.streams and not media:
            reasons.append("streams_stale")
        elif media and not grew:
            reasons.append("stream_growth_pending")
        if media and journal_stale(outputs, now):
            reasons.append("detection_stale")
        if not poll and _high_memory(monitor, env, pid):
            reasons.append("memory_high_water")
            restart = True
    reasons.extend(blocked)
    pending = held and not pid and not blocked
    if pending:
        status = "restart_suppressed"
    elif reasons and set(reasons) <= {"heartbeat_pending", "stream_growth_pending"}:
        status = "starting"
    else:
        status = "incident" if reasons else "ok"
    entry = {
        "timestamp": _now_iso(), "status": status, "reason": ";".join(reasons) or "healthy",
        "cli_pid": cli.pid if cli else None, "child_pid": pid, "config": config,
        "log_file": str(log) if log else None, "log_age_sec": age,
        "volumes": volumes, "recording_expected": bool(outputs.streams),
    }
    incident = transition(monitor, config, entry, recovered=fresh and not reasons)
    _append_journal(monitor, entry)
    _write_state(monitor, {**read_json(monitor / "state.json"), **entry,
                           "deploy_dir": str(site), "transition": entry.get("transition"),
                           "incident_id": entry.get("incident_id")})
    _log_watchdog(monitor, f"health status={status} reason={entry['reason']} pid={pid}")
    if incident:
        try:
            subprocess.run(
                ["bash", str(_scripts(monitor) / "collect_incident.sh"), entry["reason"], incident],
                env=env, timeout=30, check=True,
            )
        except (OSError, subprocess.SubprocessError):
            _log_watchdog(monitor, f"Incident bundle incomplete: {incident}")
    if fresh and not reasons:
        _reset_backoff(monitor)
    elif do_restart and restart and not held and not blocked and not _backoff_blocked(monitor):
        _bump_backoff(monitor)
        result = subprocess.run(
            ["bash", str(_scripts(monitor) / "restart_evileye.sh"), entry["reason"]], env=env, check=False,
        )
        if result.returncode:
            _log_watchdog(monitor, "Restart failed")
    return entry


def check(site: Path, config: str, *, do_restart: bool = True, poll: bool = False) -> dict:
    import fcntl

    monitor = site / "monitor"
    monitor.mkdir(exist_ok=True)
    (monitor / "incidents").mkdir(exist_ok=True)
    with (monitor / ".event_health_lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "busy", "reason": "watchdog_check_in_progress"}
        return _inspect(site, config, monitor, do_restart, poll)


def stop_owners(site: Path, config: str) -> None:
    # psutil rechecks process creation time before signaling a PID. Never scan
    # the whole host for Python multiprocessing workers or signal a shared group.
    owners = list(target_processes(site, config).values())
    workers = []
    for proc in owners:
        try:
            workers.extend(proc.children(recursive=True))
            proc.terminate()
        except psutil.NoSuchProcess:
            continue
    _, alive = psutil.wait_procs(owners, timeout=int(os.getenv("GRACEFUL_STOP_SEC", "25")))
    for proc in alive:
        try:
            proc.kill()
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs(alive, timeout=2)
    if alive or target_processes(site, config):
        raise RuntimeError("owner survived SIGKILL or was replaced")
    for proc in workers:
        try:
            if any("multiprocessing.spawn" in arg for arg in proc.cmdline()):
                proc.terminate()
        except psutil.NoSuchProcess:
            pass


def wait_ready(site: Path, config: str, launched_at: float) -> None:
    """Check two distinct live heartbeats, and actual growth if recording."""
    monitor = site / "monitor"
    outputs = output_paths(site, read_json(as_path(site, config)))
    deadline = time.monotonic() + int(os.getenv("BOOT_WAIT_SEC", "120"))
    settle = int(os.getenv("POST_BOOT_SETTLE_SEC", "20"))
    first, first_at, baseline, child = 0.0, 0.0, {}, None
    while time.monotonic() < deadline:
        current = target_processes(site, config).get("child")
        if child is not None and current != child:
            raise RuntimeError("process disappeared during startup")
        if current:
            child = current
            stamp = heartbeat(monitor, child.pid, launched_at)
            if stamp and not first:
                first, first_at = stamp, time.monotonic()
                baseline = stream_files(outputs, time.time())
            elif (stamp > first and time.monotonic() - first_at >= settle
                  and (not outputs.streams or has_growth(baseline, stream_files(outputs, time.time())))):
                _log_watchdog(monitor, f"Restart OK: child_pid={child.pid}, heartbeat and recording verified")
                _set_grace(monitor)
                _reset_backoff(monitor)
                return
        time.sleep(2)
    raise RuntimeError("no confirmed pipeline progress before startup timeout")


def main(argv: list[str]) -> int:
    site = Path(os.environ["DEPLOY_DIR"]).resolve()
    config = os.environ["CONFIG_NAME"]
    action = argv[1]
    if action in ("poll", "health"):
        check(site, config, poll=action == "poll")
    elif action == "stop":
        stop_owners(site, config)
    elif action == "preflight":
        cfg = read_json(as_path(site, config))
        failures = capacity(output_paths(site, cfg))[0] if cfg else ["config_unavailable"]
        if failures or manual_stop_active(site):
            raise RuntimeError("restart suppressed: " + (";".join(failures) or "manual_stop"))
    elif action == "ready":
        wait_ready(site, config, float(argv[2]))
    elif action == "log":
        print(pipeline_log(site, config, target_processes(site, config).get("child")) or "")
    elif action in ("cli", "child"):
        target = target_processes(site, config).get(action)
        print(target.pid if target else "")
    else:
        raise ValueError(f"Unknown watchdog command {action}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv))
    except RuntimeError as exc:
        _log_watchdog(Path(os.environ["MONITOR_DIR"]), str(exc))
        raise SystemExit(str(exc))
