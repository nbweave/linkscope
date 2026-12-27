# -*- coding: utf-8 -*-
"""Declarative CLI surface, independent of transport and exit policy."""

from __future__ import annotations

import argparse
from typing import Callable, Sequence


def configure_parser(
    parser: argparse.ArgumentParser,
    stage_order: Callable[[], Sequence[str]],
) -> None:
    _launch_arguments(parser)
    _run_arguments(parser, stage_order)
    _preflight_arguments(parser)
    _page_arguments(parser)
    _evidence_arguments(parser)
    _donor_read_arguments(parser)


def _launch_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--domain", required=True, help="Client URL or host")
    parser.add_argument(
        "--competitors",
        default="",
        help=(
            "Comma-separated list of 3-6 approved competitors; when omitted, "
            "collect discovers candidates and stops for operator review"
        ),
    )
    parser.add_argument("--outdir", required=True, help="Directory for stage artifacts")
    parser.add_argument(
        "--geo",
        required=True,
        help="Market / pricing region key (e.g. tier1, tier2, emerging, eu, uk)",
    )
    parser.add_argument(
        "--vertical",
        required=True,
        help="Vertical / industry key (e.g. standard, competitive, high_competition, saas)",
    )
    parser.add_argument(
        "--profile",
        dest="profile",
        default=None,
        help="Built-in tier profile preset (default, saas_3tier, compact_2tier)",
    )
    parser.add_argument(
        "--tiers-config",
        dest="tiers_config",
        default=None,
        metavar="PATH",
        help="Path to a custom JSON or TOML tier profile configuration file",
    )
    parser.add_argument(
        "--currency",
        default=None,
        help="ISO-4217 currency code (e.g. USD, EUR, GBP); defaults from active profile/market",
    )
    parser.add_argument(
        "--client-budget",
        dest="client_budget",
        default=None,
        help="Client monthly budget in the active profile/market currency",
    )
    parser.add_argument(
        "--tariff-targets",
        dest="tariff_targets",
        default=None,
        metavar="PATH",
        help=(
            "JSON file with explicit operator money targets keyed by the active "
            "profile's tier IDs"
        ),
    )
    parser.add_argument("--horizon", type=int, default=None, help="Target horizon N in months")
    parser.add_argument(
        "--monotonicity",
        dest="monotonicity",
        action="store_true",
        default=True,
        help="Enforce per-type monotonicity across tiers (enabled by default)",
    )
    parser.add_argument(
        "--no-monotonicity",
        dest="monotonicity",
        action="store_false",
        help="Disable per-type monotonicity across tiers",
    )
    parser.add_argument("--k", default=None, help="Monthly link retention coefficient k in (0, 1]")
    parser.add_argument("--gamma", type=float, default=None, help="Assortment elasticity gamma")
    parser.add_argument(
        "--source",
        required=True,
        choices=("fixture", "manual", "ahrefs"),
        help="Data source adapter: fixture, manual, or ahrefs",
    )
    parser.add_argument(
        "--delivery-level",
        dest="delivery_level",
        choices=("demo", "offline_handoff", "acceptance"),
        default=None,
        help="Delivery gate level: demo (default), offline_handoff, or acceptance",
    )


