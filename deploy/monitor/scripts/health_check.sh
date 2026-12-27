#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=common.sh
source "$SCRIPT_DIR/common.sh"

exec "$WATCHDOG_PYTHON" -m evileye.deploy_monitor.linux_watchdog health
