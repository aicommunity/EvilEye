import json
from types import SimpleNamespace

import pytest

from scripts import tdps7_acceptance_gate as gate


def run(**kwargs):
    return {"exit": 0, "total_sec": 60, "detector_in": 900, "tracker_out": 846, **kwargs}


@pytest.mark.parametrize("change", [
    {"exit": -7}, {"exit": 1}, {"exit": None}, {"timed_out": True},
    {"detector_in": 1, "tracker_out": 1}, {"detector_in": 902},
    {"tracker_out": 901}, {"total_sec": 0}, {"total_sec": float("nan")},
])
def test_invalid_measurement(change):
    with pytest.raises(ValueError):
        gate.measure(run(**change), 810, 901)


@pytest.fixture()
def invocation(monkeypatch, tmp_path):
    configs = tmp_path / "configs"
    configs.mkdir()
    original = configs / "_tdps7_acceptance.json"
    original.write_text("original", encoding="utf-8")
    model = tmp_path / "model.pt"
    model.write_bytes(b"model")
    report = tmp_path / "reports" / "result.md"
    monkeypatch.setattr(gate, "TREE", tmp_path)
    monkeypatch.setattr(gate, "frame_count", lambda _: 901)
    monkeypatch.setattr(gate, "build_config", lambda *_, **kw: {"tracker": kw["tracker"]})
    monkeypatch.setattr(gate, "make_clip", lambda *_: model)
    monkeypatch.setattr(gate.subprocess, "run", lambda *_a, **_kw: SimpleNamespace(stdout="rev"))
    yield ["--video", "clip", "--model", "model.pt", "--report", str(report)], report
    assert list(configs.iterdir()) == [original]
    assert original.read_text(encoding="utf-8") == "original"


@pytest.mark.parametrize("last, limit, code", [
    (run(), "14", 0), (run(), "15", 1), (run(exit=1), "14", 2),
    (run(detector_in=810, tracker_out=810), "14", 2),
    (run(tracker_out=780), "10", 1),
])
def test_all_runs_required_and_reported(invocation, last, limit, code, monkeypatch):
    args, report = invocation
    results = iter([run(), run(tracker_out=800), last])

    def execute(_tree, config, _timeout):
        assert json.loads(config.read_text(encoding="utf-8"))["tracker"] is True
        return next(results)

    monkeypatch.setattr(gate, "run_once", execute)
    assert gate.main(args + ["--min-tracker-fps", limit]) == code
    text = report.read_text(encoding="utf-8")
    assert ["PASS", "FAIL", "ERROR"][code] in text
    assert "14.100 FPS" in text
    assert "SHA-256" in text


def test_short_clip_stops_before_launch(invocation, monkeypatch):
    args, _ = invocation
    monkeypatch.setattr(gate, "frame_count", lambda _: 809)
    monkeypatch.setattr(gate, "run_once", lambda *_: pytest.fail("unexpected launch"))
    assert gate.main(args) == 2
