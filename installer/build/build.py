"""Build both Windows distributions. No uploads or implicit release actions."""

import argparse
import concurrent.futures
import hashlib
import json
import os
import subprocess
import urllib.parse
import zipfile
from pathlib import Path

import tomllib
from wheel_app import CACHE, ROOT, build

BASE = ROOT / "installer"
CONFIG = tomllib.loads((BASE / "payload.toml").read_text("utf8"))
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text("utf8"))["project"][
    "version"
]
PREFIX = f"EvilEyeSetup-{VERSION}-x64"
OUT = BASE / "dist"


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def inventory():
    rows = {}
    for profile in ("cpu", "cuda"):
        for line in (BASE / f"locks/{profile}.lock").read_text().splitlines():
            sha, url = line.split()
            name = urllib.parse.unquote(url.rsplit("/", 1)[1])
            row = rows.setdefault(
                name,
                {
                    "kind": "wheel",
                    "file": name,
                    "url": url,
                    "sha256": sha,
                    "profiles": [],
                },
            )
            if row["sha256"] != sha or Path(name).name != name:
                raise ValueError(name)
            row["profiles"].append(profile)
    return list(rows.values()) + CONFIG["artifact"]


def verified(row):
    path = CACHE / row["file"]
    if not path.is_file() or digest(path) != row["sha256"]:
        raise ValueError(f"Missing or invalid SHA256: {path}")
    return path


def obtain(row):
    try:
        return verified(row)
    except ValueError:
        if not row["url"]:
            raise
    path = CACHE / row["file"]
    part = path.with_suffix(path.suffix + ".part")
    subprocess.run(
        [
            "curl.exe",
            "--fail",
            "--location",
            "--retry",
            "3",
            "--output",
            part,
            row["url"],
        ],
        check=True,
    )
    if digest(part) != row["sha256"]:
        raise ValueError(f"Checksum mismatch: {path.name}")
    part.replace(path)
    return path


def compiler():
    where = (
        Path(os.environ["ProgramFiles(x86)"])
        / "Microsoft Visual Studio/Installer/vswhere.exe"
    )
    return subprocess.check_output(
        [where, "-latest", "-products", "*", "-find", r"MSBuild\**\Roslyn\csc.exe"],
        text=True,
    ).splitlines()[0]


def parts(path, dest, limit):
    result = []
    with path.open("rb") as src:
        while data := src.read(limit):
            h = hashlib.sha256(data).hexdigest()
            name = f"{PREFIX}-full-{h}.bin"
            target = dest / name
            if not target.exists() or digest(target) != h:
                target.write_bytes(data)
            result.append({"file": name, "size": len(data), "sha256": h})
    return result


def compile_exe(output, resources):
    args = [
        compiler(),
        "/nologo",
        "/target:winexe",
        "/platform:x64",
        "/optimize+",
        "/out:" + str(output),
    ]
    for lib in (
        "System.IO.Compression",
        "System.IO.Compression.FileSystem",
        "System.Management",
        "System.Web.Extensions",
        "System.Windows.Forms",
        "System.Drawing",
        "Microsoft.CSharp",
    ):
        args.append("/r:" + lib + ".dll")
    for name, path in resources.items():
        args.append(f"/resource:{path},{name}")
    folder = "Launcher" if output.name == "launcher.exe" else "Setup"
    sources = sorted((BASE / "windows/Shared").glob("*.cs")) + sorted(
        (BASE / "windows" / folder).glob("*.cs")
    )
    subprocess.run([*args, *sources], check=True)


def assemble(wheel, rows, variant, commit):
    dest = OUT / variant
    dest.mkdir(exist_ok=True, parents=True)
    manifest = {
        "schema_version": 1,
        "manifest_protocol": 1,
        "version": VERSION,
        "build_id": commit,
        "distribution_type": variant,
        "python": {"version": CONFIG["product"]["python_version"], "abi": "cp311"},
        "architecture": "win-x64",
        "release": {},
        "profiles": {"cpu": {}, "cuda": {}},
        "artifacts": [],
    }
    bundle = CACHE / (variant + ".zip")
    with zipfile.ZipFile(bundle, "w", compression=zipfile.ZIP_STORED) as z:
        for row in [
            *rows,
            {"file": wheel.name, "sha256": digest(wheel), "kind": "wheel", "url": ""},
        ]:
            path = CACHE / row["file"]
            a = {
                "id": path.name,
                "file": path.name,
                "profiles": row.get("profiles", ["common"]),
                "size": path.stat().st_size,
                "sha256": row["sha256"],
                "kind": row["kind"],
                "sources": [],
            }
            if variant == "full":
                a["full_parts"] = parts(
                    path, dest, CONFIG["product"]["part_limit_bytes"]
                )
            elif row["url"]:
                a["sources"] = [row["url"]]
            else:
                z.write(path, path.name)
                a.update(embedded_bundle="lite-payload.zip", embedded_entry=path.name)
            manifest["artifacts"].append(a)
    if variant == "full":
        keep = {part["file"] for a in manifest["artifacts"] for part in a["full_parts"]}
        for stale in dest.glob(f"{PREFIX}-full-*.bin"):
            if (
                stale.name not in keep
                and stale.name == f"{PREFIX}-full-{digest(stale)}.bin"
            ):
                stale.unlink()
    payload = CACHE / (variant + ".json.manifest")
    payload.write_text(json.dumps(manifest, indent=2), "utf8")
    exe = dest / f"{PREFIX}-{variant}.exe"
    compile_exe(CACHE / "launcher.exe", {})
    compile_exe(
        exe,
        {
            "launcher.exe": CACHE / "launcher.exe",
            "payload.json": payload,
            "lite-payload.zip": bundle,
            "site.py": BASE / "runtime/site_setup.py",
            "start.py": BASE / "runtime/start.py",
        },
    )
    print(exe, digest(exe), flush=True)
    return {
        "name": exe.name,
        "sha256": digest(exe),
        "commit": commit,
        "variant": variant,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument("--reuse-wheel", action="store_true")
    opts = parser.parse_args()
    CACHE.mkdir(exist_ok=True)
    rows = inventory()
    with concurrent.futures.ThreadPoolExecutor(4) as executor:
        list(executor.map(obtain if opts.fetch else verified, rows))
    wheel = (
        CACHE / f"evileye-{VERSION}-py3-none-any.whl" if opts.reuse_wheel else build()
    )
    commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
    ).strip()
    for variant in ["lite", "full"]:
        info = assemble(wheel, rows, variant, commit)
        (OUT / (variant + ".json")).write_text(json.dumps(info, indent=2), "utf8")


if __name__ == "__main__":
    main()
