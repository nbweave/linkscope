#!/usr/bin/env python3
"""One entry point for existing quality gates and the complete offline test suite.

Run inside the locked environment: uv run --frozen python tools/verify.py
Use --quick for static checks only; it is not a replacement for the full gate.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run(command: Sequence[str], *, env: dict[str, str] | None = None) -> int:
    print("+ " + " ".join(command), flush=True)
    return subprocess.run(command, cwd=ROOT, env=env, check=False).returncode


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--quick", action="store_true", help="Static checks only; no tests or coverage"
    )
    args = parser.parse_args(argv)
    python = sys.executable
    for command in (
        [python, "-m", "ruff", "check", "linkscope", "tools"],
        ["lint-imports", "--no-cache"],
        [python, "tools/check_complexity_baseline.py"],
    ):
        if code := _run(command):
            return code
    if args.quick:
        return 0

    output = ROOT / "artifacts" / "verification"
    output.mkdir(parents=True, exist_ok=True)
    # Isolate each measurement from previous or concurrently running coverage data.
    with tempfile.TemporaryDirectory(prefix="coverage-", dir=output) as directory:
        env = {**os.environ, "COVERAGE_FILE": str(Path(directory) / ".coverage")}
        coverage = [python, "-m", "coverage"]
        tests = _run(
            [
                *coverage,
                "run",
                "--branch",
                "tools/offline_tests.py",
                "-q",
                "--junitxml=" + str(output / "tests.xml"),
            ],
            env=env,
        )
        combined = _run([*coverage, "combine"], env=env)
        if combined:
            return tests or combined
        report = _run([*coverage, "report", "--fail-under=88"], env=env)
        exported = _run([*coverage, "json", "-o", str(output / "coverage.json")], env=env)
        return tests or report or exported


if __name__ == "__main__":
    raise SystemExit(main())
