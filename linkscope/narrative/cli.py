# -*- coding: utf-8 -*-
"""CLI for python -m linkscope.narrative."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from linkscope.narrative.constants import HANDOFF_DIRNAME, IDENTITY_NAME
from linkscope.narrative.errors import NarrativeError
from linkscope.narrative.io import load_json
from linkscope.narrative.protocol import (
    finalize_handoff,
    generate_handoff,
    prepare_handoff,
    validate_handoff,
)
from linkscope.narrative.timing import authoring_summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m linkscope.narrative",
        description="Prepare, generate, validate and finalize narrative handoff artifacts.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    prepare = sub.add_parser("prepare", help="Write identity, evidence, prompt and schema.")
    prepare.add_argument("--outdir", required=True)
    prepare.add_argument("--handoff")
    prepare.add_argument("--run-id")
    prepare.add_argument("--provider", choices=("fake", "host"), default="fake")

    generate = sub.add_parser("generate", help="Write response.json from fake or host-agent.")
    generate.add_argument("--handoff", required=True)
    generate.add_argument("--provider", choices=("fake", "host"), default="fake")
    generate.add_argument("--response")

    validate = sub.add_parser("validate", help="Validate handoff/response.json.")
    validate.add_argument("--handoff", required=True)

    finalize = sub.add_parser("finalize", help="Write narrative.json; does not edit xlsx.")
    finalize.add_argument("--outdir", required=True)
    finalize.add_argument("--handoff", required=True)

    timing = sub.add_parser("timing", help="Print observed host authoring timing; changes nothing.")
    timing.add_argument("--handoff", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "prepare":
            outdir = Path(args.outdir)
            handoff = Path(args.handoff) if args.handoff else outdir / HANDOFF_DIRNAME
            prepare_handoff(
                outdir, handoff, run_id=args.run_id or "", provider=args.provider
            )
        elif args.command == "generate":
            generate_handoff(
                Path(args.handoff),
                provider=args.provider,
                response_path=args.response,
            )
        elif args.command == "validate":
            validate_handoff(Path(args.handoff))
        elif args.command == "finalize":
            finalize_handoff(Path(args.outdir), Path(args.handoff))
        elif args.command == "timing":
            handoff = Path(args.handoff)
            identity = load_json(handoff / IDENTITY_NAME)
            print(json.dumps(authoring_summary(handoff, identity), ensure_ascii=False, indent=1))
        else:
            return 2
    except NarrativeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0
