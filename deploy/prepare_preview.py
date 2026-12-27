"""Prepare a private configuration set without changing the running site (Python 3.10+)."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import stat
from pathlib import Path


def require(condition, message):
    if not condition:
        raise ValueError(message)


def candidates(data: bytes, digest: str, mount: Path) -> dict[str, bytes]:
    require(hashlib.sha256(data).hexdigest() == digest, "Configuration changed since review")
    config = json.loads(data)
    rollback = copy.deepcopy(config)
    rollback["storage_monitor"]["enabled"] = False
    cfg = config["storage_monitor"]
    root = Path(config["database"]["image_dir"]).resolve()
    require(root.is_relative_to(mount.resolve()) and root == Path(cfg["path"]).resolve(),
            "Archive root must match database.image_dir and be on the selected volume")
    require(cfg["enabled"] is True and cfg.get("mode", "preview") == "preview"
            and cfg.get("required_mount", str(mount)) == str(mount), "Unexpected cleanup mode or mount")
    require(cfg["retention_days"]["streaming_video"] == 3 and cfg.pop("max_dir_size_gb") == 200,
            "Unexpected legacy policy")
    require(not {"max_size_gb", "min_free_space_pct", "check_interval_sec"} & cfg.keys(),
            "Review obsolete storage aliases")
    sources = config["pipeline"]["sources"]
    require([s["source_ids"] for s in sources] == [[0], [1, 2], [3, 4]], "Unexpected camera layout")
    # The adapter queues one image per logical channel. Leave room for two
    # camera samples so a late controller tick can catch up on the next drain.
    for source in sources:
        require("queue_size" not in source, "Review existing input queue limit")
        channels = len(source["source_ids"])
        require(source.get("split", False) is (channels > 1)
                and (channels == 1 or source.get("num_split") == channels),
                "Unexpected camera split")
        source["queue_size"] = 2 * channels
    for section in [config, *sources]:
        record = section["record"]
        require(record["enabled"] is True and record["continuous_recording_enabled"] is True
                and Path(record["out_dir"]).resolve() == root
                and record["retention_days"] == 7 and record["min_free_space_pct"] == 80,
                "Unexpected source recording options")
        record.update(retention_days=30, min_free_space_pct=10)
    cfg.update(mode="preview", required_mount=str(mount), min_free_space_percent=10)
    cfg["retention_days"]["streaming_video"] = 30

    def encode(obj):
        return (json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()

    return {"config.before.json": data, "config.preview.json": encode(config),
            "config.rollback.json": encode(rollback)}


def stage(directory: Path, payloads: dict[str, bytes]):
    info = directory.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and info.st_mode & 0o077 == 0, "Stage must be a private owned directory")
    for name in payloads:
        require(not os.path.lexists(directory / name), "Configuration already staged")
    for name, content in payloads.items():
        fd = os.open(directory / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--mount", type=Path, required=True)
    parser.add_argument("--expect-sha256", required=True)
    parser.add_argument("--output-dir", type=Path, help="Omit for read-only validation")
    args = parser.parse_args()
    require(stat.S_ISREG(args.config.lstat().st_mode), "Expected a regular config file")
    data = args.config.read_bytes()
    result = candidates(data, args.expect_sha256, args.mount)
    require(args.mount.is_absolute() and args.mount.is_mount(), "Archive volume unavailable")
    root = Path(json.loads(data)["database"]["image_dir"])
    require((root / "Streams").is_dir() and not (root / "Streams").is_symlink()
            and (root / "Streams").stat().st_dev == args.mount.stat().st_dev
            and os.access(root, os.W_OK), "Check archive mount and permissions")
    require(args.config.read_bytes() == data, "Configuration changed during validation")
    if args.output_dir:
        stage(args.output_dir, result)
    print("Validated 3 recorders, 5 cameras, 30 days, 10% reserve, preview only.")
    print("Staged 3 private files." if args.output_dir else "Read-only check. No files written.")


if __name__ == "__main__":
    main()
