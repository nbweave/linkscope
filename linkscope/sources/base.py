# -*- coding: utf-8 -*-
"""Provider-agnostic metric sets (TZ 5.2 / 4.1). ABC: MetricSource.

Public: MetricSource + parse_* helpers + typed rows (DomainRating, ...)
  input:  vendor JSON or fixture dicts
  output: dataclasses collect/analysis already consume

Methods are named for the numbers analysis needs, not for vendor
endpoints. AhrefsSource, FixtureSource and a future DataForSEO fallback
implement the same ABC. limits_and_usage is free on Ahrefs.

Must not: open a network, read AHREFS_API_KEY, invent missing numbers
(age 0, traffic 0), or name methods after vendor paths.
"""

from __future__ import annotations

import math as _math
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Mapping, Sequence

from linkscope.budget.units import (
    MAX_COMPETITORS,
    MIN_COMPETITORS,
    PreflightResult,
)

# Ten fields of the deterministic layer, TZ appendix B / 3.2.
CLASSIFICATION_FIELDS: tuple[str, ...] = (
    "url_from",
    "root_name_source",
    "is_content",
    "link_type",
    "is_dofollow",
    "page_type_source",
    "page_category_source",
    "powered_by",
    "is_spam",
    "domain_rating_source",
)

YEAR_AGO_DAYS = 365
# Same shift as FakeTransport: older than this is the "год назад" slice.
HISTORY_SHIFT_DAYS = 180


class SourceError(Exception):
    """Any source-layer failure that is not a typed refusal."""


class SourceTimeout(SourceError, TimeoutError):
    """Call timed out or the Ahrefs wall-clock budget of TZ 12.2 ran out."""


class SourceResponseError(SourceError):
    """A successful response whose body lacks the documented shape.

    Raised where an empty result must stay distinguishable from a malformed
    one; collection then stops as incomplete instead of saving an empty list.
    """


class SourceHttpError(SourceError):
    """Vendor returned 4xx/5xx. Retry policy is the caller's."""

    def __init__(
        self,
        status_code: int,
        message: str = "",
        retry_after: float | None = None,
    ) -> None:
        self.status_code = status_code
        self.retry_after = retry_after
        text = message or f"HTTP {status_code}"
        super().__init__(f"source HTTP {status_code}: {text}")


class PreflightRefused(SourceError):
    """Section 4.4: remaining balance cannot cover a whole report."""

    def __init__(self, result: PreflightResult) -> None:
        self.result = result
        super().__init__(
            f"report refused ({result.reason}): needed {result.needed}, "
            f"remaining_after_dept {result.remaining_after_dept}"
        )


class MissingApiKeyError(RuntimeError):
    """AHREFS_API_KEY is unset and no constructor override was given."""

    def __init__(self) -> None:
        super().__init__("AHREFS_API_KEY is not set")


@dataclass(frozen=True, slots=True)
class DomainRating:
    target: str
    on: date
    domain_rating: float | None
    ahrefs_rank: int | None = None
    partial: bool = False


@dataclass(frozen=True, slots=True)
class BacklinkStats:
    target: str
    on: date
    live: int | None
    live_refdomains: int | None
    all_time: int | None = None
    all_time_refdomains: int | None = None
    partial: bool = False


@dataclass(frozen=True, slots=True)
class BacklinkStatsPair:
    """Today and year-ago backlink stats (TZ 5.2 rows 9-10)."""

    today: BacklinkStats
    year_ago: BacklinkStats

    @property
    def links_growth(self) -> int | None:
        if self.today.live is None or self.year_ago.live is None:
            return None
        return self.today.live - self.year_ago.live

    @property
    def domains_growth(self) -> int | None:
        if (
            self.today.live_refdomains is None
            or self.year_ago.live_refdomains is None
        ):
            return None
        return self.today.live_refdomains - self.year_ago.live_refdomains


@dataclass(frozen=True, slots=True)
class OrganicMetrics:
    target: str
    on: date
    org_traffic: int | None
    org_keywords: int | None
    partial: bool = False


@dataclass(frozen=True, slots=True)
class HomepageUrlRating:
    target: str
    on: date
    url_rating: float | None
    source: str
    extra_history_call: bool
    url: str | None = None
    partial: bool = False