def _run_arguments(
    parser: argparse.ArgumentParser,
    stage_order: Callable[[], Sequence[str]],
) -> None:
    parser.add_argument("--classification", dest="classification_mode", choices=("off", "host"), default="off")
    parser.add_argument("--classification-handoff", default=None, metavar="DIR")
    parser.add_argument("--continue-classification", action="store_true", default=False)
    parser.add_argument(
        "--force",
        action="store_true",
        help="Recompute every pipeline stage",
    )
    parser.add_argument(
        "--force-from",
        dest="force_from",
        default=None,
        metavar="STAGE",
        help="Recompute from this stage onward: " + ", ".join(stage_order()),
    )
    parser.add_argument(
        "--stop-after",
        dest="stop_after",
        default=None,
        metavar="STAGE",
        help="Stop execution after the specified stage",
    )
    parser.add_argument("--run-id", dest="run_id", default=None, help="Explicit run_id")
    parser.add_argument("--taxonomy", default=None, help="Donor classification taxonomy (b501 or tza)")
    parser.add_argument(
        "--g-basis",
        dest="g_basis",
        choices=("referring_domains_non_spam",),
        default=None,
        help="Explicit donor-gap basis (non-spam referring domains only)",
    )
    parser.add_argument(
        "--reference-mode",
        dest="reference_mode",
        action="store_true",
        default=False,
        help="Reference-only run without plan/report stages (allows N>6 competitors)",
    )
    parser.add_argument(
        "--narrative",
        dest="narrative_mode",
        choices=("off", "fake", "host"),
        default="off",
        help="Narrative mode after deterministic stages: off (default), fake, or host",
    )
    parser.add_argument(
        "--narrative-handoff",
        dest="narrative_handoff",
        default=None,
        metavar="DIR",
        help="Host-agent handoff directory (default: outdir/.narrative-handoff)",
    )
    parser.add_argument(
        "--narrative-response",
        dest="narrative_response",
        default=None,
        metavar="PATH",
        help="Prepared narrative response JSON for --narrative host",
    )
    parser.add_argument(
        "--rebuild-saved",
        dest="rebuild_saved",
        action="store_true",
        default=False,
        help="Recompute analyze..report from saved raw.json without live collection",
    )


def _preflight_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--remaining-units",
        dest="remaining_units",
        type=int,
        default=None,
        help="Remaining API unit quota; queried from source limits when omitted",
    )
    parser.add_argument(
        "--preflight-unknown",
        dest="preflight_unknown",
        choices=("warn", "refuse", "skip"),
        default="warn",
        help="Policy when remaining quota is unknown: warn (default), refuse, or skip",
    )
    parser.add_argument(
        "--dept-daily-use",
        dest="dept_daily_use",
        type=float,
        default=None,
        help="Optional estimated daily team quota usage (defaults to 0)",
    )


def _page_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--page-checks",
        dest="page_checks",
        default=None,
        metavar="PATH",
        help="JSON file containing precomputed page_checks records",
    )
    parser.add_argument(
        "--check-pages",
        dest="check_pages",
        action="store_true",
        default=False,
        help="Enable live HTTP page health checks for client target pages",
    )
    parser.add_argument(
        "--fetch-structure",
        dest="fetch_structure",
        action="store_true",
        default=False,
        help="Fetch client sitemap/navigation structure when organic keywords are absent",
    )
    parser.add_argument(
        "--fetch-rdap",
        dest="fetch_rdap",
        action="store_true",
        default=False,
        help="Resolve domain age via IANA RDAP bootstrap registry",
    )


def _evidence_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--country-code", dest="country_code", default=None)
    parser.add_argument("--region", dest="region", default=None)
    parser.add_argument("--language-code", dest="language_code", default=None)
    parser.add_argument("--priority-pages", dest="priority_pages", default=None)
    parser.add_argument("--anchor-wishes", dest="anchor_wishes", default=None)
    parser.add_argument("--excluded-link-types", dest="excluded_link_types", default=None)
    parser.add_argument("--backlink-sample-limit", dest="backlink_sample_limit", type=int, default=None)
    parser.add_argument("--top-pages-limit", dest="top_pages_limit", type=int, default=None)
    parser.add_argument("--organic-keywords-limit", dest="organic_keywords_limit", type=int, default=None)
    parser.add_argument(
        "--exact-nonspam-row-budget",
        dest="exact_nonspam_row_budget",
        type=int,
        default=None,
        metavar="ROWS",
        help="Row budget ceiling for exact non-spam referring-domain counts (0 disables)",
    )


def _donor_read_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--donor-reads",
        dest="donor_reads",
        choices=("donor-read-v1",),
        default=None,
        help="Enable policy-bound public donor page reads during live collection",
    )
    parser.add_argument(
        "--donor-reads-policy-sha256",
        dest="donor_reads_policy_sha256",
        default=None,
        metavar="SHA256",
        help="Expected SHA-256 digest of the active donor-read policy",
    )
