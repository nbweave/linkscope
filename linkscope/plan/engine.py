# -*- coding: utf-8 -*-
"""Assemble plan.json. Diagnostic order is a serialized contract."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping, Sequence

from linkscope.constants import withheld_purchase_types
from linkscope.pipeline.status import DiagnosticCode
from linkscope.plan.check_evidence import reconcile_supplied_page_checks
from linkscope.plan.constants import (
    DEFAULT_HOMEPAGE_SHARE_HIGH,
    DEFAULT_HOMEPAGE_SHARE_LOW,
    SCHEMA_VERSION,
    _ARTICLES_WITHHELD_TEXT,
    _CHECKS_MISSING,
    _GAP_NO_PAGES,
)
from linkscope.plan.inputs import (
    _deep_merge,
    _extract_backlinks,
    _extract_existing_anchors,
    _extract_keywords,
    _extract_structure_urls,
    _extract_tariff_quantities,
    _homepage_and_domain,
    _homepage_ur_below_competitors,
    _index_checks,
    _merge_settings,
    _resolve_max_pages,
    _settings_snapshot,
)
from linkscope.plan.month import (
    _ArticlePlanError,
    _build_month,
    _page_is_defended,
    any_article_anchor,
    band_overflow,
    exact_band_shortfall,
    exact_base,
    homepage_share,
    measured_query,
    normalise_anchor_mix,
)
from linkscope.plan.models import AnchorMix, KeywordHit, SelectedPage
from linkscope.plan.pages import _build_strategy, _select_pages
from linkscope.plan.support import (
    _as_str,
    _brand_from_host,
    _host_of,
    _now_stamp,
    _ru_page_label,
    _unique_diagnostics,
)


def _defended_urls(pages: Sequence[SelectedPage], existing_anchors: set[str]) -> set[str]:
    """Pages with only protected ranking queries, including home/priority roles."""
    return {
        page.url for page in pages
        if _page_is_defended(page, existing_anchors)
    }


def _annotate_shortfalls(
    exact_shortfalls: Sequence[tuple[str, dict[str, Any]]],
    first_month: Mapping[str, Mapping[str, Any]],
    pages: Sequence[SelectedPage],
    existing_anchors: set[str],
    *,
    worded_urls: set[str],
    homepage_url: str | None,
) -> None:
    """Plan-level counts, identical for every tariff, for the strategy text.

    A homepage without a measured query is left out, as in exact_band_shortfall.
    Worded pages have a measured query of their own. Explicit custom profiles
    retain authored wording only for partial anchors. Defended TOP-1-3 pages keep
    unanchored links only, so the page counts leave them out.
    """
    if not exact_shortfalls:
        return
    defended = _defended_urls(pages, existing_anchors)
    linked_urls = {
        str(row["url"])
        for month in first_month.values()
        for row in month.get("rows") or ()
        if row.get("url")
    } - ({homepage_url} - worded_urls - defended)
    # Our wording serves a diluted anchor only on a page without a measured
    # query of its own; a defended page takes unanchored links only.
    authored = {
        p.url for p in pages
        if p.url not in defended
        and measured_query(p.url, p, existing_anchors) is None
        and _ru_page_label(p.url) is not None
    }
    counts = {
        "plan_pages": len(linked_urls - defended),
        "plan_worded": len((linked_urls - defended) & worded_urls),
        # Authored fallback is capability only, never measured ranking evidence.
        "plan_anchorable": len(linked_urls & authored),
        "plan_defended": len(linked_urls & defended),
        "tariffs": sum(1 for month in first_month.values() if month.get("rows")),
    }
    for _, shortfall in exact_shortfalls:
        shortfall.update(counts)


def build_plan(
    raw: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    analysis: Mapping[str, Any] | None = None,
    settings: Mapping[str, Any] | None = None,
    page_checks: Sequence[Mapping[str, Any]] | None = None,
    # Optional observed page evidence. No input keeps demo ``not_checked``
    # behavior. Once any dataset is supplied, SA-05 treats missing,
    # contradictory or incomplete observations as exclusions; it never infers
    # HTTP/indexability/redirect facts from the page-selection heuristics.
    *,
    run_id: str | None = None,
    produced_at: str | None = None,
    homepage_share_low: Decimal | float = DEFAULT_HOMEPAGE_SHARE_LOW,
    homepage_share_high: Decimal | float = DEFAULT_HOMEPAGE_SHARE_HIGH,
    max_pages: int | None = None,
    brand_name: str | None = None,
) -> dict[str, Any]:
    """Build plan.json for all four tariffs plus the six-month strategy."""

    (
        tariff_qty,
        merged_settings,
        homepage_url,
        keywords,
        priority_urls,
        brand,
        existing_anchors,
        checks_supplied,
        diagnostics,
        pages,
        mix,
        share,
        stamp,
        rid,
        visibility,
    ) = _assemble_plan_inputs(
        raw,
        tariffs,
        analysis,
        settings,
        page_checks,
        run_id=run_id,
        produced_at=produced_at,
        homepage_share_low=homepage_share_low,
        homepage_share_high=homepage_share_high,
        max_pages=max_pages,
        brand_name=brand_name,
    )
    articles_withheld = _require_article_basis(tariffs, tariff_qty, pages, existing_anchors)
    first_month, exact_shortfalls = _allocate_first_month(
        tariff_qty=tariff_qty,
        pages=pages,
        mix=mix,
        homepage_url=homepage_url,
        share=share,
        brand=brand,
        existing_anchors=existing_anchors,
        visibility=visibility,
        checks_supplied=checks_supplied,
        merged_settings=merged_settings,
        priority_urls=priority_urls,
        stamp=stamp,
    )
    document = _assemble_plan_document(
        homepage_url=homepage_url,
        pages=pages,
        tariff_qty=tariff_qty,
        keywords=keywords,
        visibility=visibility,
        checks_supplied=checks_supplied,
        priority_urls=priority_urls,
        exact_shortfalls=exact_shortfalls,
        first_month=first_month,
        merged_settings=merged_settings,
        max_pages=max_pages,
        rid=rid,
        stamp=stamp,
        diagnostics=diagnostics,
        analysis=analysis,
    )
    if articles_withheld:
        document["strategy"]["final_comment"] += _ARTICLES_WITHHELD_TEXT
    return document


@dataclass(frozen=True)
class _PlanPageSelection:
    """The selected plan pages and the raw evidence the selection read."""

    homepage_url: str | None
    domain: str | None
    keywords: list[KeywordHit]
    priority_urls: list[Any]
    existing_anchors: set[str]
    checks_supplied: bool
    pages: list[SelectedPage]


def _select_plan_page_set(
    raw: Mapping[str, Any],
    merged_settings: Mapping[str, Any],
    page_checks: Sequence[Mapping[str, Any]] | None,
    *,
    max_pages: int | None,
) -> _PlanPageSelection:
    """The one page selection shared by build_plan and article_query_available."""
    max_pages_used = _resolve_max_pages(merged_settings, max_pages)
    homepage_url, domain = _homepage_and_domain(raw, merged_settings)
    keywords = _extract_keywords(raw)
    structure_urls = _extract_structure_urls(raw)
    priority_urls = list(merged_settings.get("priority_pages") or [])
    # Operational PageChecker output is already reconciled one-row-per-URL, but
    # the stable build_plan() API also accepts arbitrary injected rows. Reduce
    # those rows to order-independent evidence before the historical index is
    # built so a later duplicate can never overwrite an earlier contradiction.
    checks_index, checks_supplied = _index_checks(reconcile_supplied_page_checks(page_checks))
    pages: list[SelectedPage] = []
    if keywords or structure_urls or priority_urls:
        # _select_pages owns both eligibility and max_pages truncation. When
        # checks are supplied it excludes invalid evidence before truncation so
        # lower-ranked valid candidates can backfill rejected high-ranked ones.
        pages = _select_pages(
            keywords=keywords,
            homepage_url=homepage_url,
            priority_urls=priority_urls,
            structure_urls=structure_urls,
            max_pages=max_pages_used,
            checks_index=checks_index,
            checks_supplied=checks_supplied,
        )
    return _PlanPageSelection(
        homepage_url=homepage_url,
        domain=domain,
        keywords=keywords,
        priority_urls=priority_urls,
        existing_anchors=_extract_existing_anchors(raw),
        checks_supplied=checks_supplied,
        pages=pages,
    )


def article_query_available(
    raw: Mapping[str, Any],
    settings: Mapping[str, Any] | None = None,
    page_checks: Sequence[Mapping[str, Any]] | None = None,
    *,
    max_pages: int | None = None,
) -> bool:
    """Whether the plan's own selected pages offer an eligible article anchor.

    Tariffs run before the plan, so the pipeline asks this before baskets are
    assembled (owner decision 2026-10-16: no eligible query, no purchased
    articles). It runs the plan's own page selection and the predicate that
    _build_month enforces. The tariffs document is not merged in: it does not
    exist yet, and its settings echo carries no key the selection reads
    (priority_pages, max_pages_in_plan or the homepage identity). The
    geography requirement of _merge_settings is not repeated either: the
    selection does not read it and build_plan still enforces it. build_plan
    re-evaluates the predicate and refuses a tariffs basis that disagrees.
    """
    merged: dict[str, Any] = {}
    for blob in (raw.get("settings"), settings):
        if isinstance(blob, Mapping):
            merged = _deep_merge(merged, dict(blob))
    selection = _select_plan_page_set(raw, merged, page_checks, max_pages=max_pages)
    return any_article_anchor(selection.pages, selection.existing_anchors)


def _require_article_basis(
    tariffs: Mapping[str, Any],
    tariff_qty: Mapping[str, Mapping[str, int]],
    pages: Sequence[SelectedPage],
    existing_anchors: set[str],
) -> bool:
    """True when the tariffs withheld articles and this plan's pages agree.

    Tariffs that kept articles meet the unchanged month refusal instead. A
    withholding record whose plan pages do offer an eligible query, or that
    still carries article units, was computed on another basis: never plan it.
    """
    if "articles" not in withheld_purchase_types(tariffs):
        return False
    if any(int(qty.get("articles", 0) or 0) > 0 for qty in tariff_qty.values()):
        raise _ArticlePlanError(
            "tariffs record withheld articles but still allocate article units; "
            "the tariffs document is inconsistent"
        )
    if any_article_anchor(pages, existing_anchors):
        raise _ArticlePlanError(
            "tariffs withheld articles for want of an eligible own-page measured query, "
            "but the selected plan pages have one; the tariffs basis is stale or "
            "inconsistent with the plan inputs. Tariff-time page selection uses "
            "request-supplied page checks only, so live page checks can differ: "
            "supply the page checks with the request, or recompute tariffs with them"
        )
    return True


def _assemble_plan_inputs(
    raw: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    analysis: Mapping[str, Any] | None,
    settings: Mapping[str, Any] | None,
    page_checks: Sequence[Mapping[str, Any]] | None,
    *,
    run_id: str | None,
    produced_at: str | None,
    homepage_share_low: Decimal | float,
    homepage_share_high: Decimal | float,
    max_pages: int | None,
    brand_name: str | None,
) -> tuple[
    dict[str, dict[str, int]],
    dict[str, Any],
    str | None,
    list[KeywordHit],
    list[Any],
    str,
    set[str],
    bool,
    list[dict[str, Any]],
    list[SelectedPage],
    AnchorMix,
    Decimal,
    str,
    str,
    bool,
]:
    tariff_qty = _extract_tariff_quantities(tariffs)
    merged_settings = _merge_settings(raw, tariffs, settings)
    selection = _select_plan_page_set(raw, merged_settings, page_checks, max_pages=max_pages)
    homepage_url = selection.homepage_url
    keywords = selection.keywords
    priority_urls = selection.priority_urls
    existing_anchors = selection.existing_anchors
    checks_supplied = selection.checks_supplied
    pages = selection.pages
    backlinks = _extract_backlinks(raw, analysis)
    brand = brand_name or _brand_from_host(
        selection.domain or _host_of(homepage_url) or "site"
    )
    diagnostics: list[dict[str, Any]] = []

    if not checks_supplied:
        diagnostics.append(
            {
                "code": DiagnosticCode.API_PARTIAL_DATA.value,
                "detail": _CHECKS_MISSING,
            }
        )

    if not pages:
        diagnostics.append(
            {
                "code": DiagnosticCode.API_PARTIAL_DATA.value,
                "detail": _GAP_NO_PAGES,
            }
        )

    mix = normalise_anchor_mix()
    if mix.adjusted:
        diagnostics.append(
            {
                "code": DiagnosticCode.ANCHOR_MIX_ADJUSTED.value,
                "detail": "Анкор-микс упёрт в границу диапазона.",
            }
        )

    share = homepage_share(
        backlinks,
        low=homepage_share_low,
        high=homepage_share_high,
    )
    stamp = produced_at or _now_stamp()
    rid = run_id or _as_str(raw.get("run_id")) or _as_str(tariffs.get("run_id")) or "plan"
    visibility = bool(keywords)

    return (
        tariff_qty,
        merged_settings,
        homepage_url,
        keywords,
        priority_urls,
        brand,
        existing_anchors,
        checks_supplied,
        diagnostics,
        pages,
        mix,
        share,
        stamp,
        rid,
        visibility,
    )


def _allocate_first_month(
    *,
    tariff_qty: dict[str, dict[str, int]],
    pages: list[SelectedPage],
    mix: AnchorMix,
    homepage_url: str | None,
    share: Decimal,
    brand: str,
    existing_anchors: set[str],
    visibility: bool,
    checks_supplied: bool,
    merged_settings: Mapping[str, Any],
    priority_urls: list[Any],
    stamp: str,
) -> tuple[dict[str, Any], list[tuple[str, dict[str, Any]]]]:
    first_month: dict[str, Any] = {}
    worded_urls = {
        page.url for page in pages if exact_base(page.url, page, existing_anchors) is not None
    }
    exact_shortfalls: list[tuple[str, dict[str, Any]]] = []
    for tariff_id in tariff_qty:
        month = _build_month(
            quantities=tariff_qty[tariff_id],
            pages=pages,
            mix=mix,
            homepage_url=homepage_url,
            homepage_ratio=share,
            brand=brand,
            existing_anchors=existing_anchors,
            visibility=visibility,
            checks_supplied=checks_supplied,
            language_code=_as_str((merged_settings.get("geography") or {}).get("language_code")),
            required_urls=priority_urls,
            # Checked client pages have already passed the observed-evidence
            # predicate inside _select_pages. The historical fallback remains
            # for demo/no-check mode only; it cannot authorize a checked page.
            fallback_checked_at=stamp,
        )
        month.pop("_mix_realisation_adjusted", None)
        first_month[tariff_id] = month
        # A homepage with wording competes for exact anchors like any page; one
        # without it is named and anchored by brand and URL, so it is left out.
        shortfall = exact_band_shortfall(
            month, worded_urls, home=None if homepage_url in worded_urls else homepage_url,
            defended=_defended_urls(pages, existing_anchors),
        )
        if shortfall is not None:
            exact_shortfalls.append((tariff_id, shortfall))
    _annotate_shortfalls(
        exact_shortfalls, first_month, pages, existing_anchors,
        worded_urls=worded_urls, homepage_url=homepage_url,
    )

    return first_month, exact_shortfalls


def _assemble_plan_document(
    *,
    homepage_url: str | None,
    pages: list[SelectedPage],
    tariff_qty: dict[str, dict[str, int]],
    keywords: list[KeywordHit],
    visibility: bool,
    checks_supplied: bool,
    priority_urls: list[Any],
    exact_shortfalls: list[tuple[str, dict[str, Any]]],
    first_month: dict[str, Any],
    merged_settings: Mapping[str, Any],
    max_pages: int | None,
    rid: str,
    stamp: str,
    diagnostics: list[dict[str, Any]],
    analysis: Mapping[str, Any] | None,
) -> dict[str, Any]:
    # _build_strategy historically seeds the homepage independently from the
    # selected page pool. After SA-05 exclusions, pass that seed only when the
    # homepage itself survived validation; otherwise an excluded homepage could
    # re-enter later strategy months through a second path.
    strategy_homepage_url = (
        homepage_url if any(page.role == "homepage" for page in pages) else None
    )
    # Later strategy focus windows use the smallest positive tariff volume.
    # Month 1 separately includes every actual allocation URL across tariffs.
    # Ordering follows the operator priority list.
    monthly_links = min(
        (total for total in (sum(qty.values()) for qty in tariff_qty.values()) if total > 0),
        default=0,
    )
    strategy = _build_strategy(
        pages=pages,
        keywords=keywords,
        homepage_url=strategy_homepage_url,
        visibility=visibility,
        checks_supplied=checks_supplied,
        priority_urls=priority_urls,
        monthly_links=monthly_links,
        exact_shortfalls=exact_shortfalls,
        # Active-band departures, per tariff; strict article quantities are preserved.
        band_overflows=[
            (tariff_id, overflow)
            for tariff_id, month in first_month.items()
            if (overflow := band_overflow(month))
        ],
        # Month 1 lists the complete union of actual placement URLs. Include
        # empty tariff sets so an empty allocation is not mistaken for an
        # absent first-month input by the strategy builder.
        first_month_urls=[
            {str(row["url"]) for row in month.get("rows") or () if row.get("url")}
            for month in first_month.values()
        ],
    )

    settings_out = _settings_snapshot(
        merged_settings,
        max_pages=max_pages,
        client_homepage_url=homepage_url,
    )
    document: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "run_id": rid,
        "produced_at": stamp,
        "settings": settings_out,
        "signals": {
            "homepage_ur_below_competitors": _homepage_ur_below_competitors(analysis),
        },
        "first_month": first_month,
        "strategy": strategy,
    }
    if diagnostics:
        document["diagnostics"] = _unique_diagnostics(diagnostics)
    return document