@dataclass(frozen=True, slots=True)
class DofollowSample:
    target: str
    dofollow: int
    nofollow: int
    total: int
    dofollow_share: float | None
    formatted: str
    partial: bool = False
    sampled: int = 0
    requested_limit: int | None = None


@dataclass(frozen=True, slots=True)
class ExactNonSpamRefdomains:
    """Explicit full-population non-spam counts, never a sampled estimate."""

    target: str
    current: int
    year_ago: int | None
    source: str
    basis: str = "exact_population"

    def __post_init__(self) -> None:
        if not normalize_host(self.target):
            raise ValueError("exact non-spam target is empty")
        if isinstance(self.current, bool) or not isinstance(self.current, int):
            raise ValueError("exact non-spam current must be an integer")
        if self.current < 0:
            raise ValueError("exact non-spam current must be non-negative")
        if self.year_ago is not None and (
            isinstance(self.year_ago, bool)
            or not isinstance(self.year_ago, int)
            or self.year_ago < 0
        ):
            raise ValueError("exact non-spam year_ago must be non-negative")
        if self.basis != "exact_population":
            raise ValueError("exact non-spam basis must be exact_population")
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("exact non-spam source is required")


# Selected organic-keywords columns; the Ahrefs request selects exactly these.
ORGANIC_KEYWORD_FIELDS: tuple[str, ...] = (
    "keyword",
    "best_position",
    "best_position_url",
    "volume",
    "sum_traffic",
    "is_branded",
)


@dataclass(frozen=True, slots=True)
class OrganicKeyword:
    keyword: str | None
    best_position: int | None = None
    best_position_url: str | None = None
    volume: int | None = None
    sum_traffic: int | None = None
    is_branded: bool | None = None
    # Selected fields the row did not carry at all, as opposed to explicit nulls.
    omitted: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class OrganicCompetitor:
    domain: str | None
    keywords_common: int | None = None
    domain_rating: float | None = None
    traffic: int | None = None


@dataclass(frozen=True, slots=True)
class TopPage:
    url: str | None
    ur: float | None = None
    sum_traffic: int | None = None
    keywords: int | None = None


@dataclass(frozen=True, slots=True)
class ReferringDomain:
    domain: str | None
    domain_rating: float | None = None
    is_spam: bool | None = None
    links_to_target: int | None = None
    traffic_domain: int | None = None


@dataclass(frozen=True, slots=True)
class AnchorRow:
    anchor: str | None
    links_to_target: int | None = None
    refdomains: int | None = None
    dofollow_links: int | None = None


@dataclass(frozen=True, slots=True)
class ClassificationBacklink:
    url_from: str | None = None
    root_name_source: str | None = None
    is_content: bool | None = None
    link_type: str | None = None
    is_dofollow: bool | None = None
    page_type_source: str | None = None
    page_category_source: str | None = None
    powered_by: tuple[str, ...] | None = None
    is_spam: bool | None = None
    domain_rating_source: float | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class LimitsAndUsage:
    subscription: str | None
    units_limit_workspace: int | None
    units_usage_workspace: int | None
    units_limit_api_key: int | None
    units_usage_api_key: int | None
    usage_reset_date: date | None
    remaining: int | None
    reset_day: int | None


