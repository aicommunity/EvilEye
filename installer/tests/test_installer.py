import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE / "build"), str(BASE / "runtime")]
import build
from candidate import candidate
from site_setup import demo


class TestInstaller(unittest.TestCase):
    def test_inventory(self):
        rows = build.inventory()
        for profile in ("cpu", "cuda"):
            selected = [
                r for r in rows if profile in r.get("profiles", ["cpu", "cuda"])
            ]
            ort = [r["file"] for r in selected if r["file"].startswith("onnxruntime")]
            self.assertEqual(len(ort), 1)
            self.assertEqual("gpu" in ort[0], profile == "cuda")
            self.assertEqual(sum(r["kind"] == "model" for r in selected), 7)
            self.assertEqual(sum(r["kind"] == "video" for r in selected), 4)
            self.assertTrue(all(len(r["sha256"]) == 64 for r in selected))

    def test_parts(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            src = d / "test"
            src.write_bytes(b"0123456789")
            parts = build.parts(src, d, 4)
            self.assertEqual([p["size"] for p in parts], [4, 4, 2])
            self.assertEqual(
                b"".join((d / a["file"]).read_bytes() for a in parts), src.read_bytes()
            )
            (d / parts[0]["file"]).write_bytes(b"bad")
            build.parts(src, d, 4)
            self.assertEqual((d / parts[0]["file"]).read_bytes(), b"0123")

    def test_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            name = "EvilEyeSetup-1.0.0-x64-lite.exe"
            exe = d / name
            exe.write_bytes(b"lite")
            info = {
                "name": name,
                "variant": "lite",
                "sha256": hashlib.sha256(b"lite").hexdigest(),
            }
            self.assertEqual(candidate(d, info, "1.0.0"), exe)
            for extra in ("Full.exe", "full.bin", "log.txt"):
                (d / extra).touch()
                with self.assertRaises(ValueError):
                    candidate(d, info, "1.0.0")
                (d / extra).unlink()
            exe.write_bytes(b"full")
            with self.assertRaises(ValueError):
                candidate(d, info, "1.0.0")

    def test_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = Path(tmp)
            pkg = BASE.parent / "evileye"
            demo(site, pkg, None)
            cfg = site / "configs/single_video.json"
            original = cfg.read_bytes()
            self.assertFalse(json.loads(original)["controller"]["use_database"])
            db = {
                "database_name": "example",
                "port": 5510,
                "host_name": "localhost",
                "password": "test-secret",
            }
            demo(site, pkg, db)
            self.assertEqual(cfg.read_bytes(), original)
            cfg.unlink()
            demo(site, pkg, db)
            self.assertTrue(json.loads(cfg.read_text())["controller"]["use_database"])
            self.assertNotIn("test-secret", cfg.read_text())
            self.assertEqual(json.loads(cfg.read_text())["database"]["port"], 5510)


if __name__ == "__main__":
    unittest.main()
