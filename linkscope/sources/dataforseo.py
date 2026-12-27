# -*- coding: utf-8 -*-
"""DataForSEO fallback stub. Same MetricSource, no live URLs.

Hybrid DataForSEO+Ahrefs collection is an optional experimental adapter.
This module exists so a second source can be added without rewriting
callers. Methods raise until that work is scheduled.
"""

from __future__ import annotations

from datetime import date
from typing import Sequence

from linkscope.budget.units import PreflightResult
from linkscope.sources.base import (
    AnchorRow,
    BacklinkStatsPair,
    ClassificationBacklink,
    DofollowSample,
    DomainRating,
    HomepageUrlRating,
    LimitsAndUsage,
    MetricSource,
    OrganicCompetitor,
    OrganicKeyword,
    OrganicMetrics,
    ReferringDomain,
    TopPage,
)

# What remains to write if fallback is switched on.
REMAINING_WORK: tuple[str, ...] = (
    "Read DATAFORSEO_LOGIN and DATAFORSEO_PASSWORD from the environment only; fail if absent.",
    "Implement backlinks summary, referring domains, anchors and domain-rank metric sets.",
    "Map vendor fields onto DomainRating, BacklinkStatsPair, OrganicMetrics, DofollowSample.",
    "Paginate donor dumps at 1000 rows/request; never assume N=3, scale to N+1 domains, N in 3..6.",
    "Timeouts 25s, 2 retries, pauses 2 then 5, report budget 90s (TZ table 12.2).",
    "Cost ledger: $0.024/request + $0.000036/row; no Ahrefs unit model.",
    "Acceptance gate vs Ahrefs: donor overlap, field completeness, freshness, type-share delta (TZ 4.3).",
    "Use this source when Ahrefs preflight refuses and the operator has switched fallback on.",
    "Do not call live DataForSEO URLs from tests or from this stub.",
)


class DataForSEOSource(MetricSource):
    """Same interface as AhrefsSource. Not implemented in MVP.

    Remaining work if fallback is switched on:

    - Read DATAFORSEO_LOGIN and DATAFORSEO_PASSWORD from the environment only; fail if absent.
    - Implement backlinks summary, referring domains, anchors and domain-rank metric sets.
    - Map vendor fields onto DomainRating, BacklinkStatsPair, OrganicMetrics, DofollowSample.
    - Paginate donor dumps at 1000 rows/request; never assume N=3, scale to N+1 domains, N in 3..6.
    - Timeouts 25s, 2 retries, pauses 2 then 5, report budget 90s (TZ table 12.2).
    - Cost ledger: $0.024/request + $0.000036/row; no Ahrefs unit model.
    - Acceptance gate vs Ahrefs: donor overlap, field completeness, freshness, type-share delta (TZ 4.3).
    - Use this source when Ahrefs preflight refuses and the operator has switched fallback on.
    - Do not call live DataForSEO URLs from tests or from this stub.
    """

    REMAINING_WORK = REMAINING_WORK

    def __init__(self) -> None:
        return None

    def domain_rating(
        self, target: str, *, on: date | str | None = None
    ) -> DomainRating:
        raise NotImplementedError(self._todo())

    def backlink_stats(
        self,
        target: str,
        *,
        today: date | str | None = None,
        year_ago: date | str | None = None,
    ) -> BacklinkStatsPair:
        raise NotImplementedError(self._todo())

    def organic_metrics(
        self, target: str, *, on: date | str | None = None
    ) -> OrganicMetrics:
        raise NotImplementedError(self._todo())

    def homepage_url_rating(
        self, target: str, *, on: date | str | None = None
    ) -> HomepageUrlRating:
        raise NotImplementedError(self._todo())

    def dofollow_sample(
        self, target: str, *, limit: int | None = None
    ) -> DofollowSample:
        raise NotImplementedError(self._todo())

    def organic_keywords(
        self,
        target: str,
        *,
        country: str,
        on: date | str | None = None,
        limit: int | None = None,
    ) -> tuple[OrganicKeyword, ...]:
        raise NotImplementedError(self._todo())

    def organic_competitors(
        self,
        target: str,
        *,
        country: str,
        on: date | str | None = None,
        limit: int | None = None,
    ) -> tuple[OrganicCompetitor, ...]:
        raise NotImplementedError(self._todo())

    def top_pages(
        self,
        target: str,
        *,
        on: date | str | None = None,
        limit: int | None = None,
    ) -> tuple[TopPage, ...]:
        raise NotImplementedError(self._todo())

    def referring_domains(
        self,
        target: str,
        *,
        on: date | str | None = None,
        limit: int | None = None,
    ) -> tuple[ReferringDomain, ...]:
        raise NotImplementedError(self._todo())

    def anchors(
        self,
        target: str,
        *,
        on: date | str | None = None,
        limit: int | None = None,
    ) -> tuple[AnchorRow, ...]:
        raise NotImplementedError(self._todo())

    def limits_and_usage(self) -> LimitsAndUsage:
        raise NotImplementedError(self._todo())

    def classification_backlinks(
        self,
        target: str,
        *,
        fields: Sequence[str] | None = None,
        limit: int | None = None,
    ) -> tuple[ClassificationBacklink, ...]:
        raise NotImplementedError(self._todo())

    def preflight(
        self,
        n_competitors: int,
        *,
        today: date | None = None,
        dept_daily_use: float = 0,
        reserve: str = "model",
    ) -> PreflightResult:
        raise NotImplementedError(self._todo())

    @staticmethod
    def _todo() -> str:
        listed = " ".join(f"{i}. {item}" for i, item in enumerate(REMAINING_WORK, 1))
        return "DataForSEO fallback is not implemented. Remaining work: " + listed