class MetricSource(ABC):
    """Metric sets the rest of the pipeline reads. Not vendor endpoints."""

    @abstractmethod
    def domain_rating(
        self, target: str, *, on: date | str | None = None
    ) -> DomainRating:
        """TZ 5.2 row 5."""

    @abstractmethod
    def backlink_stats(
        self,
        target: str,
        *,
        today: date | str | None = None,
        year_ago: date | str | None = None,
    ) -> BacklinkStatsPair:
        """Live backlinks and refdomains, today and one year earlier."""

    @abstractmethod
    def organic_metrics(
        self, target: str, *, on: date | str | None = None
    ) -> OrganicMetrics:
        """TZ 5.2 rows 6-7: URL traffic and keyword count."""

    @abstractmethod
    def homepage_url_rating(
        self, target: str, *, on: date | str | None = None
    ) -> HomepageUrlRating:
        """TZ 5.2 row 4: URL Rating of the homepage."""

    @abstractmethod
    def dofollow_sample(
        self, target: str, *, limit: int | None = None
    ) -> DofollowSample:
        """TZ 5.2 row 8. Sample is plan-capped; it is not a full dump."""

    @abstractmethod
    def organic_keywords(
        self,
        target: str,
        *,
        country: str,
        on: date | str | None = None,
        limit: int | None = None,
    ) -> tuple[OrganicKeyword, ...]:
        """Client organic keywords."""

    @abstractmethod
    def organic_competitors(
        self,
        target: str,
        *,
        country: str,
        on: date | str | None = None,
        limit: int | None = None,
    ) -> tuple[OrganicCompetitor, ...]:
        """Candidate rivals. Caller picks N in 3..6; this list is longer."""

    @abstractmethod
    def top_pages(
        self,
        target: str,
        *,
        on: date | str | None = None,
        limit: int | None = None,
    ) -> tuple[TopPage, ...]:
        """Top pages by organic traffic (url, ur)."""

    @abstractmethod
    def referring_domains(
        self,
        target: str,
        *,
        on: date | str | None = None,
        limit: int | None = None,
    ) -> tuple[ReferringDomain, ...]:
        """Donor list. Non-spam is computed later (TZ 5.2 row 3)."""

    @abstractmethod
    def anchors(
        self,
        target: str,
        *,
        on: date | str | None = None,
        limit: int | None = None,
    ) -> tuple[AnchorRow, ...]:
        """Anchor distribution (TZ 4.1)."""

    @abstractmethod
    def limits_and_usage(self) -> LimitsAndUsage:
        """Workspace unit balance. Free on Ahrefs."""

    @abstractmethod
    def classification_backlinks(
        self,
        target: str,
        *,
        fields: Sequence[str] | None = None,
        limit: int | None = None,
    ) -> tuple[ClassificationBacklink, ...]:
        """Hook for one-backlink-per-donor classification rows."""

    def exact_non_spam_refdomains(
        self,
        target: str,
        *,
        today: date | str | None = None,
        year_ago: date | str | None = None,
    ) -> ExactNonSpamRefdomains | None:
        """Return an explicitly sourced full-population count when available.

        Live implementations are unavailable by default and inherit ``None``.
        One may provide an exact population only under an explicit,
        manifest-bound per-run row budget and complete provider evidence that
        proves the enumeration was exhaustive; anything less returns ``None``
        rather than a partial figure. Implementations must not estimate this
        value from a backlink or donor sample, and non-spam and depth-cap policies are unchanged
        by the existence of such a path.
        """
        del target, today, year_ago
        return None

    @abstractmethod
    def preflight(
        self,
        n_competitors: int,
        *,
        today: date | None = None,
        dept_daily_use: float = 0,
        reserve: str = "model",
    ) -> PreflightResult:
        """May a whole report start (TZ 4.4). Raises PreflightRefused if not."""


def require_competitor_count(n_competitors: int) -> int:
    """N is 3..6. The floor 3 is a bound, not a hard-coded report size."""
    if not isinstance(n_competitors, int) or isinstance(n_competitors, bool):
        raise ValueError(
            f"n_competitors must be an int in "
            f"{MIN_COMPETITORS}..{MAX_COMPETITORS}, got {n_competitors!r}"
        )
    if not MIN_COMPETITORS <= n_competitors <= MAX_COMPETITORS:
        raise ValueError(
            f"n_competitors must be {MIN_COMPETITORS}..{MAX_COMPETITORS}, "
            f"got {n_competitors}"
        )
    return n_competitors


def as_date(value: date | datetime | str | None, default: date | None = None) -> date:
    if value is None:
        return default if default is not None else date.today()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return default if default is not None else date.today()
    if "T" in text:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    return date.fromisoformat(text[:10])


def year_ago_of(on: date) -> date:
    return on - timedelta(days=YEAR_AGO_DAYS)


def is_historical_date(value: date, *, today: date | None = None) -> bool:
    pivot = today if today is not None else date.today()
    return value <= pivot - timedelta(days=HISTORY_SHIFT_DAYS)


def normalize_host(target: str) -> str:
    text = (target or "").strip()
    if "://" in text:
        text = text.split("://", 1)[1]
    text = text.split("/", 1)[0]
    text = text.split("?", 1)[0]
    text = text.split(":", 1)[0]
    if text.lower().startswith("www."):
        text = text[4:]
    return text.lower()


