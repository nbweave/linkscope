#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The one verification sequence for the content-evidence branch.

1. The project gate, tools/verify.py, which runs every test under the offline
   guard (tools/offline_tests.py). There the loopback fetch tests are skipped.
2. The loopback fetch suite, without the guard: every fetch test must run.
   A skip, failure or error, or no tests at all, fails the sequence.

Only both steps passing counts as full validation; a skipped loopback test never
does. The guard itself is not changed. Local loopback only; nothing leaves the host.

Setup (html5lib is an exact runtime dependency, pinned identically in the content-evidence group):
    uv sync --frozen --group content-evidence
Usage: python tools/verify_content_evidence.py [--skip-gate]
(--skip-gate reruns only step 2 and prints that the sequence is incomplete.)
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from typing import Sequence

ROOT = Path(__file__).resolve().parents[1]
LOOPBACK_SUITE = ("tests/fleet/test_content_fetch.py", "tests/fleet/test_content_fetch_rules.py",
                  "tests/fleet/test_donor_read_boundaries_loopback.py")
REPORT = ROOT / "artifacts" / "verification" / "loopback-fetch.xml"


def loopback_counts(junit: Path) -> dict[str, int]:
    """tests, failures, errors and skipped, summed over every test suite in a JUnit file."""
    root = ElementTree.parse(junit).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    return {key: sum(int(suite.get(key, 0)) for suite in suites)
            for key in ("tests", "failures", "errors", "skipped")}


def loopback_complete(counts: dict[str, int]) -> bool:
    return counts["tests"] > 0 and counts["failures"] == counts["errors"] == counts["skipped"] == 0


def _clean_env() -> dict[str, str]:
    """No inherited pytest options: nothing may deselect or add tests to step 2."""
    return {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}


def collected(python: str) -> int:
    """How many tests the loopback suite has, counted in the same clean environment."""
    out = subprocess.run([python, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
                          *LOOPBACK_SUITE], cwd=ROOT, env=_clean_env(), capture_output=True, text=True,
                         check=False).stdout
    match = re.search(r"(\d+) tests? collected", out)
    return int(match.group(1)) if match else 0


SETUP_MESSAGE = ("setup missing: html5lib is not installed (an exact runtime dependency, pinned identically in "
                 "the content-evidence group); run: uv sync --frozen --group content-evidence")


def dependencies_present() -> bool:
    return importlib.util.find_spec("html5lib") is not None


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    python = sys.executable
    if not dependencies_present():
        print(SETUP_MESSAGE)  # nothing is installed here: the verifier never reaches the network
        return 3
    if "--skip-gate" not in args:
        gate = subprocess.run([python, "tools/verify.py"], cwd=ROOT, check=False).returncode
        if gate != 0:
            print(f"step 1 failed: tools/verify.py exited {gate}")
            return gate
        print("step 1 passed: guarded gate")
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.unlink(missing_ok=True)  # a stale report from an earlier run is never read
    expected = collected(python)
    suite = subprocess.run([python, "-m", "pytest", "-q", "-p", "no:cacheprovider", *LOOPBACK_SUITE,
                            f"--junitxml={REPORT}"], cwd=ROOT, env=_clean_env(), check=False).returncode
    counts = loopback_counts(REPORT) if REPORT.is_file() else {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    if suite != 0 or not loopback_complete(counts) or counts["tests"] != expected:
        print(f"step 2 failed: loopback suite exit {suite}, {counts}, expected {expected} tests")
        return suite or 1
    print(f"step 2 passed: loopback suite {counts['tests']} tests, none skipped")
    if "--skip-gate" in args:
        print("incomplete: step 1 was skipped, so this is not full validation")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
