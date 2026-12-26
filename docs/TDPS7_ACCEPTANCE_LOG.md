# TD-PS-D6 / TD-PS-D7 acceptance log

The 2026-12-26 single-source GPU comparison passed the delivery threshold.
The [multi-camera qualification](MULTICAMERA_QUALIFICATION.ru.md) covers replay over
local RTSP, disk pressure and reconnects. A sustained run on physical cameras
and a repeatability check for latency across startup and reconnects remain open.
The single-source check requires a median
`TrackersOut/DetectorsIn` of at least 0.92 across three 60-second runs.
Each run must exit cleanly before timeout and deliver at least 810 frames
and 90% of the decoded clip to the detector. The absolute floor assumes
the reference clip has about 900 frames per minute. A short sample can
exercise the harness with a lower limit but cannot establish acceptance.

## Reproducible comparison

1. Use clean baseline and candidate worktrees on the same otherwise idle
   Linux GPU host. Record both revisions, GPU, driver, Python packages,
   FFmpeg version and hashes of any auxiliary classifier weights. Supply
   the same 2688×1520 reference video and identical model files in both.
2. Run the same version of the harness once in each tree with separate reports.
   The command uses `ffmpeg` and `ffprobe` and requires all models referenced
   by `configs/hardhat_1cam.json`, including `models/y8mhardhats.pt` if enabled.

```bash
python scripts/tdps7_acceptance_gate.py --video /path/to/reference.mp4 \
    --model models/yolo11m.pt --seconds 60 --runs 3 --timeout 600 \
    --min-tracker-ratio 0.92 --min-input-frames 810 --min-input-ratio 0.90 \
    --report logs/tdps7_gate.md
```

3. Verify clip and model hashes match. Compare per-run counts, median delivery
   and median throughput. Throughput divides tracker output by total wall time
   from subprocess launch to exit, including initialization. Pass a pre-agreed
   minimum with `--min-tracker-fps` to enforce an FPS budget. Without it FPS is
   reported only. A timeout, nonzero exit, invalid counters or insufficient
   input invalidates the run (exit 2). A missed performance budget returns 1.
   Latency p95 still needs a separate measurement.

## 2026-12-26 single-source comparison

Both snapshots ran on the same Linux workstation with an RTX 3060, driver
580.178.04, Python 3.10, PyTorch 2.10.0+cu130, Ultralytics 8.4.39,
onnxruntime-gpu 1.23.2 and FFmpeg 4.4.2. The 2688×1520 H.264 excerpt contains
901 frames in 60.13 seconds. The driver used the same hardhat configuration
builder, disabled recording, network serving and database writes, and enabled
preview-only storage checks in the candidate. A single-source run uses
YOLO11m, BoT-SORT with OSNet and the hardhat attribute classifier.

| Snapshot | DetectorsIn | TrackersOut | Elapsed seconds | Peak sum of RSS, MB | p95 loop, ms |
|---|---:|---:|---:|---:|---:|
| dbea4e70 | 887 | 744 | 76.50 | 7705 | 13.4 |
| dbea4e70 | 896 | 750 | 76.78 | 7706 | 13.4 |
| dbea4e70 | 901 | 753 | 77.19 | 7667 | 13.3 |
| b87ee31c | 901 | 879 | 80.56 | 7611 | 13.1 |
| b87ee31c | 901 | 875 | 79.96 | 7639 | 12.9 |
| b87ee31c | 901 | 879 | 80.64 | 7648 | 13.4 |

All six exited with status 0. Median delivery rose from **83.71% to 97.56%**,
and wall throughput from 9.76 to 10.91 output frames/s. Median elapsed time
including initialization increased from 76.78 to 80.56 s. Loop p95 covers
PerfDiag entries with positive frame counts and excludes capture latency.
RSS sums may count shared pages more than once. Two exploratory cold runs
downloaded missing OSNet weights and were excluded before this series. The
first candidate in those exploratory runs did not yet warm up its predictors.
Three installed sample plugins could not be imported in either snapshot.
No tested stage used them. Runs were sequential on a shared workstation,
with no live camera or active cleanup workload.

Worker readiness now covers a synthetic YOLO prediction and a private
ReID crop. Set `warmup_on_start` to `false` per detector, tracker or attribute
classifier to return to lazy prediction. Stage the model files before launch.
The worker timeout is controlled by `EVILEYE_FRAME_WORKER_READY_TIMEOUT_SEC`
and defaults to 30 s.

SHA-256 of the comparison inputs

```text
6021947572793a267e8749719489e979174b0d81a58c3732223c20b0f878d4ad  clip.mp4
d5ffc1a674953a08e11a8d21e022781b1b23a19b730afc309290bd9fb5305b95  yolo11m.pt
4fe9869e277ff925f65dc4a4e182bd31011f0676eb5789098eaaecff10885b60  y8mhardhats.pt
6bf7c1cafc0eafa8a8ce44186bff31fba387d468dccbb87ff589aef279f4495a  osnet_ain_x1_0_M.onnx
```

## Earlier results

| when | tree | median | runs | budget | verdict |
|---|---|---|---|---|---|
| 2026-11-22 12:14 | this host, not the reference setup | n/a | measurement error | >= 0.92 | OPEN |

## 2026-11-22 attempt

Host: Linux, NVIDIA GeForce GTX 1660 SUPER, ffmpeg 4.4.2.

Command (substitute assets; the reference clip `videos/2-GTK_UMPN_ICHI_20250912_082734_trim.mp4` and `models/yolo11m.pt` are not on this machine):

```bash
python scripts/tdps7_acceptance_gate.py \
    --video /home/user/EvilEye/148170-video.mp4 \
    --model models/yolov8n.pt \
    --seconds 10 --runs 1 --timeout 120
```

The available file is 3840x2160 HEVC, not the 2688x1520 H.264 reference. Exit code 2. `DetectorsIn=0`. The pipeline stopped in initialization because `AttributeClassifier` could not open `models/y8mhardhats.pt` (`logs/20261122_121441_evileye_errors.log`). No tracker-delivery ratio was computed, so TD-PS-D6 and TD-PS-D7 stay open.

The harness was corrected in the same change: the generated config is written under `configs/` (so the process chdirs to the repo root and relative model paths resolve), and the score uses `detector_in` / `tracker_out` returned by `run_once`. Previously the gate passed a config dict into a path parameter and then parsed an empty log.
