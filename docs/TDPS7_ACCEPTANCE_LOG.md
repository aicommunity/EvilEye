# TD-PS-D6 / TD-PS-D7 acceptance log

The reference GPU run remains **OPEN**. Acceptance requires a median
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
