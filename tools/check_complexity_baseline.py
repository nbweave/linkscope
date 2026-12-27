#!/usr/bin/env python3
"""Ratchet production-code complexity without grandfathering new debt.

The check keys each Ruff finding by its repository-relative path, qualified
function name and rule. Line movement therefore does not create noise.
Existing findings may disappear or improve; new fingerprints and increased
measurements fail the check.

Commands:
  uv run python tools/check_complexity_baseline.py
  uv run python tools/check_complexity_baseline.py --write-baseline
"""

from __future__ import annotations

import argparse
import ast
from collections import Counter
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any


RULES = ("C901", "PLR0912", "PLR0915")
MEASUREMENT_RE = re.compile(r"\((\d+) > (\d+)\)")
REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASELINE = REPO_ROOT / "quality" / "complexity-baseline.json"


class BaselineError(RuntimeError):
    """Raised when Ruff output or the stored baseline is malformed."""


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fail on new or worsened production complexity findings.",
        epilog=(
            "Refresh intentionally after reducing or reviewing debt with: "
            "uv run python tools/check_complexity_baseline.py --write-baseline"
        ),
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=DEFAULT_BASELINE,
        help="baseline JSON path (default: quality/complexity-baseline.json)",
    )
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help="replace the baseline with the current deterministic Ruff findings",
    )
    return parser.parse_args(argv)


def _run_ruff() -> list[dict[str, Any]]:
    command = [
        "ruff",
        "check",
        "linkscope",
        "--select",
        ",".join(RULES),
        "--output-format",
        "json",
        "--exclude",
        "tests",
        "--no-cache",
    ]
    completed = subprocess.run(
        command,
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode not in (0, 1):
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise BaselineError(f"Ruff failed with exit {completed.returncode}: {detail}")
    try:
        findings = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise BaselineError(f"Ruff returned invalid JSON: {exc}") from exc
    if not isinstance(findings, list):
        raise BaselineError("Ruff JSON must be a list")
    return findings


def _relative_path(filename: str) -> tuple[Path, str]:
    path = Path(filename)
    absolute = path.resolve() if path.is_absolute() else (REPO_ROOT / path).resolve()
    try:
        relative = absolute.relative_to(REPO_ROOT)
    except ValueError as exc:
        raise BaselineError(f"Ruff finding is outside repository: {filename}") from exc
    return absolute, relative.as_posix()


def _qualified_name(path: Path, line: int) -> str:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError) as exc:
        raise BaselineError(f"Cannot parse {path}: {exc}") from exc

    candidates: list[tuple[int, int, str]] = []

    def visit(body: list[ast.stmt], prefix: tuple[str, ...] = ()) -> None:
        for node in body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                end_line = node.end_lineno or node.lineno
                name = ".".join((*prefix, node.name))
                if node.lineno <= line <= end_line:
                    candidates.append((node.lineno, end_line, name))
                visit(node.body, (*prefix, node.name))

    visit(tree.body)
    if not candidates:
        return "<module>"
    # The innermost definition has the latest start and then the shortest span.
    return max(candidates, key=lambda item: (item[0], -(item[1] - item[0])))[2]


def _normalise(findings: list[dict[str, Any]]) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for finding in findings:
        code = finding.get("code")
        if code not in RULES:
            continue
        filename = finding.get("filename")
        location = finding.get("location")
        message = finding.get("message")
        if not isinstance(filename, str) or not isinstance(location, dict):
            raise BaselineError(f"Malformed Ruff finding: {finding!r}")
        line = location.get("row")
        column = location.get("column")
        if not isinstance(line, int) or not isinstance(column, int) or not isinstance(message, str):
            raise BaselineError(f"Malformed Ruff location/message: {finding!r}")
        match = MEASUREMENT_RE.search(message)
        if match is None:
            raise BaselineError(f"Cannot parse measurement from Ruff message: {message!r}")
        observed, limit = (int(value) for value in match.groups())
        absolute, relative = _relative_path(filename)
        qualname = _qualified_name(absolute, line)
        fingerprint = f"{relative}:{qualname}:{code}"
        if fingerprint in seen:
            raise BaselineError(f"Duplicate complexity fingerprint: {fingerprint}")
        seen.add(fingerprint)
        entries.append(
            {
                "fingerprint": fingerprint,
                "path": relative,
                "qualname": qualname,
                "code": code,
                "observed": observed,
                "limit": limit,
                "line": line,
                "column": column,
                "message": message,
            }
        )
    entries.sort(key=lambda item: item["fingerprint"])
    counts = Counter(entry["code"] for entry in entries)
    return {
        "version": 1,
        "rules": list(RULES),
        "counts": {rule: counts[rule] for rule in RULES},
        "entries": entries,
    }


def _read_baseline(path: Path) -> dict[str, Any]:
    try:
        baseline = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise BaselineError(f"Cannot read baseline {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise BaselineError(f"Baseline is invalid JSON: {exc}") from exc
    if not isinstance(baseline, dict) or baseline.get("version") != 1:
        raise BaselineError("Unsupported complexity baseline format")
    entries = baseline.get("entries")
    if not isinstance(entries, list):
        raise BaselineError("Baseline entries must be a list")
    fingerprints = [entry.get("fingerprint") for entry in entries if isinstance(entry, dict)]
    if len(fingerprints) != len(entries) or len(set(fingerprints)) != len(fingerprints):
        raise BaselineError("Baseline fingerprints must be present and unique")
    expected_counts = Counter(entry.get("code") for entry in entries)
    stored_counts = baseline.get("counts")
    if stored_counts != {rule: expected_counts[rule] for rule in RULES}:
        raise BaselineError("Baseline counts do not match its entries")
    return baseline


def _compare(current: dict[str, Any], baseline: dict[str, Any]) -> list[str]:
    old = {entry["fingerprint"]: entry for entry in baseline["entries"]}
    errors: list[str] = []
    for entry in current["entries"]:
        previous = old.get(entry["fingerprint"])
        if previous is None:
            errors.append(f"NEW {entry['fingerprint']}: {entry['message']} (line {entry['line']})")
            continue
        if entry["observed"] > previous.get("observed", -1):
            errors.append(
                f"WORSE {entry['fingerprint']}: {previous.get('observed')} -> {entry['observed']}"
            )
    return errors


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    baseline_path = args.baseline
    if not baseline_path.is_absolute():
        baseline_path = REPO_ROOT / baseline_path
    try:
        current = _normalise(_run_ruff())
        if args.write_baseline:
            baseline_path.parent.mkdir(parents=True, exist_ok=True)
            baseline_path.write_text(
                json.dumps(current, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            print(
                f"Wrote {len(current['entries'])} findings to "
                f"{baseline_path.relative_to(REPO_ROOT)}: {current['counts']}"
            )
            return 0
        baseline = _read_baseline(baseline_path)
        errors = _compare(current, baseline)
    except BaselineError as exc:
        print(f"complexity baseline error: {exc}", file=sys.stderr)
        return 2

    if errors:
        print("Complexity ratchet failed:", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 1
    removed = len(baseline["entries"]) - len(current["entries"])
    print(
        f"Complexity ratchet passed: {len(current['entries'])} active findings "
        f"({current['counts']}), {max(removed, 0)} removed from baseline."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
