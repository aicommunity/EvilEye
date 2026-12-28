"""Build the UI and a Windows-only wheel from tracked sources."""

import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CACHE = ROOT / "installer/.cache"


def wheel(src):
    # The installer supplies exactly one locked ONNX provider per profile.
    meta = src / "pyproject.toml"
    content = meta.read_text("utf8")
    gpu = """    "onnxruntime-gpu>=1.15.0,<1.20.2; platform_system == 'Windows'","""
    if content.count(gpu) != 1:
        raise ValueError("Review Windows ORT constraints")
    meta.write_text(content.replace(gpu, ""), encoding="utf8")
    shutil.rmtree(src / "evileye/api/frontend/node_modules", ignore_errors=True)
    subprocess.run(
        [sys.executable, "-m", "pip", "wheel", "--no-deps", "-w", str(CACHE), str(src)],
        check=True,
    )
    result = max(CACHE.glob("evileye-*.whl"), key=lambda x: x.stat().st_mtime)
    with zipfile.ZipFile(result) as z:
        for name in (
            "api/static/index.html",
            "samples_configs/single_video.json",
            "credentials_proto.json",
        ):
            z.getinfo("evileye/" + name)
    return result


def build():
    CACHE.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=CACHE) as tmp:
        src = Path(tmp)
        tracked = subprocess.check_output(
            [
                "git",
                "ls-files",
                "-z",
                "--",
                "evileye",
                "pyproject.toml",
                "README.md",
                "LICENSE",
            ],
            cwd=ROOT,
        )
        for name in tracked.decode().strip("\0").split("\0"):
            dst = src / name
            dst.parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(ROOT / name, dst)
        npm = shutil.which("npm.exe") or shutil.which("npm")
        for args in (["ci", "--no-audit", "--no-fund"], ["run", "build"]):
            subprocess.run([npm, *args], cwd=src / "evileye/api/frontend", check=True)
        return wheel(src)


if __name__ == "__main__":
    print(build())
