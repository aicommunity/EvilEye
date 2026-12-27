#!/usr/bin/env python3
"""Measure delivery and end-to-end throughput on an isolated Linux GPU host.

Exit 0 for a pass, 1 for an unmet budget and 2 for an invalid measurement.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

if __package__:
    from .runtime_compare import build_config, frame_count, make_clip, run_once
else:
    from runtime_compare import build_config, frame_count, make_clip, run_once

TREE = Path(__file__).resolve().parents[1]


def digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024**2), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def measure(result: dict, minimum: int, frames: int) -> tuple[float, float]:
    if result.get("timed_out") or result.get("exit") != 0:
        raise ValueError(f"pipeline failed, exit={result.get('exit')}, timed_out={result.get('timed_out')}")
    incoming, outgoing = int(result["detector_in"]), int(result["tracker_out"])
    seconds = float(result["total_sec"])
    if not minimum <= incoming <= frames or not 0 <= outgoing <= incoming:
        raise ValueError(f"invalid counters: DetectorsIn={incoming} (expected {minimum}..{frames}), "
                         f"TrackersOut={outgoing}")
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("invalid elapsed time")
    return outgoing / incoming, outgoing / seconds


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video", required=True, help="2688x1520 reference video")
    parser.add_argument("--min-tracker-ratio", type=float, default=0.92)
    parser.add_argument("--min-input-frames", type=int, default=810, help="minimum DetectorsIn for every run")
    parser.add_argument("--min-input-ratio", type=float, default=0.90, help="minimum DetectorsIn / ffprobe frames")
    parser.add_argument("--min-tracker-fps", type=float, default=0, help="optional median output frames / wall second")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--model", default="models/yolo11m.pt")
    parser.add_argument("--timeout", type=float, default=600)
    parser.add_argument("--report", help="append a Markdown measurement block")
    args = parser.parse_args(argv)
    if (min(args.runs, args.seconds, args.min_input_frames) < 1
            or not 0 < args.min_tracker_ratio <= 1 or not 0 < args.min_input_ratio <= 1
            or not 0 < args.timeout < math.inf or not 0 <= args.min_tracker_fps < math.inf):
        parser.error("invalid run count, duration or budget")

    ratios, rates = [], []
    details = [f"### {datetime.now(timezone.utc).isoformat()}"]
    status = 2
    try:
        # Keep the config under configs/ so relative model paths resolve to this
        # checkout. Never replace a site config or reuse a concurrent run's clip.
        with tempfile.TemporaryDirectory(prefix="tdps7_") as folder:
            clip = make_clip(args.video, args.seconds, Path(folder))
            frames = frame_count(clip)
            minimum = max(args.min_input_frames, math.ceil(args.min_input_ratio * frames))
            if frames < minimum:
                raise ValueError(f"clip contains {frames} frames, expected at least {minimum}")
            config = build_config(TREE, clip, args.model, tracker=True)
            revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=TREE, text=True,
                                      capture_output=True, check=False).stdout.strip() or "unknown"
            details.extend([
                f"- Revision {revision}, model {args.model}, {args.runs} runs of {args.seconds}s",
                f"- SHA-256 clip {digest(clip)}, model {digest(TREE / args.model)}",
                (f"- Input {frames} frames, minimum {minimum}, delivery >= {args.min_tracker_ratio:.4f}, "
                 f"output >= {args.min_tracker_fps:.3f} FPS"),
            ])
            with tempfile.NamedTemporaryFile(dir=TREE / "configs", prefix="_tdps7_", suffix=".json",
                                             delete=False, mode="w", encoding="utf-8") as file:
                config_path = Path(file.name)
            try:
                config_path.write_text(json.dumps(config), encoding="utf-8")
                for run in range(1, args.runs + 1):
                    result = run_once(TREE, config_path, args.timeout)
                    ratio, fps = measure(result, minimum, frames)
                    ratios.append(ratio)
                    rates.append(fps)
                    details.append(f"- Run {run} exit=0, DetectorsIn={result['detector_in']}, "
                                   f"TrackersOut={result['tracker_out']}, wall={result['total_sec']}s, "
                                   f"delivery={ratio:.4f}, output={fps:.3f} FPS")
            finally:
                config_path.unlink(missing_ok=True)
        median = statistics.median(ratios)
        fps = statistics.median(rates)
        status = int(median < args.min_tracker_ratio or fps < args.min_tracker_fps)
        details.append(f"- Median delivery {median:.4f}, output {fps:.3f} FPS. {'FAIL' if status else 'PASS'}")
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        details.append(f"- ERROR after {len(ratios)} valid runs. {exc}")

    print("\n".join(details))
    if args.report:
        report = Path(args.report)
        try:
            report.parent.mkdir(parents=True, exist_ok=True)
            with report.open("a", encoding="utf-8") as stream:
                stream.write("\n".join(details) + "\n\n")
        except OSError as exc:
            print(f"Report write failed: {exc}", file=sys.stderr)
            return 2
    return status


if __name__ == "__main__":
    raise SystemExit(main())
