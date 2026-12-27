# -*- coding: utf-8 -*-
"""Plan dataclasses."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from linkscope.plan.constants import ANCHOR_CLASSES


@dataclass(frozen=True)
class AnchorMix:
    shares: dict[str, Decimal]
    percent: dict[str, Decimal]
    adjusted: bool

    def as_unit_interval(self) -> dict[str, float]:
        return {key: float(self.shares[key]) for key in ANCHOR_CLASSES}


@dataclass(frozen=True)
class KeywordHit:
    keyword: str
    url: str
    position: int | None
    # None when the export gave no volume; 0 only when it said zero.
    volume: int | None


@dataclass
class PageCheck:
    url: str
    response_code: int | None = None
    indexable: bool | None = None
    has_redirect: bool | None = None
    redirect_target: str | None = None
    checked_at: str | None = None
    is_commercial: bool | None = None
    is_informational: bool | None = None
    page_gap: Decimal | None = None


@dataclass
class SelectedPage:
    url: str
    role: str
    score: Decimal
    keywords: list[KeywordHit] = field(default_factory=list)
    is_commercial: bool | None = None
    page_gap: Decimal | None = None
    check: PageCheck | None = None
