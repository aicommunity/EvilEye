"""Read-only continuous-video retention preview from a deployment working directory."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    # Run a checkout directly from a separate deployment directory.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evileye.core.stream_retention import Policy, run_cycle, storage_settings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--days", type=int)
    parser.add_argument("--reserve", type=float)
    parser.add_argument("--mount", help="Require a particular volume (e.g. /media/user/Data8)")
    parser.add_argument("--seconds", type=float, default=120)
    parser.add_argument("--limit", type=int, default=500)
    parser.add_argument("--list", action="store_true", help="Emit JSON Lines with filenames before the summary")
    args = parser.parse_args()
    root, cfg = storage_settings(json.loads(args.config.read_text(encoding="utf-8-sig")))
    policy = Policy(
        days=args.days if args.days is not None else cfg["retention_days"].get("streaming_video", 30),
        reserve=args.reserve if args.reserve is not None else cfg.get("min_free_space_percent", 10),
        segment_seconds=cfg["segment_length_sec"], grace=cfg.get("active_file_age_seconds", 120),
        limit=args.limit, seconds=args.seconds, apply=False,
    )

    def show(item, reason):
        print(json.dumps({"path": str(item.path.relative_to(root)), "bytes": item.info.st_size,
                          "end": item.end, "reason": reason}, ensure_ascii=False))

    print(f"Preview only. Root {root}. Config conflicts {cfg['conflicts']}", file=sys.stderr)
    status = run_cycle(root, policy, mount=args.mount or cfg.get("required_mount"),
                       report=show if args.list else None)
    print(json.dumps(status, ensure_ascii=False))
    return 2 if status["errors"] or status["budget_reached"] else 0


if __name__ == "__main__":
    sys.exit(main())
