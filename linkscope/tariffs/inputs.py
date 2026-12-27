"""Read tariff volume subjects and metrics from supported analysis dialects."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping

from linkscope.tariffs.constants import (
    GROWTH_KEYS_ALL,
    GROWTH_KEYS_NON_SPAM,
    G_BASIS_ALL,
    G_BASIS_AUTO,
    G_BASIS_NON_SPAM,
    MONTHS,
    RD_KEYS_ALL,
    RD_KEYS_NON_SPAM,
)
from linkscope.tariffs.models import Diagnostic, TariffsInputError
from linkscope.tariffs.support import first_metric


@dataclass(frozen=True)
class Subjects:
    client_domain: str
    client_metrics: Mapping[str, Any]
    competitors: tuple[tuple[str, Mapping[str, Any]], ...]


def _client_subject(client_field: Any, metrics_blob: Any) -> tuple[str, Any]:
    if isinstance(client_field, str):
        if not isinstance(metrics_blob, Mapping) or client_field not in metrics_blob:
            raise TariffsInputError(f"metrics for client {client_field!r} are missing")
        return client_field, metrics_blob[client_field]
    if not isinstance(client_field, Mapping):
        raise TariffsInputError("analysis.client is required")

    client_domain = str(client_field.get("domain") or "")
    if not client_domain:
        raise TariffsInputError("client.domain is required")
    client_metrics = client_field.get("metrics")
    if not isinstance(client_metrics, Mapping):
        raise TariffsInputError("client.metrics is required")
    return client_domain, client_metrics


def _competitor_subject(item: Any, metrics_blob: Any) -> tuple[str, Any]:
    if isinstance(item, str):
        if not isinstance(metrics_blob, Mapping) or item not in metrics_blob:
            raise TariffsInputError(f"metrics for competitor {item!r} are missing")
        return item, metrics_blob[item]
    if not isinstance(item, Mapping):
        raise TariffsInputError(f"competitor entry is not a mapping: {item!r}")

    # The anomaly flag is information, not a strike-out from T/G.
    domain = str(item.get("domain") or "")
    if not domain:
        raise TariffsInputError("competitor.domain is required")
    item_metrics = item.get("metrics")
    if isinstance(item_metrics, Mapping):
        return domain, item_metrics
    if isinstance(metrics_blob, Mapping) and domain in metrics_blob:
        return domain, metrics_blob[domain]
    raise TariffsInputError(f"metrics for competitor {domain!r} are missing")


def subjects(analysis: Mapping[str, Any]) -> Subjects:
    metrics_blob = analysis.get("metrics")
    client_domain, client_metrics = _client_subject(
        analysis.get("client"), metrics_blob
    )

    raw_competitors = analysis.get("competitors")
    if not isinstance(raw_competitors, list) or not raw_competitors:
        raise TariffsInputError("analysis.competitors must be a non-empty list")
    competitors = tuple(
        _competitor_subject(item, metrics_blob) for item in raw_competitors
    )
    return Subjects(
        client_domain=client_domain,
        client_metrics=client_metrics,
        competitors=competitors,
    )


def resolve_g_basis(subjects_value: Subjects, requested: str) -> tuple[str, Diagnostic | None]:
    key = requested.strip().lower()
    aliases = {
        "auto": G_BASIS_AUTO,
        G_BASIS_AUTO: G_BASIS_AUTO,
        G_BASIS_NON_SPAM: G_BASIS_NON_SPAM,
        "non_spam": G_BASIS_NON_SPAM,
        "non-spam": G_BASIS_NON_SPAM,
        "ns": G_BASIS_NON_SPAM,
    }
    if key in {G_BASIS_ALL, "all"}:
        raise TariffsInputError(
            "G must use non-spam referring domains"
        )
    basis = aliases.get(key)
    if basis is None:
        raise TariffsInputError(f"unknown g_basis {requested!r}")

    have_ns = has_metric(subjects_value.client_metrics, RD_KEYS_NON_SPAM) and any(
        has_metric(metrics, RD_KEYS_NON_SPAM) for _d, metrics in subjects_value.competitors
    )
    if basis == G_BASIS_AUTO:
        basis = G_BASIS_NON_SPAM
    if basis == G_BASIS_NON_SPAM and not have_ns:
        raise TariffsInputError(
            "non-spam G is unavailable; all-referring-domains fallback is disabled",
            code="API_PARTIAL_DATA",
        )
    return basis, None


def rd_keys(basis: str) -> tuple[str, ...]:
    if basis == G_BASIS_NON_SPAM:
        return RD_KEYS_NON_SPAM
    return RD_KEYS_ALL


def growth_keys(basis: str) -> tuple[str, ...]:
    # T on the same basis as G. Otherwise T_max and the cap live in different units.
    if basis == G_BASIS_NON_SPAM:
        return GROWTH_KEYS_NON_SPAM
    return GROWTH_KEYS_ALL


@dataclass(frozen=True)
class _GrowthEvidence:
    """One basis decoded once, retaining rows separately from domain identity.

    Statistical rows include duplicate domains. The ordered domain projection
    retains missing values too, so a later missing duplicate still replaces an
    earlier pace when the historical last-value-wins map is requested.
    """

    basis: str
    paces: tuple[Decimal, ...]
    domain_paces: tuple[tuple[str, Decimal | None], ...]


def _growth_evidence(subjects_value: Subjects, basis: str) -> _GrowthEvidence:
    keys = growth_keys(basis)
    paces: list[Decimal] = []
    rows: list[tuple[str, Decimal | None]] = []
    for domain, metrics in subjects_value.competitors:
        growth = first_metric(metrics, keys)
        pace = None if growth is None else growth / MONTHS
        rows.append((domain, pace))
        if pace is not None:
            paces.append(pace)
    return _GrowthEvidence(basis=basis, paces=tuple(paces), domain_paces=tuple(rows))


def paces_map(subjects_value: Subjects, basis: str) -> dict[str, Decimal | None]:
    return dict(_growth_evidence(subjects_value, basis).domain_paces)


def has_metric(metrics: Mapping[str, Any], keys: tuple[str, ...]) -> bool:
    return first_metric(metrics, keys) is not None


def min_only_analysis(
    *,
    n_competitors: int = 3,
    client_rd: int = 400,
    competitor_rd: int = 200,
    growth: int = 0,
    non_spam: bool = True,
) -> dict[str, Any]:
    """Synthetic input: G <= 0 and T_med <= 0, the fork collapses to the geo floor."""
    if n_competitors < 1:
        raise ValueError("n_competitors must be >= 1")
    client = "client.example"
    competitors = [f"comp{i}.example" for i in range(n_competitors)]
    metrics: dict[str, dict[str, Any]] = {
        client: {
            "referring_domains": client_rd,
            "referring_domains_non_spam": client_rd if non_spam else None,
            "referring_domains_growth": 0,
            "referring_domains_growth_non_spam": 0 if non_spam else None,
        }
    }
    for domain in competitors:
        metrics[domain] = {
            "referring_domains": competitor_rd,
            "referring_domains_non_spam": competitor_rd if non_spam else None,
            "referring_domains_growth": growth,
            "referring_domains_growth_non_spam": growth if non_spam else None,
        }
    return {
        "client": client,
        "competitors": competitors,
        "competitor_count": n_competitors,
        "metrics": metrics,
    }
