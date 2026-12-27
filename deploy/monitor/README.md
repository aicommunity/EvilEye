# EvilEye deploy monitor (watchdog)

Ops tooling that watches a running `evileye run` site, collects incidents, and
auto-restarts on failure. This is **not** part of the detection pipeline.

## Layout

```
evileye/deploy_monitor/         # packaged implementation
├── linux_watchdog.py           # health, restart policy and readiness
├── probes.py                   # processes, volumes, heartbeat and recordings
├── scripts/                    # health_check, restart, install_timer, ...
└── systemd/                    # unit templates (install_timer expands them)
deploy/monitor/                 # checkout mirror checked in test_watchdog_linux.py

<site>/                         # runtime deploy directory (e.g. EvilEyeDeploy)
├── configs/
├── logs/
└── monitor/                    # created/synced by install_timer.sh
    ├── scripts/                # copy of package scripts
    ├── incidents/              # runtime (do not commit)
    ├── journal.jsonl           # runtime
    └── watchdog.log            # runtime
```

## Platform matrix

| Path | How to enable |
|------|----------------|
| Linux | `evileye watchdog-install --config …` or `install_timer.sh` (systemd user timers) |
| Windows native pip | `evileye watchdog-install` — see [WINDOWS_NATIVE.md](../../docs/WINDOWS_NATIVE.md) |
| Windows Docker | `docker/windows/Install-Watchdog.ps1` — see [WINDOWS_DOCKER_DEPLOYMENT.md](../../docs/WINDOWS_DOCKER_DEPLOYMENT.md) |

## Install on a new machine

```bash
# 1. Activate the Python environment that contains this EvilEye build.
mkdir -p /path/to/site && cd /path/to/site
evileye deploy
# → creates credentials.json, configs/, logs/, monitor/ (scripts + systemd templates)
# → does NOT start EvilEye or enable systemd timers

# 2. Add/create your config, then optionally enable the watchdog:
DEPLOY_DIR=/path/to/site \
CONFIG_NAME=poly-cameras-gst.json \
DISPLAY=:1 \
  ./monitor/scripts/install_timer.sh
```

Or install timers from the EvilEye checkout without using the site copy:

```bash
cd /path/to/EvilEye
DEPLOY_DIR=/path/to/site \
CONFIG_NAME=poly-cameras-gst.json \
DISPLAY=:1 \
  ./deploy/monitor/scripts/install_timer.sh
```

`install_timer.sh` will:

- copy scripts into `$DEPLOY_DIR/monitor/scripts`
- write `~/.config/systemd/user/evileye-watchdog.{service,timer}`
- set **`KillMode=process`** (required — without it, oneshot kills EvilEye on exit)
- enable the 5-minute timer, 10-second event check and morning report

After upgrading the package, run `evileye watchdog-install --config poly-cameras-gst.json`
again from the site to refresh the scripts and units. Set the thresholds below
before installation. Each systemd user owns one set of these timers.
Run `evileye watchdog-uninstall` from the same site to disable all three
timers and remove their units. The site, pipeline and incident history remain.
If another site owns a unit the uninstall stops before removing any units.

## Manual commands

```bash
export DEPLOY_DIR=/path/to/site MONITOR_DIR=/path/to/site/monitor CONFIG_NAME=poly-cameras-gst.json

$MONITOR_DIR/scripts/health_check.sh
$MONITOR_DIR/scripts/restart_evileye.sh "manual"
$MONITOR_DIR/scripts/morning_report.sh
systemctl --user status evileye-watchdog.timer
```

## Critical design notes

1. **`KillMode=process`** on the watchdog oneshot — default `control-group` caused a
   multi-week restart storm (process started, service exited, systemd killed EvilEye).
2. The watchdog checks available blocks, inodes and write access at the journal
   and configured recording destinations. Process-based pipelines also require
   space in `/dev/shm`. A shortage inhibits a restart before the old process
   is stopped. These small operating reserves are independent of retention.
3. Paths are env-driven (`DEPLOY_DIR`, `MONITOR_DIR`, `CONFIG_NAME`) — no hardcoded
   `/home/user/...` in the package scripts.
4. **`health_check.sh`** appends a memory snapshot to `monitor/memory_journal.jsonl`
   (RSS/PSS for parent, det-mp, tracker, host swap). Use it to distinguish leak vs
   high steady-state after config changes.
5. Restart targets the site and config by exact command-line arguments and
   stops only their processes and identified descendants. The launcher uses
   `evileye pipeline start --detach`. A successful startup requires the same
   live child, two distinct valid heartbeats and a growing video when continuous
   recording is enabled. Log freshness and detection timestamps are separate
   diagnostics. A quiet scene alone cannot cause a restart.
