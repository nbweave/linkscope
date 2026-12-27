#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CLI tool for bounded offline import of historical Ahrefs collection artifacts.

Usage:
    python tools/import_historical_collection.py \
        --input-dir /path/to/numeric-v5 \
        --outdir /path/to/clean-outdir \
        [--tariff-targets /path/to/targets.json] \
        [--recompute]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from linkscope.pipeline.historical_import import (  # noqa: E402
    install_socket_guard,
    prepare_historical_import,
    recompute_imported_collection,
    validate_historical_inputs,
)


def _print_pending(result, args):
    if result.operator_message != "AWAITING_CLASSIFICATION_RESPONSE":
        return False
    outdir = str(args.outdir.resolve())
    handoff = result.documents["classification_handoff"]
    continuation = [sys.executable, str(Path(__file__).resolve()), "--outdir", outdir,
                    "--continue-classification", "--classification-handoff", handoff, "--stop-after", "plan"]
    if args.narrative_mode != "off":
        continuation.extend(["--narrative", args.narrative_mode])
    print(json.dumps(dict(status=result.operator_message, handoff=handoff,
                         host_queue=result.documents["host_queue"], report=None, provisional_report=None,
                         client_approved=False, continuation_argv=continuation,
                         assemble_argv=[sys.executable, "-m", "linkscope.pipeline.vendor_classification",
                                        "assemble-jobs", "--outdir", outdir, "--handoff", handoff]),
                     ensure_ascii=False))
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Import historical collection artifacts into a LinkScope output directory offline."
    )
    parser.add_argument(
        "--input-dir",
        type=Path,
        required=False,
        default=None,
        help="Path to folder containing historical raw.json and classified.json",
    )
    parser.add_argument(
        "--outdir",
        type=Path,
        required=True,
        help="Target output directory for pipeline stages and manifest",
    )
    parser.add_argument(
        "--tariff-targets",
        type=Path,
        default=None,
        help="Optional path to operator-approved exact tariff targets JSON",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing output directory contents if non-empty",
    )
    parser.add_argument(
        "--recompute",
        action="store_true",
        help="Execute offline recomputation (analyze through report) immediately after import",
    )
    parser.add_argument(
        "--expected-raw-sha256",
        type=str,
        default=None,
        help="Optional expected SHA-256 for raw.json",
    )
    parser.add_argument(
        "--expected-classified-sha256",
        type=str,
        default=None,
        help="Optional expected SHA-256 for classified.json",
    )
    parser.add_argument(
        "--narrative",
        dest="narrative_mode",
        choices=("off", "fake", "host"),
        default="off",
        help="Narrative mode after deterministic stages: off (default), fake, or host",
    )
    parser.add_argument("--classification", dest="classification_mode", choices=("off", "host"), default=None,
                        help="Opt-in historical HOST replay; continuation inherits the admitted mode")
    parser.add_argument("--classification-handoff", type=Path, default=None)
    parser.add_argument("--retained-context", type=Path, default=None,
                        help="Original immutable vendor-context.json; omission explicitly uses saved ten fields only")
    parser.add_argument("--continue-classification", action="store_true",
                        help="Continue an admitted historical HOST replay without preparing a new import")
    parser.add_argument(
        "--narrative-handoff",
        dest="narrative_handoff",
        type=Path,
        default=None,
        metavar="DIR",
        help="Directory for host-agent narrative handoff",
    )
    parser.add_argument(
        "--narrative-response",
        dest="narrative_response",
        type=Path,
        default=None,
        metavar="PATH",
        help="Pre-generated narrative response.json for --narrative host",
    )
    parser.add_argument(
        "--priority-pages",
        dest="priority_pages",
        type=str,
        default=None,
        help="Optional comma-separated URLs or JSON array file of priority pages",
    )
    parser.add_argument(
        "--stop-after",
        dest="stop_after",
        type=str,
        default=None,
        help="Optional stage to stop after (e.g. plan)",
    )
    parser.add_argument(
        "--force-from",
        dest="force_from",
        type=str,
        default=None,
        metavar="STAGE",
        help="Optional stage to force execution from (classify reclassifies saved raw.json; report is the narrative continuation). Collect is forbidden under rebuild-saved.",
    )

    args = parser.parse_args(argv)

    # Arm socket denial guard before executing anything
    install_socket_guard()

    priority_pages_list: list[str] | None = None
    if args.priority_pages is not None:
        p = Path(args.priority_pages)
        if p.is_file():
            try:
                loaded = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    priority_pages_list = [str(u).strip() for u in loaded if str(u).strip()]
                else:
                    print(f"Error: priority-pages JSON must be a list: {args.priority_pages}", file=sys.stderr)
                    return 2
            except Exception as exc:
                print(f"Error reading priority-pages JSON: {exc}", file=sys.stderr)
                return 2
        else:
            priority_pages_list = [u.strip() for u in args.priority_pages.split(",") if u.strip()]

    targets_dict = None
    if args.tariff_targets is not None:
        if not args.tariff_targets.is_file():
            print(f"Error: tariff targets file not found: {args.tariff_targets}", file=sys.stderr)
            return 2
        try:
            with open(args.tariff_targets, encoding="utf-8") as f:
                targets_dict = json.load(f)
        except Exception as exc:
            print(f"Error: cannot read tariff targets JSON: {exc}", file=sys.stderr)
            return 2

    if args.force_from is None and not args.continue_classification and args.input_dir is None:
        print("Error: --input-dir is required when preparing an import", file=sys.stderr)
        return 2

    try:
        if args.force_from is not None or args.continue_classification:
            if args.force or args.retained_context is not None:
                raise ValueError("Continuation cannot replace source evidence or force the output directory")
            if not args.outdir.exists() or not args.outdir.is_dir():
                print(f"Error: output directory does not exist: {args.outdir}", file=sys.stderr)
                return 1
            if not (args.outdir / "raw.json").is_file():
                print(f"Error: missing raw.json in {args.outdir}", file=sys.stderr)
                return 1
            if not (args.outdir / "run-manifest.json").is_file():
                print(f"Error: missing run-manifest.json in {args.outdir}", file=sys.stderr)
                return 1

            print(f"Executing offline recomputation under socket guard (force-from {args.force_from})...")
            result = recompute_imported_collection(
                args.outdir,
                priority_pages=priority_pages_list,
                tariff_targets=targets_dict,
                force_from=args.force_from,
                stop_after=args.stop_after,
                narrative_mode=args.narrative_mode,
                narrative_response=args.narrative_response,
                narrative_handoff=args.narrative_handoff,
                classification_mode=args.classification_mode,
                classification_handoff=args.classification_handoff,
            )
            if _print_pending(result, args):
                return 0
            print(f"  Recompute status: {result.status.value}")
            print(f"  Stages executed: {', '.join(result.ran)}")
            print(f"  Stages skipped:  {', '.join(result.skipped)}")
            if result.report_path:
                print(f"  Report generated: {result.report_path}")
            elif result.provisional_report_path:
                print(f"  Provisional report: {result.provisional_report_path}")
            if result.withheld_reasons:
                print(f"  Withheld reasons: {', '.join(result.withheld_reasons)}")
            if result.error:
                print(f"  Error: {result.error}", file=sys.stderr)
                return 1

            print("Historical offline import completed successfully.")
            return 0

        print(f"Validating historical collection inputs in {args.input_dir}...")
        data = validate_historical_inputs(
            args.input_dir,
            expected_raw_sha256=args.expected_raw_sha256,
            expected_classified_sha256=args.expected_classified_sha256,
        )
        print(f"  Client domain: {data.domain}")
        print(f"  Competitors ({len(data.competitors)}): {', '.join(data.competitors)}")
        print(f"  raw.json SHA-256:        {data.raw_sha256}")
        print(f"  classified.json SHA-256: {data.classified_sha256}")

        print(f"Preparing imported bundle in {args.outdir}...")
        prepare_historical_import(
            data,
            args.outdir,
            force=args.force,
            priority_pages=priority_pages_list,
            tariff_targets=targets_dict,
            narrative_mode=args.narrative_mode,
            narrative_response=args.narrative_response,
            narrative_handoff=args.narrative_handoff,
            classification_mode=args.classification_mode or "off",
            classification_handoff=args.classification_handoff,
            retained_context=args.retained_context,
        )
        print("  Preserved raw.json; built a fresh deterministic HOST baseline" if args.classification_mode == "host"
              else "  Copied raw.json and classified.json")
        print("  Stamped run-manifest.json with truthful imported provenance")

        if args.recompute:
            print("Executing offline recomputation under socket guard (rebuild-saved)...")
            result = recompute_imported_collection(
                args.outdir,
                priority_pages=priority_pages_list,
                tariff_targets=targets_dict,
                stop_after=args.stop_after,
                narrative_mode=args.narrative_mode,
                narrative_response=args.narrative_response,
                narrative_handoff=args.narrative_handoff,
                classification_mode=args.classification_mode,
                classification_handoff=args.classification_handoff,
            )
            if _print_pending(result, args):
                return 0
            print(f"  Recompute status: {result.status.value}")
            print(f"  Stages executed: {', '.join(result.ran)}")
            print(f"  Stages skipped:  {', '.join(result.skipped)}")
            if result.report_path:
                print(f"  Report generated: {result.report_path}")
            elif result.provisional_report_path:
                print(f"  Provisional report: {result.provisional_report_path}")
            if result.withheld_reasons:
                print(f"  Withheld reasons: {', '.join(result.withheld_reasons)}")
            if result.error:
                print(f"  Error: {result.error}", file=sys.stderr)
                return 1

        print("Historical offline import completed successfully.")
        return 0

    except Exception as exc:
        print(f"Import failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