def is_homepage_url(url: str | None, host: str) -> bool:
    """Same matching rule as collect_ahrefs.homepage_ur."""
    host_n = normalize_host(host)
    bare = (url or "").rstrip("/")
    if "://" in bare:
        bare = bare.split("://", 1)[1]
    if bare.lower().startswith("www."):
        bare = bare[4:]
    return bare.lower() == host_n


def format_dofollow_pair(dofollow: int, total: int) -> str:
    """Script format: '70,1%/29,9%'."""
    if total <= 0:
        return "0%/0%"
    pd = round(100 * dofollow / total, 1)
    pn = round(100.0 - pd, 1)

    def fmt(value: float) -> str:
        return (f"{value:.1f}".replace(".", ",")).rstrip("0").rstrip(",") + "%"

    return f"{fmt(pd)}/{fmt(pn)}"


def as_int(value: Any) -> int | None:
    if value is None or value is False:
        return None
    if isinstance(value, bool):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def as_float(value: Any) -> float | None:
    if value is None or value is False:
        return None
    if isinstance(value, bool):
        return float(value)
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    # Ancillary rows and homepage selection consume these values before raw
    # scalar projection. Invalid floats must be absent at this source boundary,
    # not leak as JSON NaN/Infinity or suppress a valid homepage fallback.
    return number if _math.isfinite(number) else None


def as_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    return None


def inner_map(payload: Any, key: str) -> Mapping[str, Any]:
    if not isinstance(payload, Mapping):
        return {}
    value = payload.get(key)
    return value if isinstance(value, Mapping) else {}


def inner_list(payload: Any, key: str) -> list[Any]:
    if not isinstance(payload, Mapping):
        return []
    value = payload.get(key)
    return list(value) if isinstance(value, list) else []


def parse_domain_rating(
    payload: Any, target: str, on: date
) -> DomainRating:
    inner = inner_map(payload, "domain_rating")
    missing = "domain_rating" not in inner
    return DomainRating(
        target=target,
        on=on,
        domain_rating=as_float(inner.get("domain_rating")),
        ahrefs_rank=as_int(inner.get("ahrefs_rank")),
        partial=missing,
    )


def parse_backlink_stats(
    payload: Any, target: str, on: date
) -> BacklinkStats:
    inner = inner_map(payload, "metrics")
    missing = "live" not in inner or "live_refdomains" not in inner
    return BacklinkStats(
        target=target,
        on=on,
        live=as_int(inner.get("live")),
        live_refdomains=as_int(inner.get("live_refdomains")),
        all_time=as_int(inner.get("all_time")),
        all_time_refdomains=as_int(inner.get("all_time_refdomains")),
        partial=missing,
    )


def parse_organic_metrics(
    payload: Any, target: str, on: date
) -> OrganicMetrics:
    inner = inner_map(payload, "metrics")
    missing = "org_traffic" not in inner or "org_keywords" not in inner
    return OrganicMetrics(
        target=target,
        on=on,
        org_traffic=as_int(inner.get("org_traffic")),
        org_keywords=as_int(inner.get("org_keywords")),
        partial=missing,
    )


def parse_top_page(row: Any) -> TopPage:
    data = row if isinstance(row, Mapping) else {}
    return TopPage(
        url=data.get("url") if isinstance(data.get("url"), str) else None,
        ur=as_float(data.get("ur")),
        sum_traffic=as_int(data.get("sum_traffic")),
        keywords=as_int(data.get("keywords")),
    )


# Selected numeric keyword fields and their smallest valid value.
_KEYWORD_INT_MINIMUM = {"best_position": 1, "volume": 0, "sum_traffic": 0}


def _whole_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    return isinstance(value, int) or (isinstance(value, float) and value.is_integer())


def organic_keyword_row_valid(row: Any) -> bool:
    """keyword must be present (string or null); other selected fields may be null.

    Shared by every source that reads keyword rows, so a bool, a string or a
    non-finite number never becomes a position or a volume.
    """
    if not isinstance(row, Mapping) or "keyword" not in row:
        return False
    keyword = row["keyword"]
    if keyword is not None and not isinstance(keyword, str):
        return False
    for name, minimum in _KEYWORD_INT_MINIMUM.items():
        value = row.get(name)
        if value is not None and (not _whole_number(value) or value < minimum):
            return False
    url = row.get("best_position_url")
    if url is not None and not isinstance(url, str):
        return False
    branded = row.get("is_branded")
    return branded is None or isinstance(branded, bool)


