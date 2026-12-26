"""Native Windows (and cross-platform) watchdog for host pip deployments."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from evileye.core.paths import logs_dir, monitor_dir, site_root
from evileye.core.process_control import pid_exists, terminate_tree_gracefully

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None  # type: ignore

LOG_STALE_SEC = int(os.environ.get("EVILEYE_WATCHDOG_LOG_STALE_SEC", "600"))
RESTART_GRACE_SEC = int(os.getenv("EVILEYE_WATCHDOG_GRACE_SEC", os.getenv("RESTART_GRACE_SEC", "900")))
RESTART_BACKOFF_BASE = int(os.getenv("EVILEYE_WATCHDOG_BACKOFF_BASE", os.getenv("RESTART_BACKOFF_BASE_SEC", "300")))
RESTART_BACKOFF_MAX = int(os.getenv("EVILEYE_WATCHDOG_BACKOFF_MAX", os.getenv("RESTART_BACKOFF_MAX_SEC", "3600")))
TASK_NAME = "EvilEyeWatchdog"
MORNING_TASK_NAME = "EvilEyeMorningReport"


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat()


def _ensure_monitor(root: Path) -> Path:
    mdir = monitor_dir(root)
    (mdir / "incidents").mkdir(parents=True, exist_ok=True)
    (mdir / "reports").mkdir(parents=True, exist_ok=True)
    return mdir


def _append_journal(mdir: Path, entry: dict[str, Any]) -> None:
    path = mdir / "journal.jsonl"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _write_state(mdir: Path, payload: dict[str, Any]) -> None:
    payload = dict(payload)
    payload["updated_at"] = _now_iso()
    (mdir / "state.json").write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _log_watchdog(mdir: Path, message: str) -> None:
    line = f"{_now_iso()} {message}\n"
    with (mdir / "watchdog.log").open("a", encoding="utf-8") as handle:
        handle.write(line)


def _config_stem(config: str) -> str:
    name = Path(config).name
    if name.endswith(".json"):
        name = name[:-5]
    return name


def config_scope_stem(config: str | Path) -> str:
    """Sanitize config stem for systemd unit names (a-z0-9-, max 200)."""
    raw = _config_stem(str(config)).lower()
    cleaned = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
    if not cleaned:
        cleaned = "pipeline"
    return cleaned[:200]


def scope_unit_name_for_config(config: str | Path) -> str:
    """Return transient scope unit name without .scope suffix: evileye-run-<stem>."""
    return f"evileye-run-{config_scope_stem(config)}"


def pipeline_stdout_log_path(root: Path, config: str | Path) -> Path:
    """Per-config stdout log under monitor/."""
    stem = config_scope_stem(config)
    return monitor_dir(root) / f"pipeline_stdout_{stem}.log"


def _latest_main_log(root: Path) -> Optional[Path]:
    log_root = logs_dir(root)
    if not log_root.exists():
        return None
    files = sorted(log_root.glob("*_evileye_main.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    return files[0] if files else None


def _grace_active(mdir: Path) -> bool:
    marker = mdir / ".restart_grace_until"
    if not marker.exists():
        return False
    try:
        until = float(marker.read_text(encoding="utf-8").strip())
        return time.time() < until
    except Exception:
        return False


def _set_grace(mdir: Path) -> None:
    (mdir / ".restart_grace_until").write_text(str(time.time() + RESTART_GRACE_SEC), encoding="utf-8")


def restart_delay(streak: int) -> int:
    """Saturate before exponentiation, including old four-digit Linux counters."""
    limit = min(3600, max(1, RESTART_BACKOFF_MAX))
    exponent = min(limit.bit_length(), max(0, streak - 1))
    return min(limit, max(1, RESTART_BACKOFF_BASE) << exponent)


def _read_backoff(marker: Path) -> tuple[int, float]:
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        # Older host timers store a single integer, using mtime as the last attempt.
        if isinstance(data, int) and data > 0:
            return data, marker.stat().st_mtime + restart_delay(data)
        if isinstance(data, dict):
            return max(0, int(data["streak"])), float(data["until"])
    except (OSError, KeyError, ValueError, TypeError, OverflowError):
        pass
    return 0, 0


def _backoff_blocked(mdir: Path) -> bool:
    return time.time() < _read_backoff(mdir / ".restart_backoff")[1]


def _bump_backoff(mdir: Path) -> None:
    marker = mdir / ".restart_backoff"
    streak = _read_backoff(marker)[0] + 1
    delay = restart_delay(streak)
    tmp = marker.with_name(".restart_backoff.tmp")
    tmp.write_text(
        json.dumps({"streak": streak, "until": time.time() + delay}, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp.replace(marker)


def _reset_backoff(mdir: Path) -> None:
    marker = mdir / ".restart_backoff"
    if marker.exists():
        marker.unlink()


def manual_stop_active(root: Optional[Path] = None) -> bool:
    mdir = _ensure_monitor(site_root(root))
    marker = mdir / ".manual_stop_until"
    if not marker.exists():
        return False
    try:
        until = float(marker.read_text(encoding="utf-8").strip())
        return time.time() < until
    except Exception:
        return False


def restart_grace_active(root: Optional[Path] = None) -> bool:
    return _grace_active(_ensure_monitor(site_root(root)))


def set_manual_stop_cooldown(*, seconds: int = 3600, root: Optional[Path] = None) -> None:
    mdir = _ensure_monitor(site_root(root))
    until = time.time() + max(1, int(seconds))
    (mdir / ".manual_stop_until").write_text(str(until), encoding="utf-8")


def clear_manual_stop_cooldown(root: Optional[Path] = None) -> None:
    marker = _ensure_monitor(site_root(root)) / ".manual_stop_until"
    if marker.exists():
        marker.unlink()


def set_restart_grace(*, seconds: Optional[int] = None, root: Optional[Path] = None) -> None:
    mdir = _ensure_monitor(site_root(root))
    duration = RESTART_GRACE_SEC if seconds is None else max(1, int(seconds))
    (mdir / ".restart_grace_until").write_text(str(time.time() + duration), encoding="utf-8")


def _systemctl_stop_reset_scope(unit_name: str) -> None:
    """Stop and reset-failed a user scope unit (unit_name may include .scope)."""
    name = unit_name if unit_name.endswith(".scope") else f"{unit_name}.scope"
    subprocess.run(["systemctl", "--user", "stop", name], check=False, capture_output=True)
    subprocess.run(["systemctl", "--user", "reset-failed", name], check=False, capture_output=True)


def _list_evileye_run_scopes() -> list[str]:
    """Return active/inactive evileye-run*.scope unit names (with .scope suffix)."""
    proc = subprocess.run(
        [
            "systemctl",
            "--user",
            "list-units",
            "--all",
            "--type=scope",
            "--no-legend",
            "--no-pager",
            "evileye-run*.scope",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    names: list[str] = []
    for line in (proc.stdout or "").splitlines():
        parts = line.split()
        if not parts:
            continue
        unit = parts[0]
        if unit.startswith("evileye-run") and unit.endswith(".scope"):
            names.append(unit)
    return names


def stop_evileye_run_scope(
    *,
    config: str | Path | None = None,
    stop_all: bool = False,
) -> None:
    """Stop transient pipeline scope(s).

    - config set: stop only ``evileye-run-<stem>.scope`` (plus legacy ``evileye-run.scope``
      when stem matches the sole historical name).
    - stop_all: stop all ``evileye-run*.scope`` including legacy ``evileye-run.scope``.
    - neither: legacy behaviour — stop ``evileye-run.scope`` only (compat).
    """
    if not sys.platform.startswith("linux"):
        return
    if shutil.which("systemctl") is None:
        return

    if stop_all:
        seen: set[str] = set()
        for unit in _list_evileye_run_scopes():
            seen.add(unit)
            _systemctl_stop_reset_scope(unit)
        # Always clear legacy name even if list-units missed it.
        if "evileye-run.scope" not in seen:
            _systemctl_stop_reset_scope("evileye-run.scope")
        return

    if config is not None:
        unit = scope_unit_name_for_config(config)
        _systemctl_stop_reset_scope(unit)
        return

    _systemctl_stop_reset_scope("evileye-run.scope")


def _arg_matches_config(arg: str, config: str) -> bool:
    """True when an argv element is this config file, not a longer similar name."""
    candidate = Path(str(arg))
    expected = Path(config)
    return candidate.stem == _config_stem(config) or candidate.name == expected.name


def cmdline_matches_target(cmdline: list[str], config: str, *, kind: str) -> bool:
    args = [str(part) for part in cmdline if str(part)]
    if kind == "cli":
        if "run" not in args:
            return False
        if not any("evileye" in part.lower() or "cli_wrapper" in part.lower() for part in args):
            return False
        later = args[args.index("run") + 1 :]
        return any(_arg_matches_config(arg, config) for arg in later)
    if not any("process.py" in part or "process_wrapper" in part for part in args):
        return False
    return any(_arg_matches_config(arg, config) for arg in args)


def pid_record_path(root: Optional[Path], config: str) -> Path:
    """TD-AUD-T8: PID record for one pipeline config, under <site>/monitor/pids."""
    from evileye.site_runtime_guard import config_basename

    return _ensure_monitor(site_root(root)) / "pids" / f"{config_basename(config)}.json"


def write_pid_record(config: str, *, cli_pid: int = 0, child_pid: int = 0,
                     root: Optional[Path] = None) -> None:
    """Persist the PIDs of a spawned pipeline (best effort, never raises)."""
    try:
        import json
        import time as _time

        path = pid_record_path(root, config)
        record = {"config": config, "cli": int(cli_pid or 0), "child": int(child_pid or 0),
                  "updated": _time.time()}
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                record["cli"] = record["cli"] or int(existing.get("cli") or 0)
                record["child"] = record["child"] or int(existing.get("child") or 0)
        except Exception:
            pass
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record), encoding="utf-8")
    except Exception:
        pass


def read_pid_record(config: str, root: Optional[Path] = None) -> dict[str, int]:
    """Return a live PID record {cli, child} or empty dict when unusable."""
    import json

    try:
        record = json.loads(pid_record_path(root, config).read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(record, dict):
        return {}
    result: dict[str, int] = {}
    for key in ("cli", "child"):
        pid = int(record.get(key) or 0)
        if pid > 0 and pid_exists(pid):
            result[key] = pid
    return result if result else {}


def clear_pid_record(config: str, root: Optional[Path] = None) -> None:
    try:
        pid_record_path(root, config).unlink(missing_ok=True)
    except Exception:
        pass


def find_cli_and_child(config: str, root: Optional[Path] = None) -> tuple[Optional[int], Optional[int]]:
    """Match the config as its own argv element.

    More than one match is ambiguous: return no PID rather than killing an
    arbitrary process. ``find_cli_and_child.last_ambiguous`` records that case.
    """
    # TD-AUD-T8: prefer the PID record written at spawn time - exact PIDs,
    # no argv ambiguity. The argv scan below remains the fallback.
    record = read_pid_record(config, root=root)
    if record:
        find_cli_and_child.last_ambiguous = False
        return record.get("cli"), record.get("child")
    find_cli_and_child.last_ambiguous = False
    if psutil is None:
        return None, None
    cli_pids: list[int] = []
    child_pids: list[int] = []
    for proc in psutil.process_iter(["pid", "cmdline"]):
        try:
            cmdline = [str(part) for part in (proc.info.get("cmdline") or [])]
            pid = int(proc.info["pid"])
        except (psutil.Error, TypeError, ValueError):
            continue
        if cmdline_matches_target(cmdline, config, kind="cli"):
            cli_pids.append(pid)
        if cmdline_matches_target(cmdline, config, kind="child"):
            child_pids.append(pid)
    if len(cli_pids) > 1 or len(child_pids) > 1:
        find_cli_and_child.last_ambiguous = True
        return None, None
    cli = cli_pids[0] if cli_pids else None
    child = child_pids[0] if child_pids else None
    return cli, child


find_cli_and_child.last_ambiguous = False


def health_check(*, config: str, root: Optional[Path] = None, do_restart: bool = True) -> dict[str, Any]:
    site = site_root(root)
    if sys.platform.startswith("linux"):
        from evileye.deploy_monitor.linux_watchdog import check

        return check(site, config, do_restart=do_restart)
    mdir = _ensure_monitor(site)
    reasons: list[str] = []
    cli_pid, child_pid = find_cli_and_child(config)
    ambiguous = bool(getattr(find_cli_and_child, "last_ambiguous", False))
    main_log = _latest_main_log(site)
    log_age = None
    if main_log is not None:
        log_age = int(time.time() - main_log.stat().st_mtime)

    grace = _grace_active(mdir)
    if ambiguous:
        reasons.append("ambiguous_cmdline")
    if cli_pid is None and not ambiguous:
        reasons.append("cli_missing_during_restart_grace" if grace else "cli_process_missing")
    if child_pid is None and not ambiguous:
        reasons.append("child_missing_during_restart_grace" if grace else "child_process_missing")
    if cli_pid and child_pid and log_age is not None and log_age > LOG_STALE_SEC and not grace:
        reasons.append(f"log_stale_{log_age}s")

    # Filter grace-only reasons as non-restart
    restart_reasons = [
        reason for reason in reasons
        if "during_restart_grace" not in reason and reason != "ambiguous_cmdline"
    ]
    status = "ok" if not reasons else ("incident" if restart_reasons else reasons[0])
    if not reasons:
        reasons = ["healthy"]
        status = "ok"

    entry = {
        "timestamp": _now_iso(),
        "status": status,
        "reason": ";".join(reasons),
        "cli_pid": str(cli_pid) if cli_pid else None,
        "child_pid": str(child_pid) if child_pid else None,
        "log_file": str(main_log) if main_log else None,
        "log_age_sec": log_age,
    }
    _append_journal(mdir, entry)
    _write_state(
        mdir,
        {
            "cli_pid": cli_pid,
            "child_pid": child_pid,
            "log_file": str(main_log) if main_log else None,
            "deploy_dir": str(site),
            "config": config,
            "last_status": status,
            "last_reason": entry["reason"],
        },
    )
    _log_watchdog(mdir, f"health status={status} reason={entry['reason']}")

    if status == "ok":
        _reset_backoff(mdir)
    elif do_restart and restart_reasons and not grace and not _backoff_blocked(mdir) and not manual_stop_active(site):
        incident_id = datetime.now().strftime("%Y%m%d_%H%M%S")
        inc = mdir / "incidents" / incident_id
        inc.mkdir(parents=True, exist_ok=True)
        (inc / "summary.txt").write_text(entry["reason"] + "\n", encoding="utf-8")
        _log_watchdog(mdir, f"restarting due to {entry['reason']}")
        restart_evileye(config=config, root=site, reason=entry["reason"])
        _bump_backoff(mdir)

    return entry


def restart_evileye(*, config: str, root: Optional[Path] = None, reason: str = "watchdog_restart") -> bool:
    site = site_root(root)
    mdir = _ensure_monitor(site)
    if sys.platform.startswith("linux"):
        from evileye.deploy_monitor.linux_watchdog import _scripts

        env = dict(os.environ, CONFIG_NAME=config, DEPLOY_DIR=str(site), MONITOR_DIR=str(mdir))
        proc = subprocess.run(
            ["bash", str(_scripts(mdir) / "restart_evileye.sh"), reason], env=env, check=False
        )
        return proc.returncode == 0
    lock = mdir / ".restart_lock"
    if lock.exists():
        try:
            if time.time() - lock.stat().st_mtime < 300:
                _log_watchdog(mdir, "restart skipped: lock fresh")
                return False
        except Exception:
            pass
    lock.write_text(_now_iso(), encoding="utf-8")
    (mdir / ".watchdog_restarting").write_text(_now_iso(), encoding="utf-8")

    cli_pid, child_pid = find_cli_and_child(config)
    if getattr(find_cli_and_child, "last_ambiguous", False):
        _log_watchdog(mdir, "restart skipped: ambiguous_cmdline")
        return False
    for pid in (child_pid, cli_pid):
        if pid and pid_exists(pid):
            terminate_tree_gracefully(pid, grace_sec=5.0)

    config_arg = config
    if not Path(config_arg).is_absolute():
        # Prefer path relative to site
        candidate = site / config_arg
        if candidate.exists():
            config_arg = str(candidate)

    creationflags = 0
    popen_kwargs: dict[str, Any] = {
        "cwd": str(site),
        "stdin": subprocess.DEVNULL,
        "stdout": open(mdir / "watchdog_stdout.log", "a", encoding="utf-8"),
        "stderr": subprocess.STDOUT,
    }
    if sys.platform.startswith("win"):
        creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        popen_kwargs["creationflags"] = creationflags
        popen_kwargs["close_fds"] = False
    else:
        popen_kwargs["start_new_session"] = True
        popen_kwargs["close_fds"] = True

    cmd = [sys.executable, "-m", "evileye.cli_wrapper", "run", config_arg, "--no-gui"]
    subprocess.Popen(cmd, **popen_kwargs)
    _set_grace(mdir)
    _log_watchdog(mdir, f"launched {' '.join(cmd)} reason={reason}")
    return True


def morning_report(*, root: Optional[Path] = None) -> Path:
    site = site_root(root)
    mdir = _ensure_monitor(site)
    day = datetime.now().strftime("%Y-%m-%d")
    report = mdir / "reports" / f"{day}.md"
    journal = mdir / "journal.jsonl"
    lines = [f"# EvilEye watchdog report {day}", ""]
    incidents = 0
    if journal.exists():
        with journal.open(encoding="utf-8", errors="replace") as stream:
            rows = [raw for raw in stream if day in raw]
        for raw in rows:
            try:
                row = json.loads(raw)
            except Exception:
                continue
            ts = str(row.get("timestamp") or "")
            if not ts.startswith(day):
                continue
            transition = row.get("transition")
            if transition == "ongoing":
                continue
            if row.get("status") == "incident":
                incidents += 1
            lines.append(f"- {ts}: {transition or row.get('status')} — {row.get('reason')}")
    lines.insert(2, f"Incidents today: **{incidents}**")
    lines.insert(3, "")
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _log_watchdog(mdir, f"morning report written {report}")
    return report


def _monitor_install_timer_script(site: Path) -> Optional[Path]:
    """Locate install_timer.sh under site monitor or package assets."""
    site_script = site / "monitor" / "scripts" / "install_timer.sh"
    candidates = [
        Path(__file__).resolve().parent / "deploy_monitor" / "scripts" / "install_timer.sh",
        Path(__file__).resolve().parents[1] / "deploy" / "monitor" / "scripts" / "install_timer.sh",
        site_script,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def install_linux_systemd_watchdog(*, config: str, root: Optional[Path] = None, dry_run: bool = False) -> dict[str, Any]:
    """Enable user systemd watchdog timers via monitor/scripts/install_timer.sh."""
    site = site_root(root)
    mdir = _ensure_monitor(site)
    script = _monitor_install_timer_script(site)
    config_name = Path(config).name
    result: dict[str, Any] = {
        "backend": "systemd-user-timer",
        "config": config,
        "site_dir": str(site),
        "dry_run": dry_run,
        "install_timer": str(script) if script else None,
    }
    if script is None:
        raise RuntimeError(
            "install_timer.sh not found. Run `evileye deploy` first or set DEPLOY_DIR and "
            "invoke monitor/scripts/install_timer.sh manually."
        )
    if dry_run:
        return result

    # Ensure site has a copy of monitor scripts when we found the package path.
    site_script = site / "monitor" / "scripts" / "install_timer.sh"
    if script.resolve() != site_script.resolve():
        scripts_dst = site / "monitor" / "scripts"
        scripts_dst.mkdir(parents=True, exist_ok=True)
        for src in script.parent.glob("*.sh"):
            shutil.copy2(src, scripts_dst / src.name)
            mode = (scripts_dst / src.name).stat().st_mode
            (scripts_dst / src.name).chmod(mode | 0o111)
        site_script = scripts_dst / "install_timer.sh"

    env = os.environ.copy()
    env["DEPLOY_DIR"] = str(site)
    env["CONFIG_NAME"] = config_name
    env["EVILEYE_WATCHDOG_PYTHON"] = sys.executable
    env.setdefault("SYNC_SCRIPTS", "0")
    proc = subprocess.run(
        ["bash", str(site_script)],
        cwd=str(site),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    result["returncode"] = proc.returncode
    result["stdout"] = (proc.stdout or "").strip()
    result["stderr"] = (proc.stderr or "").strip()
    if proc.returncode != 0:
        detail = result["stderr"] or result["stdout"] or f"exit {proc.returncode}"
        raise RuntimeError(f"install_timer.sh failed: {detail}")
    (mdir / "watchdog_install.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    _log_watchdog(mdir, f"linux systemd watchdog installed for config={config}")
    return result


def install_watchdog(*, config: str, root: Optional[Path] = None, dry_run: bool = False) -> dict[str, Any]:
    site = site_root(root)
    mdir = _ensure_monitor(site)

    if sys.platform.startswith("linux"):
        return install_linux_systemd_watchdog(config=config, root=site, dry_run=dry_run)

    scripts = site / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    check_script = scripts / "evileye-watchdog-check.bat"
    morning_script = scripts / "evileye-watchdog-morning.bat"
    py = sys.executable
    check_body = (
        f'@echo off\r\n'
        f'cd /d "{site}"\r\n'
        f'"{py}" -m evileye.cli_wrapper watchdog-check --config "{config}"\r\n'
    )
    morning_body = (
        f'@echo off\r\n'
        f'cd /d "{site}"\r\n'
        f'"{py}" -m evileye.cli_wrapper watchdog-morning\r\n'
    )
    result = {
        "backend": "windows-task" if sys.platform.startswith("win") else "manual",
        "check_script": str(check_script),
        "morning_script": str(morning_script),
        "dry_run": dry_run,
        "config": config,
        "site_dir": str(site),
    }
    if dry_run:
        return result
    check_script.write_text(check_body, encoding="utf-8")
    morning_script.write_text(morning_body, encoding="utf-8")
    if sys.platform.startswith("win"):
        subprocess.run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"], check=False, capture_output=True)
        subprocess.run(["schtasks", "/Delete", "/TN", MORNING_TASK_NAME, "/F"], check=False, capture_output=True)
        create = subprocess.run(
            [
                "schtasks",
                "/Create",
                "/TN",
                TASK_NAME,
                "/TR",
                str(check_script),
                "/SC",
                "MINUTE",
                "/MO",
                "5",
                "/RL",
                "HIGHEST",
                "/F",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if create.returncode != 0:
            raise RuntimeError(create.stderr or create.stdout or "schtasks create failed")
        subprocess.run(
            [
                "schtasks",
                "/Create",
                "/TN",
                MORNING_TASK_NAME,
                "/TR",
                str(morning_script),
                "/SC",
                "DAILY",
                "/ST",
                "09:00",
                "/RL",
                "HIGHEST",
                "/F",
            ],
            check=False,
            capture_output=True,
        )
    (mdir / "watchdog_install.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    _log_watchdog(mdir, f"watchdog installed for config={config}")
    return result


def uninstall_watchdog(*, root: Optional[Path] = None, dry_run: bool = False) -> bool:
    site = site_root(root)
    if dry_run:
        return True
    if sys.platform.startswith("linux"):
        unit_dir = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user"
        names = ("evileye-watchdog", "evileye-event-health", "evileye-morning-report")
        # The unit names are per-user. Never touch another site's installation.
        installed = []
        for name in names:
            service = unit_dir / f"{name}.service"
            timer = unit_dir / f"{name}.timer"
            if not (service.exists() or timer.exists()):
                continue
            if (not service.is_file() or service.is_symlink() or timer.is_symlink()
                    or f"WorkingDirectory={site}" not in service.read_text(encoding="utf-8").splitlines()):
                raise RuntimeError(f"Cannot verify watchdog installation for {site}: {name}")
            installed.append((service, timer))
        for service, timer in installed:
            if timer.exists():
                subprocess.run(["systemctl", "--user", "disable", "--now", timer.name], check=True)
            subprocess.run(["systemctl", "--user", "stop", service.name], check=True)
        for service, timer in installed:
            timer.unlink(missing_ok=True)
            service.unlink(missing_ok=True)
        if installed:
            subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        (monitor_dir(site) / "watchdog_install.json").unlink(missing_ok=True)
        return True
    if sys.platform.startswith("win"):
        subprocess.run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"], check=False, capture_output=True)
        subprocess.run(["schtasks", "/Delete", "/TN", MORNING_TASK_NAME, "/F"], check=False, capture_output=True)
    for name in ("evileye-watchdog-check.bat", "evileye-watchdog-morning.bat"):
        path = site / "scripts" / name
        if path.exists():
            path.unlink()
    return True
