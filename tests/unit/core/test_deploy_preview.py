import hashlib
import json
import os
import stat

import pytest

from deploy.prepare_preview import candidates, stage


def original(tmp_path):
    root = str(tmp_path / "archive")
    record = {
        "enabled": True,
        "continuous_recording_enabled": True,
        "out_dir": root,
        "retention_days": 7,
        "min_free_space_pct": 80,
    }
    payload = {
        "database": {"image_dir": root},
        "record": record,
        "storage_monitor": {
            "enabled": True,
            "path": root,
            "max_dir_size_gb": 200,
            "retention_days": {
                "streaming_video": 3,
                "event_videos": 3,
                "event_images": 180,
            },
        },
        "pipeline": {
            "sources": [
                {"record": record, "source_ids": ids, "split": len(ids) > 1,
                 "num_split": len(ids) if len(ids) > 1 else 0}
                for ids in [[0], [1, 2], [3, 4]]
            ]
        },
    }
    return json.dumps(payload).encode()


def test_preview_preserves_events_and_disables_old_cleanup_for_rollback(tmp_path):
    data = original(tmp_path)
    out = candidates(data, hashlib.sha256(data).hexdigest(), tmp_path)
    assert out["config.before.json"] == data
    preview = json.loads(out["config.preview.json"])
    storage = preview["storage_monitor"]
    assert storage["mode"] == "preview"
    assert storage["required_mount"] == str(tmp_path)
    assert storage["retention_days"] == {
        "streaming_video": 30,
        "event_videos": 3,
        "event_images": 180,
    }
    assert "max_dir_size_gb" not in storage
    assert [s["queue_size"] for s in preview["pipeline"]["sources"]] == [2, 4, 4]
    for target in [preview, *preview["pipeline"]["sources"]]:
        assert target["record"]["retention_days"] == 30
        assert target["record"]["min_free_space_pct"] == 10
    expected = json.loads(data)
    expected["storage_monitor"]["enabled"] = False
    assert json.loads(out["config.rollback.json"]) == expected


@pytest.mark.parametrize("index, change", [(0, {"split": True}), (1, {"split": False}), (2, {"num_split": 3})])
def test_preview_rejects_inconsistent_split(tmp_path, index, change):
    profile = json.loads(original(tmp_path))
    profile["pipeline"]["sources"][index].update(change)
    data = json.dumps(profile).encode()
    with pytest.raises(ValueError, match="camera split"):
        candidates(data, hashlib.sha256(data).hexdigest(), tmp_path)


def test_preview_rejects_drift_and_wrong_archive(tmp_path):
    data = original(tmp_path)
    digest = hashlib.sha256(data).hexdigest()
    with pytest.raises(ValueError, match="changed"):
        candidates(data + b" ", digest, tmp_path)
    with pytest.raises(ValueError, match="Archive"):
        candidates(data, digest, tmp_path / "different")
    modified = data.replace(b"200", b"500")
    with pytest.raises(ValueError, match="legacy policy"):
        candidates(modified, hashlib.sha256(modified).hexdigest(), tmp_path)
    edited = json.loads(data)
    edited["pipeline"]["sources"][1]["queue_size"] = 8
    modified = json.dumps(edited).encode()
    with pytest.raises(ValueError, match="queue limit"):
        candidates(modified, hashlib.sha256(modified).hexdigest(), tmp_path)


@pytest.mark.skipif(os.name != "posix", reason="Linux deployment permissions")
def test_private_staging_refuses_existing_files_and_symlinks(tmp_path):
    directory = tmp_path / "staging"
    directory.mkdir(mode=0o700)
    content = {"config.before.json": b"a", "config.preview.json": b"b"}
    symlink = directory / "config.preview.json"
    symlink.symlink_to(tmp_path / "absent")
    with pytest.raises(ValueError, match="already staged"):
        stage(directory, content)
    assert not (directory / "config.before.json").exists()
    symlink.unlink()
    stage(directory, content)
    for name, value in content.items():
        path = directory / name
        assert path.read_bytes() == value
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with pytest.raises(ValueError, match="already staged"):
        stage(directory, content)
