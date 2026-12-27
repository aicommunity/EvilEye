#!/usr/bin/env python3
"""Run the selected test directories without falling back to pytest discovery."""

import argparse
import subprocess
import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
KINDS = ("unit", "integration")


def run_tests(test_type=None, category=None, verbose=False, coverage=False, *, parallel=False, markers=None):
    roots = [TESTS_DIR / kind for kind in KINDS if test_type in (None, kind)]
    paths = [root for root in roots if root.is_dir()]
    if category is not None:
        categories = [
            child for root in paths for child in root.iterdir()
            if child.is_dir() and not child.is_symlink() and not child.name.startswith((".", "_"))
        ]
        paths = [child for child in categories if child.name == category]
        if not paths:
            names = ", ".join(sorted({child.name for child in categories}))
            print(f"Unknown category {category!r}. Available categories: {names}", file=sys.stderr)
            return 2
    if not paths:
        print(f"No matching test directories for {test_type!r}", file=sys.stderr)
        return 2

    cmd = [sys.executable, "-m", "pytest", "-v" if verbose else "-q"]
    if coverage:
        cmd.extend(["--cov=evileye", "--cov-report=html", "--cov-report=term"])
    if parallel:
        cmd.extend(["-n", "auto"])
    if markers:
        cmd.extend(["-m", markers])
    cmd.extend(str(path) for path in paths)
    print(f"Running tests: {' '.join(cmd)}", flush=True)
    return subprocess.run(cmd, cwd=TESTS_DIR.parent, check=False).returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--type", dest="test_type", choices=KINDS)
    parser.add_argument("--category", help="Exact subdirectory name, e.g. capture or detection")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--coverage", action="store_true")
    parser.add_argument("-p", "--parallel", action="store_true")
    parser.add_argument("-m", "--markers")
    sys.exit(run_tests(**vars(parser.parse_args())))


if __name__ == "__main__":
    main()