6. Follow `monitor/journal.jsonl` for `opened`, `ongoing` and `recovered`.
   One failure produces one incident bundle. The identifier stays in
   `monitor/.incident-<stem>.json` until progress resumes. A grace period,
   a single heartbeat or a touched index file cannot close the incident.
   Consecutive attempts back off from five minutes to one hour. Repeated
   preflight failures leave the running process alone.

## Recording during a storage outage

The GStreamer source checks its recording destination independently. With
less than 64 MiB free, no free inodes, a missing required mount or a write
failure it can capture without continuous recording. An error on the running
sink requests a normal reconnect for that source. This can briefly interrupt
that camera. The previous fragment may be incomplete.

Live sources check again after 60 seconds. Resuming recording requires
128 MiB free and a writable volume, checked again after teardown. Repeated
sink failures increase the delay up to one hour. File sources retry recording
on their next initialization. These capture thresholds are independent of
the configurable watchdog reserves below. Verify a new clip grows after
recovery before closing the incident.

## Memory budget (≈62 GB hosts / poly-cameras)

Dominant cost is **one full YOLO copy per `det-mp-*` process**. Prefer:

| Knob | Recommended | Why |
|---|---|---|
| `pipeline.detectors[].num_detection_threads` | **1** | `3` ⇒ 15 YOLO processes (~2.3–2.5 GB RSS each) |
| `botsort_cfg.with_reid` | **false** unless `tracker_onnx` is set | ReID without onnx path is unused in process mode |
| `EVILEYE_MP_PENDING_CAP` / `EVILEYE_MP_PENDING_CAP_TRACKER` | 1–2 | Limits Frame+SHM held while jobs are in flight |
| `EVILEYE_EVENT_BUFFER_FPS_MAX` | 5 (default) | Caps EventBuffer when `event_buffer_fps` is null |

Do **not** raise `num_detection_threads` above 1 unless latency measurements prove a bottleneck **and** RAM/VRAM headroom exists. Prefer shared/fewer detector workers over per-ROI process multiplication.

Target: EvilEye tree PSS **&lt; ~20 GB**, host swap used **&lt; ~5 GB** in steady state.

## Environment

| Variable | Meaning | Default |
|---|---|---|
| `DEPLOY_DIR` | Site root (`configs/`, `logs/`) | parent of `MONITOR_DIR` |
| `MONITOR_DIR` | Runtime monitor state | parent of `scripts/` |
| `CONFIG_NAME` | Config for `evileye run` | `poly-cameras-gst.json` |
| `DISPLAY` / `XAUTHORITY` | GUI session for restarts | auto / `.display_env` |
| `EVILEYE_MP_PENDING_CAP` | Detector pending job depth | `max(roi_count, 1)` |
| `EVILEYE_MP_PENDING_CAP_TRACKER` | Tracker pending job depth | `2` |
| `EVILEYE_EVENT_BUFFER_FPS_MAX` | EventBuffer fps when config fps is null | `5` |
| `EVILEYE_DATA_DIR` / `EVILEYE_DATA_ROOT` | Data root for Streams/Detections liveness | config `image_dir` / `out_dir` |
| `EVILEYE_MEMORY_RSS_GB_LIMIT` | Watchdog restart if tree RSS ≥ this GB for streak checks | `28` |
| `EVILEYE_MEMORY_STREAK` | Consecutive health checks above RSS limit before restart | `3` |
| `EVILEYE_PIPELINE_MEMORY_MAX` | systemd scope MemoryMax for pipeline (`systemd-run`) | `45G` |
| `EVILEYE_PIPELINE_MEMORY_HIGH` | systemd scope MemoryHigh for pipeline | `35G` |
| `EVILEYE_PERF_DIAG` | Periodic PerfDiag / MemoryAttr logging in main | off |
| `DETECTION_STALE_SEC` | Detection journal diagnostic when streams are fresh, seconds | `600` |
| `EVILEYE_WATCHDOG_SHM_MIN_MIB` | Required available shared memory for process workers, MiB | `128` |
| `EVILEYE_WATCHDOG_DATA_MIN_MIB` | Required available space per output volume, MiB | `64` |
| `RESTART_BACKOFF_BASE_SEC` / `RESTART_BACKOFF_MAX_SEC` | Initial and maximum retry delays, capped at 3600 seconds | `300` / `3600` |
| `BOOT_WAIT_SEC` / `POST_BOOT_SETTLE_SEC` | Startup timeout and minimum observation after first healthy heartbeat, seconds | `120` / `20` |
| `EVILEYE_WATCHDOG_PYTHON` | Python interpreter used by installed timers | active Python |
