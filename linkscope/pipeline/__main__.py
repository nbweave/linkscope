# -*- coding: utf-8 -*-
"""CLI: python -m linkscope.pipeline

The source is always explicit. --source ahrefs reads AHREFS_API_KEY.
--check-pages / --fetch-structure /
--fetch-rdap resolves IANA's bootstrap and queries the authoritative registry,
not Ahrefs.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Sequence

from linkscope.pipeline._cli_arguments import configure_parser as _configure_parser
from linkscope.pipeline.diagnostics import FAILED_OPERATOR_MESSAGE
from linkscope.pipeline.runner import (
    STAGE_ORDER,
    PipelineError,
    PipelineResult,
    run_pipeline,
)
from linkscope.pipeline.status import ResultStatus


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m linkscope.pipeline",
        description="End-to-end backlink planning pipeline: collect -> report.xlsx.",
    )
    _configure_parser(parser, lambda: STAGE_ORDER)
    return parser


def _split_competitors(raw: str) -> list[str] | None:
    parts = [item.strip() for item in (raw or "").split(",") if item.strip()]
    return parts or None


def _parse_decimal(raw: str | None) -> Decimal | None:
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return Decimal(str(raw))
    except (InvalidOperation, ValueError) as exc:
        raise SystemExit(f"invalid number: {raw}") from exc


def _load_page_checks(path: str | None) -> list | None:
    if path is None:
        return None
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise SystemExit(f"cannot read page_checks: {path}") from exc
    except json.JSONDecodeError as exc:
        raise SystemExit(f"invalid page_checks JSON: {path}") from exc
    if not isinstance(payload, list):
        raise SystemExit("page_checks must be a JSON list of objects")
    return payload


def _load_tariff_targets(path: str) -> dict:
    """Read explicit operator money targets preserving Decimal precision."""
    try:
        payload = json.loads(
            Path(path).read_text(encoding="utf-8"), parse_float=Decimal
        )
    except (OSError, UnicodeError) as exc:
        raise PipelineError(f"cannot read tariff_targets: {path}") from exc
    except json.JSONDecodeError as exc:
        raise PipelineError(f"invalid tariff_targets JSON: {path}") from exc
    if not isinstance(payload, dict):
        raise PipelineError("tariff_targets must be a JSON object")
    return payload


@dataclass
class _CliTransports:
    page: object | None = None
    structure: object | None = None
    rdap: object | None = None

    def open(self, args: argparse.Namespace) -> None:
        if args.check_pages:
            from linkscope.modules.pagecheck import HttpxPageTransport

            self.page = HttpxPageTransport()
        if args.fetch_structure:
            from linkscope.modules.structure import HttpxStructureTransport

            self.structure = HttpxStructureTransport()
        if args.fetch_rdap:
            from linkscope.modules.rdap import HttpxRdapTransport

            self.rdap = HttpxRdapTransport()

    def close(self) -> None:
        for item in (self.page, self.structure, self.rdap):
            closer = getattr(item, "close", None)
            if callable(closer):
                closer()


def _invoke_pipeline_from_cli(
    args: argparse.Namespace, transports: _CliTransports
) -> PipelineResult:
    """Translate CLI inputs only after transport acquisition, in argument order."""
    if args.profile and args.tiers_config:
        raise PipelineError("pass either --profile or --tiers-config, not both")
    tier_profile = args.tiers_config or args.profile

    extra: dict = {
        "geo": args.geo,
        "vertical": args.vertical,
        "remaining_units": args.remaining_units,
        "preflight_unknown": args.preflight_unknown,
    }
    if args.tariff_targets is not None:
        extra["tariff_targets"] = _load_tariff_targets(args.tariff_targets)
    if args.dept_daily_use is not None:
        extra["dept_daily_use"] = args.dept_daily_use
    if transports.structure is not None:
        extra["structure_transport"] = transports.structure
    if transports.rdap is not None:
        extra["rdap_transport"] = transports.rdap
    if args.donor_reads is not None:
        extra["donor_reads"] = args.donor_reads
    return run_pipeline(
        args.domain,
        _split_competitors(args.competitors),
        outdir=args.outdir,
        source=args.source,
        force=args.force,
        force_from=args.force_from,
        stop_after=args.stop_after,
        run_id=args.run_id,
        geo=args.geo,
        vertical=args.vertical,
        currency=args.currency,
        client_budget=_parse_decimal(args.client_budget),
        horizon=args.horizon,
        monotonicity=args.monotonicity,
        k=_parse_decimal(args.k),
        gamma=args.gamma,
        taxonomy=args.taxonomy,
        g_basis=args.g_basis,
        reference_mode=args.reference_mode,
        delivery_level=args.delivery_level,
        page_checks=_load_page_checks(args.page_checks),
        page_transport=transports.page,
        settings=extra,
        country_code=args.country_code,
        region=args.region,
        language_code=args.language_code,
        priority_pages=_split_competitors(args.priority_pages),
        anchor_wishes=_split_competitors(args.anchor_wishes),
        excluded_link_types=_split_competitors(args.excluded_link_types),
        backlink_sample_limit=args.backlink_sample_limit,
        top_pages_limit=args.top_pages_limit,
        organic_keywords_limit=args.organic_keywords_limit,
        exact_nonspam_row_budget=args.exact_nonspam_row_budget,
        narrative_mode=args.narrative_mode,
        narrative_handoff=args.narrative_handoff,
        narrative_response=args.narrative_response,
        rebuild_saved=args.rebuild_saved,
        classification_mode=args.classification_mode,
        classification_handoff=args.classification_handoff,
        continue_classification=args.continue_classification,
        tier_profile=tier_profile,
    )


def _print_cli_result(result: PipelineResult) -> int:
    """Publish the existing JSON dialect only after owned transports close."""
    payload = {
        "run_id": result.run_id,
        "status": result.status.value,
        "generation_passed": result.generation_passed,
        "ran": list(result.ran),
        "skipped": list(result.skipped),
        "codes": sorted(result.codes()),
        "error": result.error,
        "report": None if result.report_path is None else str(result.report_path),
        "provisional_report": (
            None
            if result.provisional_report_path is None
            else str(result.provisional_report_path)
        ),
        "delivery_level": result.delivery_level,
        "withheld_reasons": list(result.withheld_reasons),
    }
    print(json.dumps(payload, ensure_ascii=False))
    if result.status is ResultStatus.FAILED:
        print(FAILED_OPERATOR_MESSAGE)
        return 1
    return 0


def _check_donor_reads_policy(args: argparse.Namespace) -> None:
    """The operator's approved policy fingerprint must be this code's, before any source."""
    if args.donor_reads is None and args.donor_reads_policy_sha256 is None:
        return
    from linkscope.pipeline.donor_read_plan import policy_sha256

    if args.donor_reads is None or args.donor_reads_policy_sha256 != policy_sha256():
        raise PipelineError(
            "--donor-reads needs --donor-reads-policy-sha256 equal to this code's policy; "
            "nothing was started"
        )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    transports = _CliTransports()
    try:
        _check_donor_reads_policy(args)
        transports.open(args)
        result = _invoke_pipeline_from_cli(args, transports)
    except PipelineError as exc:
        print(str(exc), file=sys.stderr)
        print(FAILED_OPERATOR_MESSAGE)
        return 1
    finally:
        transports.close()
    return _print_cli_result(result)


if __name__ == "__main__":
    sys.exit(main())
