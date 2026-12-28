"""Validate the exact public attachment set. This command never uploads."""

import argparse
import hashlib
import json
import re
from pathlib import Path


def candidate(directory, record, version):
    name = f"EvilEyeSetup-{version}-x64-lite.exe"
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){2,3}", version):
        raise ValueError("Invalid version")
    if record.get("name") != name or record.get("variant") != "lite":
        raise ValueError("Only the named Lite candidate may be released")
    contents = list(directory.iterdir())
    exe = directory / name
    if (
        len(contents) != 1
        or contents[0].name != name
        or exe.is_symlink()
        or not exe.is_file()
    ):
        raise ValueError("Unexpected release attachment")
    with exe.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != record["sha256"]:
            raise ValueError("Candidate hash mismatch")
    return exe


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("version")
    args = parser.parse_args()
    base = Path(__file__).resolve().parents[1] / "dist"
    print(
        candidate(
            base / "lite", json.loads((base / "lite.json").read_text()), args.version
        )
    )
