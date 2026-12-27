import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import check_pg_smoke


@pytest.fixture()
def runner(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    import run_all_tests

    monkeypatch.setattr(run_all_tests, "TESTS_DIR", tmp_path)
    for folder in ("unit/capture", "unit/core", "integration/capture"):
        (tmp_path / folder).mkdir(parents=True)
    return run_all_tests


@pytest.mark.parametrize("category", ["", "unknown", "..", "unit", "apt", "capture/../core"])
def test_bad_category_never_starts_pytest(runner, category, monkeypatch):
    monkeypatch.setattr(runner.subprocess, "run", lambda *_a, **_kw: pytest.fail("unexpected pytest"))
    assert runner.run_tests(category=category) == 2


@pytest.mark.parametrize("kind", [None, "integration", "unit"])
def test_exact_category_and_active_python(runner, kind, monkeypatch, tmp_path):
    def run(command, cwd, check):
        assert check is False
        assert cwd == tmp_path.parent
        paths = [tmp_path / k / "capture" for k in ("unit", "integration") if kind in (None, k)]
        assert command == [sys.executable, "-m", "pytest", "-q", *map(str, paths)]
        return SimpleNamespace(returncode=5)

    monkeypatch.setattr(runner.subprocess, "run", run)
    assert runner.run_tests(kind, "capture") == 5


@pytest.mark.parametrize("passed, skipped, status, expected", [
    (1, 0, 0, 0), (1, 1, 0, 1), (0, 0, 0, 1), (0, 0, 5, 5),
])
def test_pg_gate_requires_passed_cases(monkeypatch, passed, skipped, status, expected):
    def main(args, plugins):
        assert args[0].endswith("test_pg_replay_receipts.py")
        plugins[0].passed, plugins[0].skipped = passed, skipped
        return status

    monkeypatch.setenv("EVILEYE_REQUIRE_PG_SMOKE", "0")
    monkeypatch.setattr(pytest, "main", main)
    assert check_pg_smoke.main() == expected
    assert check_pg_smoke.os.environ["EVILEYE_REQUIRE_PG_SMOKE"] == "1"
