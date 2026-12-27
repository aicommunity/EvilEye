"""Run the PostgreSQL replay contract in isolation. An empty or skipped suite fails."""

import os
from pathlib import Path

import pytest

TEST = Path(__file__).resolve().parents[1] / "tests/integration/database_controller/test_pg_replay_receipts.py"


class RequiredCases:
    def __init__(self) -> None:
        self.passed = 0
        self.skipped = 0

    def pytest_runtest_logreport(self, report) -> None:
        self.skipped += int(report.skipped)
        self.passed += int(report.when == "call" and report.passed)


def main() -> int:
    os.environ["EVILEYE_REQUIRE_PG_SMOKE"] = "1"
    cases = RequiredCases()
    status = pytest.main([str(TEST), "-p", "no:cacheprovider", "-q"], plugins=[cases])
    if status:
        return int(status)
    if cases.skipped or not cases.passed:
        print(f"Required PostgreSQL tests incomplete. Passed {cases.passed}, skipped {cases.skipped}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
