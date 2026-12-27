"""CLI for non-authoritative control-project comparison."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .bundle import AcceptanceBundleError, verify_bundle
from .models import OverallStatus


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m linkscope.acceptance",
        description="Compare saved stage documents with supplied manual control evidence.",
    )
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--actual-root", required=True)
    parser.add_argument("--intent", required=True, choices=("provisional", "formal"))
    parser.add_argument("--output")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = verify_bundle(args.manifest, args.actual_root, intent=args.intent)
        payload = result.as_dict()
    except AcceptanceBundleError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    rendered = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.output:
        Path(args.output).write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    if result.status in {OverallStatus.ERROR, OverallStatus.FAIL}:
        return 1
    if result.status is OverallStatus.UNAPPROVED:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
