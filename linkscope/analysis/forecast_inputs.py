"""Derive forecast inputs from analysis without choosing forecast methodology.

Missing evidence, zero-mean failures and diagnostic ordering are intentional."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from linkscope.analysis.diagnostics import (
    _diag,
)
from linkscope.analysis.models import (
    ZeroCompetitorMeanError,
    _metric_value,
    _mv,
)
from linkscope.analysis.subjects import _SubjectIn
from linkscope.pipeline.status import DiagnosticCode


def _partition_competitor_metric(
    competitors: Sequence[_SubjectIn], attr: str
) -> tuple[list[float], list[str]]:
    """Split competitors into `attr` float values present and domains missing it."""
    values: list[float] = []
    excluded: list[str] = []
    for comp in competitors:
        value = getattr(comp, attr)
        if value is None:
            excluded.append(comp.domain)
        else:
            values.append(float(value))
    return values, excluded


def _forecast_age_block(
    client: _SubjectIn, competitors: Sequence[_SubjectIn]
) -> tuple[dict[str, Any], list[str], dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """Compute the age-difference schema fields and their diagnostics."""
    diags: list[dict[str, Any]] = []
    client_age = client.domain_age_years
    competitor_ages, age_excluded = _partition_competitor_metric(competitors, "domain_age_years")
    if client_age is None:
        age_excluded.append(client.domain)
        age_diff = _mv(None, DiagnosticCode.MISSING_DOMAIN_AGE.value)
        avg_age = _mv(None, DiagnosticCode.MISSING_DOMAIN_AGE.value)
        client_age_mv = _mv(None, DiagnosticCode.MISSING_DOMAIN_AGE.value)
        diags.append(
            _diag(
                DiagnosticCode.MISSING_DOMAIN_AGE,
                subjects=age_excluded,
                detail="age missing; excluded from the mean, zero is not substituted (TZ 3.6)",
            )
        )
    elif not competitor_ages:
        age_diff = _mv(None, DiagnosticCode.MISSING_DOMAIN_AGE.value)
        avg_age = _mv(None, DiagnosticCode.MISSING_DOMAIN_AGE.value)
        client_age_mv = _mv(float(client_age))
        diags.append(
            _diag(
                DiagnosticCode.MISSING_DOMAIN_AGE,
                subjects=age_excluded,
                detail="no competitor age left to average",
            )
        )
    else:
        mean_age = sum(competitor_ages) / len(competitor_ages)
        age_diff = _mv(max(0.0, mean_age - float(client_age)))
        avg_age = _mv(mean_age)
        client_age_mv = _mv(float(client_age))
        if age_excluded:
            diags.append(
                _diag(
                    DiagnosticCode.MISSING_DOMAIN_AGE,
                    subjects=age_excluded,
                    detail="excluded from age mean",
                )
            )
    return age_diff, age_excluded, avg_age, client_age_mv, diags


def _forecast_pages_block(
    client: _SubjectIn, competitors: Sequence[_SubjectIn]
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """Compute the indexed-pages schema fields and their diagnostics."""
    diags: list[dict[str, Any]] = []
    client_pages = client.indexed_pages
    competitor_pages, page_excluded = _partition_competitor_metric(competitors, "indexed_pages")
    if client_pages is None or not competitor_pages:
        assortment = _mv(None, DiagnosticCode.MISSING_INDEXED_PAGES.value)
        avg_pages = (
            _mv(None, DiagnosticCode.MISSING_INDEXED_PAGES.value)
            if not competitor_pages
            else _mv(sum(competitor_pages) / len(competitor_pages))
        )
        client_pages_mv = (
            _mv(None, DiagnosticCode.MISSING_INDEXED_PAGES.value)
            if client_pages is None
            else _mv(float(client_pages))
        )
        subjects = list(page_excluded)
        if client_pages is None:
            subjects.append(client.domain)
        diags.append(
            _diag(
                DiagnosticCode.MISSING_INDEXED_PAGES,
                subjects=subjects,
                detail="K_assortment will be 1 in module 5 (TZ 3.6)",
            )
        )
    else:
        mean_pages = sum(competitor_pages) / len(competitor_pages)
        if mean_pages == 0:
            raise ZeroCompetitorMeanError("indexed_pages", 0.0)
        assortment = _mv(float(client_pages) / mean_pages)
        avg_pages = _mv(mean_pages)
        client_pages_mv = _mv(float(client_pages))
        if page_excluded:
            diags.append(
                _diag(
                    DiagnosticCode.MISSING_INDEXED_PAGES,
                    subjects=page_excluded,
                    detail="excluded from indexed-page mean",
                )
            )
    return assortment, avg_pages, client_pages_mv, diags


def _forecast_link_mass_block(
    client: _SubjectIn,
    per_domain: Mapping[str, Mapping[str, Any]],
    averages: Mapping[str, Any],
    basis: str,
) -> tuple[dict[str, Any], float | None, float | None]:
    """Compute the link-mass ratio schema field from the referring-domain averages."""
    rd_avg = averages.get("referring_domains") or {}
    ns_avg = averages.get("referring_domains_non_spam") or {}
    client_rd = _metric_value(per_domain[client.domain]["referring_domains"])
    client_ns = _metric_value(per_domain[client.domain]["referring_domains_non_spam"])

    ratio_rd = None
    if rd_avg.get("available") and client_rd is not None:
        mean_rd = float(rd_avg["value"])
        if mean_rd == 0:
            raise ZeroCompetitorMeanError("referring_domains", 0.0)
        ratio_rd = client_rd / mean_rd
    ratio_ns = None
    if ns_avg.get("available") and client_ns is not None:
        mean_ns = float(ns_avg["value"])
        if mean_ns == 0:
            if basis == "referring_domains_non_spam":
                raise ZeroCompetitorMeanError("referring_domains_non_spam", 0.0)
        else:
            ratio_ns = client_ns / mean_ns

    chosen = ratio_rd if basis == "referring_domains" else ratio_ns
    if chosen is None:
        link_mass = _mv(None, DiagnosticCode.NOT_AVAILABLE.value)
    else:
        link_mass = _mv(chosen)
    return link_mass, ratio_rd, ratio_ns


def _forecast_inputs(
    client: _SubjectIn,
    competitors: Sequence[_SubjectIn],
    per_domain: Mapping[str, Mapping[str, Any]],
    averages: Mapping[str, Any],
    *,
    basis: str,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    diags: list[dict[str, Any]] = []

    age_diff, age_excluded, avg_age, client_age_mv, age_diags = _forecast_age_block(
        client, competitors
    )
    diags.extend(age_diags)

    assortment, avg_pages, client_pages_mv, pages_diags = _forecast_pages_block(client, competitors)
    diags.extend(pages_diags)

    link_mass, ratio_rd, ratio_ns = _forecast_link_mass_block(client, per_domain, averages, basis)

    traffic_avg = averages.get("url_traffic") or {}
    client_traffic = per_domain[client.domain]["url_traffic"]

    schema = {
        "age_difference_years": age_diff,
        "age_excluded_subjects": age_excluded,
        "assortment_ratio": assortment,
        "link_mass_ratio": link_mass,
        "link_mass_basis": basis,
        "average_competitor_organic_traffic": traffic_avg,
        "client_organic_traffic": client_traffic,
        "average_competitor_age_years": avg_age,
        "client_age_years": client_age_mv,
        "average_competitor_indexed_pages": avg_pages,
        "client_indexed_pages": client_pages_mv,
    }
    fixture = {
        "age_difference_years": age_diff.get("value") if age_diff.get("available") else None,
        "assortment_ratio": assortment.get("value") if assortment.get("available") else None,
        "link_mass_ratio_referring_domains": ratio_rd,
        "link_mass_ratio_non_spam": ratio_ns,
    }
    return schema, fixture, diags