def parse_organic_keyword(row: Any) -> OrganicKeyword:
    data = row if isinstance(row, Mapping) else {}
    keyword = data.get("keyword")
    return OrganicKeyword(
        keyword=keyword if isinstance(keyword, str) else None,
        best_position=as_int(data.get("best_position")),
        best_position_url=(
            data.get("best_position_url")
            if isinstance(data.get("best_position_url"), str)
            else None
        ),
        volume=as_int(data.get("volume")),
        sum_traffic=as_int(data.get("sum_traffic")),
        is_branded=as_bool(data.get("is_branded")),
        omitted=tuple(name for name in ORGANIC_KEYWORD_FIELDS if name not in data),
    )


def parse_organic_competitor(row: Any) -> OrganicCompetitor:
    data = row if isinstance(row, Mapping) else {}
    domain = data.get("competitor_domain")
    if domain is None:
        domain = data.get("domain")
    return OrganicCompetitor(
        domain=domain if isinstance(domain, str) else None,
        keywords_common=as_int(data.get("keywords_common")),
        domain_rating=as_float(data.get("domain_rating")),
        traffic=as_int(data.get("traffic")),
    )


def parse_referring_domain(row: Any) -> ReferringDomain:
    data = row if isinstance(row, Mapping) else {}
    domain = data.get("domain")
    return ReferringDomain(
        domain=domain if isinstance(domain, str) else None,
        domain_rating=as_float(data.get("domain_rating")),
        is_spam=as_bool(data.get("is_spam")),
        links_to_target=as_int(data.get("links_to_target")),
        traffic_domain=as_int(data.get("traffic_domain")),
    )


def parse_anchor(row: Any) -> AnchorRow:
    data = row if isinstance(row, Mapping) else {}
    anchor = data.get("anchor")
    return AnchorRow(
        anchor=anchor if isinstance(anchor, str) else None,
        links_to_target=as_int(data.get("links_to_target")),
        refdomains=as_int(data.get("refdomains")),
        dofollow_links=as_int(data.get("dofollow_links")),
    )


def parse_classification_backlink(
    row: Any, fields: Sequence[str]
) -> ClassificationBacklink:
    data = dict(row) if isinstance(row, Mapping) else {}
    powered = data.get("powered_by")
    powered_t: tuple[str, ...] | None
    if isinstance(powered, list):
        powered_t = tuple(str(item) for item in powered)
    elif powered is None:
        powered_t = None
    else:
        powered_t = (str(powered),)
    known = set(CLASSIFICATION_FIELDS)
    extra = {key: data[key] for key in data if key not in known}
    return ClassificationBacklink(
        url_from=data.get("url_from") if isinstance(data.get("url_from"), str) else None,
        root_name_source=(
            data.get("root_name_source")
            if isinstance(data.get("root_name_source"), str)
            else None
        ),
        is_content=as_bool(data.get("is_content")),
        link_type=(
            data.get("link_type") if isinstance(data.get("link_type"), str) else None
        ),
        is_dofollow=as_bool(data.get("is_dofollow")),
        page_type_source=(
            data.get("page_type_source")
            if isinstance(data.get("page_type_source"), str)
            else None
        ),
        page_category_source=(
            data.get("page_category_source")
            if isinstance(data.get("page_category_source"), str)
            else None
        ),
        powered_by=powered_t,
        is_spam=as_bool(data.get("is_spam")),
        domain_rating_source=as_float(data.get("domain_rating_source")),
        extra=extra,
    )


def parse_limits_and_usage(payload: Any) -> LimitsAndUsage:
    inner = inner_map(payload, "limits_and_usage")
    reset = None
    raw_reset = inner.get("usage_reset_date")
    if raw_reset:
        try:
            reset = as_date(raw_reset)
        except ValueError:
            reset = None
    limit = as_int(inner.get("units_limit_workspace"))
    usage = as_int(inner.get("units_usage_workspace"))
    key_limit = as_int(inner.get("units_limit_api_key"))
    key_usage = as_int(inner.get("units_usage_api_key"))

    ws_rem = None if limit is None or usage is None else limit - usage
    key_rem = None if key_limit is None or key_usage is None else key_limit - key_usage

    if ws_rem is not None and key_rem is not None:
        remaining = min(ws_rem, key_rem)
    elif ws_rem is not None:
        remaining = ws_rem
    else:
        remaining = None

    return LimitsAndUsage(
        subscription=(
            inner.get("subscription")
            if isinstance(inner.get("subscription"), str)
            else None
        ),
        units_limit_workspace=limit,
        units_usage_workspace=usage,
        units_limit_api_key=key_limit,
        units_usage_api_key=key_usage,
        usage_reset_date=reset,
        remaining=remaining,
        reset_day=reset.day if reset is not None else None,
    )


