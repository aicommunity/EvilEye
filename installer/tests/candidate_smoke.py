"""Read-only comparison plus destructive fault simulation in a disposable copy."""

import argparse
import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
CACHE = BASE / ".cache"


def read(name):
    return json.loads((CACHE / (name + ".json.manifest")).read_text("utf8"))


def inventory(manifest):
    return [
        (a["file"], a["sha256"], a["size"], a["profiles"])
        for a in manifest["artifacts"]
    ]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--verify-parts", action="store_true")
    args = parser.parse_args()
    full, lite = read("full"), read("lite")
    assert inventory(full) == inventory(lite)
    folder = BASE / "dist/full"
    exe = folder / json.loads((BASE / "dist/full.json").read_text())["name"]
    parts = {part["file"]: part for a in full["artifacts"] for part in a["full_parts"]}
    assert {x.name for x in folder.iterdir()} == set(parts) | {exe.name}
    if args.verify_parts:
        for name, part in parts.items():
            with (folder / name).open("rb") as f:
                assert hashlib.file_digest(f, "sha256").hexdigest() == part["sha256"], (
                    name
                )
    for p in ("cpu", "cuda"):
        selected = [
            a
            for a in lite["artifacts"]
            if p in a["profiles"] or "common" in a["profiles"]
        ]
        print(
            p,
            len(selected),
            "download excluding optional PostgreSQL",
            sum(
                a["size"] for a in selected if a["sources"] and a["kind"] != "postgres"
            ),
        )
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / ".evileye-test").touch()
        copy = shutil.copy(exe, d)
        part = d / full["artifacts"][0]["full_parts"][0]["file"]
        for fault in ("missing", "corrupted"):
            if fault == "corrupted":
                part.write_bytes(b"invalid")
            rc = subprocess.call([copy, "/verify", d], timeout=30)
            log = d / "test.log"
            assert (
                rc and part.name in log.read_text("utf8") and not (d / "app").exists()
            )
            log.unlink()
            print(fault, rc)


if __name__ == "__main__":
    main()
