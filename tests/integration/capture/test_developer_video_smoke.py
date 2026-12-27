"""Exercise the documented first run without an external source, weights or a database."""

import json
import os
import subprocess
import sys

import cv2
import numpy as np
import pytest


@pytest.mark.integration
def test_capture_sample_from_an_isolated_site(tmp_path, project_root_path):
    site = tmp_path / "local-site"
    configs = site / "configs"
    videos = site / "videos"
    configs.mkdir(parents=True)
    videos.mkdir()
    clip = videos / "planes_sample.mp4"
    writer = cv2.VideoWriter(str(clip), cv2.VideoWriter_fourcc(*"mp4v"), 15, (320, 240))
    try:
        assert writer.isOpened()
        for i in range(45):
            image = np.zeros((240, 320, 3), dtype=np.uint8)
            image[30:90, 20 + i * 4:50 + i * 4] = 128
            writer.write(image)
    finally:
        writer.release()

    sample = project_root_path / "evileye/samples_configs/pipeline_capture.json"
    cfg = json.loads(sample.read_text(encoding="utf-8"))
    assert not cfg["controller"]["use_database"] and not cfg["record"]["enabled"]
    assert cfg["pipeline"]["sources"][0]["camera"] == "videos/planes_sample.mp4"
    cfg["storage_monitor"]["enabled"] = False
    (configs / sample.name).write_text(json.dumps(cfg), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("EVILEYE_")}
    env.update(EVILEYE_SITE_DIR=str(site), PYTHONPATH=str(project_root_path),
               QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "evileye.process_wrapper", "--config", f"configs/{sample.name}",
         "--no-gui", "--autoclose"],
        cwd=site, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120,
        encoding="utf-8", errors="replace", check=False,
    )
    assert result.returncode == 0, result.stdout[-1500:]
    assert "Video initialized:" in result.stdout and "Pipeline started" in result.stdout
    assert "Application finished with code: 0" in result.stdout
