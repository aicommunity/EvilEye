#!/usr/bin/env bash
# Shared helpers for EvilEye watchdog scripts.
#
# Paths (override via env):
#   DEPLOY_DIR   — site working dir (configs/, logs/); default: parent of MONITOR_DIR
#   MONITOR_DIR  — runtime state (journal, incidents); default: directory containing scripts/..
#   CONFIG_NAME  — config file name passed to `evileye run`

set -euo pipefail

_COMMON_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MONITOR_DIR="${MONITOR_DIR:-$(cd "$_COMMON_DIR/.." && pwd)}"
DEPLOY_DIR="${DEPLOY_DIR:-$(cd "$MONITOR_DIR/.." && pwd)}"
CONFIG_NAME="${CONFIG_NAME:-poly-cameras-gst.json}"
export DEPLOY_DIR MONITOR_DIR CONFIG_NAME
WATCHDOG_PYTHON="${EVILEYE_WATCHDOG_PYTHON:-python3}"
INCIDENTS_DIR="$MONITOR_DIR/incidents"
JOURNAL_FILE="$MONITOR_DIR/journal.jsonl"
STATE_FILE="$MONITOR_DIR/state.json"
PENDING_NOTIFY="$INCIDENTS_DIR/.pending_notify"
MANUAL_STOP_FILE="$MONITOR_DIR/.manual_stop_until"
WATCHDOG_LOG="$MONITOR_DIR/watchdog.log"
SCHEDULED_RESTART_HOUR="${SCHEDULED_RESTART_HOUR:-01}"
SCHEDULED_RESTART_MINUTE="${SCHEDULED_RESTART_MINUTE:-00}"
RESTART_WINDOW_SEC="${RESTART_WINDOW_SEC:-900}"

guard() { "$WATCHDOG_PYTHON" -m evileye.deploy_monitor.linux_watchdog "$@"; }
find_cli_pid() { guard cli; }
find_child_pid() { guard child; }
latest_main_log() { guard log; }

load_gui_env() {
    if [[ -f "$MONITOR_DIR/.display_env" ]]; then
        # shellcheck disable=SC1090
        source "$MONITOR_DIR/.display_env"
    elif [[ -z "${DISPLAY:-}" ]]; then
        for sock in /tmp/.X11-unix/X*; do
            [[ -e "$sock" ]] || continue
            num="${sock##*/X}"
            export DISPLAY=":${num}"
            break
        done
    fi
    if [[ -z "${XAUTHORITY:-}" ]]; then
        if [[ -f "$HOME/.Xauthority" ]]; then
            export XAUTHORITY="$HOME/.Xauthority"
        elif [[ -f "/run/user/$(id -u)/gdm/Xauthority" ]]; then
            export XAUTHORITY="/run/user/$(id -u)/gdm/Xauthority"
        fi
    fi
    if [[ -z "${DBUS_SESSION_BUS_ADDRESS:-}" && -S "/run/user/$(id -u)/bus" ]]; then
        export DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$(id -u)/bus"
    fi
}

log_msg() {
    local msg="[$(date -Is)] $*"
    mkdir -p "$MONITOR_DIR"
    echo "$msg" >>"$WATCHDOG_LOG"
    echo "$msg"
}

profile_gui_default() {
    local profile="$DEPLOY_DIR/.evileye_service.json"
    if [[ ! -f "$profile" ]]; then
        echo 0
        return
    fi
    "$WATCHDOG_PYTHON" - "$profile" <<'PY' 2>/dev/null || echo 0
import json, sys
from pathlib import Path
data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
print(1 if data.get("gui_default") else 0)
PY
}

latest_errors_log() {
    local main_log
    main_log="$(latest_main_log)"
    if [[ -z "$main_log" ]]; then
        return 0
    fi
    if [[ "$main_log" == *_evileye_main.log ]]; then
        echo "${main_log/_evileye_main.log/_evileye_errors.log}"
    fi
}

in_scheduled_restart_window() {
    local hour minute now_sec window_start window_end
    hour=$(date +%H)
    minute=$(date +%M)
    now_sec=$((10#$hour * 3600 + 10#$minute * 60))
    window_start=$((10#$SCHEDULED_RESTART_HOUR * 3600 + 10#$SCHEDULED_RESTART_MINUTE * 60 - RESTART_WINDOW_SEC))
    window_end=$((10#$SCHEDULED_RESTART_HOUR * 3600 + 10#$SCHEDULED_RESTART_MINUTE * 60 + RESTART_WINDOW_SEC))
    if (( window_start < 0 )); then
        window_start=0
    fi
    (( now_sec >= window_start && now_sec <= window_end ))
}

manual_stop_active() {
    if [[ ! -f "$MANUAL_STOP_FILE" ]]; then
        return 1
    fi
    local until now
    until=$(cat "$MANUAL_STOP_FILE" 2>/dev/null || echo 0)
    now=$(date +%s)
    until="${until%%.*}"
    [[ "$until" =~ ^[0-9]+$ ]] && (( now < until ))
}

incident_id_now() {
    date -u +%Y%m%dT%H%M%SZ
}
