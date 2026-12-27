#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=common.sh
source "$SCRIPT_DIR/common.sh"

# The guard checks the data volumes and SHM before any owner is stopped.
# A nonzero stop result (e.g. owner survived SIGKILL) prevents a second launch.
mkdir -p "$MONITOR_DIR"
exec 9>"$MONITOR_DIR/.restart.lock"
flock -n 9 || { log_msg "Restart skipped: restart lock active"; exit 1; }
guard preflight
cd "$DEPLOY_DIR"
load_gui_env

export EVILEYE_SCHEDULER_GPU_SETTLE_SEC="${EVILEYE_SCHEDULER_GPU_SETTLE_SEC:-15}"
export EVILEYE_CLI_LAUNCHED=1
export EVILEYE_SITE_DIR="$DEPLOY_DIR"
gui_flag=--no-gui
if [[ "$(profile_gui_default)" == "1" && -n "${DISPLAY:-}" ]]; then
    gui_flag=--gui
fi
command -v evileye >/dev/null || { log_msg "Restart skipped: evileye not found"; exit 1; }

# Preserve a working pipeline when the web service itself is unavailable.
if command -v systemctl >/dev/null && ! systemctl --user is-active evileye.service >/dev/null 2>&1; then
    systemctl --user start evileye.service || true
fi
port="${EVILEYE_PORT:-8181}"
if ! curl -fsS --max-time 5 --retry 2 --retry-connrefused "http://127.0.0.1:$port/ready" >/dev/null; then
    log_msg "Restart skipped: Web UI not ready on :$port"
    exit 1
fi

exec 8>"$MONITOR_DIR/.spawn.lock"
flock -w 30 8 || { log_msg "Restart skipped: spawn lock active"; exit 1; }
guard preflight
touch "$MONITOR_DIR/.watchdog_restarting"
log_msg "Starting EvilEye restart (reason=${1:-watchdog_restart})"
guard stop
# The Python launcher arbitrates the same spawn lock. Do not pass either fd on.
flock -u 8
exec 8>&-
guard preflight
launched_at=$(date +%s)
evileye pipeline start "$CONFIG_NAME" --detach "$gui_flag" 9>&- >>"$MONITOR_DIR/watchdog_stdout.log" 2>&1
guard ready "$launched_at"