def match_homepage(
    pages: Sequence[Any], host: str
) -> tuple[float | None, str | None, bool]:
    """First nonzero homepage UR, else a zero/missing match.

    Returns (ur, url, matched).
    """
    zero_ur: float | None = None
    zero_url: str | None = None
    matched = False
    for row in pages:
        data = row if isinstance(row, Mapping) else {}
        url = data.get("url") if isinstance(data.get("url"), str) else None
        if not is_homepage_url(url, host):
            continue
        matched = True
        ur = as_float(data.get("ur")) if "ur" in data else None
        if ur not in (None, 0, 0.0):
            return ur, url, True
        if zero_url is None:
            zero_ur = 0.0 if ur in (0, 0.0) else None
            zero_url = url
    return zero_ur, zero_url, matched


def last_history_ur(history: Sequence[Any]) -> float | None:
    last: float | None = None
    for row in history:
        data = row if isinstance(row, Mapping) else {}
        if "url_rating" not in data:
            continue
        value = as_float(data.get("url_rating"))
        if value is not None:
            last = value
    return last


def resolve_homepage_ur(
    pages: Sequence[Any],
    history: Sequence[Any] | None,
    host: str,
    on: date,
    *,
    history_fetched: bool,
) -> HomepageUrlRating:
    ur, url, matched = match_homepage(pages, host)
    if matched and ur not in (None, 0, 0.0):
        return HomepageUrlRating(
            target=host,
            on=on,
            url_rating=ur,
            source="top_pages",
            extra_history_call=False,
            url=url,
            partial=False,
        )
    hist_ur = last_history_ur(history or ())
    if hist_ur is not None:
        return HomepageUrlRating(
            target=host,
            on=on,
            url_rating=hist_ur,
            source="url_rating_history",
            extra_history_call=history_fetched,
            url=f"https://{host}/",
            partial=False,
        )
    if matched:
        return HomepageUrlRating(
            target=host,
            on=on,
            url_rating=ur if ur is not None else 0.0,
            source="top_pages",
            extra_history_call=history_fetched,
            url=url,
            partial=ur is None,
        )
    return HomepageUrlRating(
        target=host,
        on=on,
        url_rating=0.0,
        source="missing",
        extra_history_call=history_fetched,
        url=None,
        partial=False,
    )


def build_dofollow_sample(
    rows: Sequence[Any],
    target: str,
    *,
    requested_limit: int | None = None,
) -> DofollowSample:
    dofollow = 0
    known = 0
    partial = False
    for row in rows:
        data = row if isinstance(row, Mapping) else {}
        flag = as_bool(data.get("is_dofollow"))
        if flag is None:
            partial = True
            continue
        known += 1
        if flag:
            dofollow += 1
    total = len(rows)
    # Observed rows and classified flags are different quantities. In
    # particular, an entirely unknown sample is not evidence of 100% nofollow.
    counted = known
    nofollow = max(0, counted - dofollow) if counted else 0
    share = None if counted == 0 else dofollow / counted
    return DofollowSample(
        target=target,
        dofollow=dofollow,
        nofollow=nofollow,
        total=counted,
        dofollow_share=share,
        formatted=format_dofollow_pair(dofollow, counted),
        partial=partial,
        sampled=total,
        requested_limit=requested_limit,
    )


def sort_competitors(
    rows: Sequence[OrganicCompetitor],
) -> tuple[OrganicCompetitor, ...]:
    """Rank by shared keywords, same order as collect_ahrefs.py."""
    return tuple(
        sorted(
            rows,
            key=lambda row: (
                row.keywords_common is None,
                -(row.keywords_common or 0),
            ),
        )
    )
