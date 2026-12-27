# -*- coding: utf-8 -*-
"""Local MetricSource over recorded fixtures. No sockets, no API key.

Public: FixtureSource(case="healthy"|"empty"|"partial", raw_path=None, ...)
  input:  tests/offline_ahrefs cases, or the worked-example raw.json
  output: the same MetricSource contract as AhrefsSource (TZ 5.2 / 4.1)

Must not: open sockets, read AHREFS_API_KEY, or invent rows that are
not in the fixture. The partial case must surface API_PARTIAL_DATA
upstream, not fill gaps.
"""

from __future__ import annotations

import json
from contextvars import ContextVar
from copy import deepcopy
from datetime import date
from pathlib import Path
from typing import Any, Sequence

from linkscope.budget.units import (
    DEFAULT_RESET_DAY,
    MEASURED_PLAN,
    PreflightResult,
    RowLimits,
    estimate_collect_upper_units,
    preflight_may_start,
    resolve_plan,
)
from linkscope.constants import MVP_ORGANIC_KEYWORDS_LIMIT, MVP_TOP_PAGES_LIMIT
from linkscope.sources.base import (
    CLASSIFICATION_FIELDS,
    AnchorRow,
    BacklinkStats,
    BacklinkStatsPair,
    ClassificationBacklink,
    DofollowSample,
    DomainRating,
    ExactNonSpamRefdomains,
    HomepageUrlRating,
    LimitsAndUsage,
    MetricSource,
    OrganicCompetitor,
    OrganicKeyword,
    OrganicMetrics,
    PreflightRefused,
    ReferringDomain,
    SourceError,
    TopPage,
    as_date,
    as_float,
    as_int,
    build_dofollow_sample,
    inner_list,
    organic_keyword_row_valid,
    is_historical_date,
    match_homepage,
    normalize_host,
    parse_anchor,
    parse_backlink_stats,
    parse_classification_backlink,
    parse_domain_rating,
    parse_limits_and_usage,
    parse_organic_competitor,
    parse_organic_keyword,
    SourceResponseError,
    parse_organic_metrics,
    parse_referring_domain,
    parse_top_page,
    require_competitor_count,
    resolve_homepage_ur,
    sort_competitors,
    year_ago_of,
)
from linkscope.sources.fixture_catalog import load_fixture

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MANUAL_RAW = _REPO_ROOT / "tests" / "fixtures" / "manual_example" / "raw.json"

_OFFLINE_CASES = frozenset({"healthy", "empty", "partial"})

# The recorded offline cases hold the client pages, queries and anchors of this
# one host and serve them for any target. A run for another client domain would
# put this host's pages into that client's plan, so pipeline admission refuses
# it for a fixture chosen by name or by default, before any manifest, clock or
# stage file, on every route. Competitor payloads carry no per-competitor identity.
RECORDED_CLIENT_HOST = "client.example"
# Names that select the recorded cases; an absent source defaults to them.
RECORDED_FIXTURE_SOURCE_NAMES = frozenset({"fixture", "offline", ""})


def names_recorded_fixture(source: Any) -> bool:
    """True when a source is chosen by a recorded-fixture name or by default."""
    return source is None or (
        isinstance(source, str) and source.strip().lower() in RECORDED_FIXTURE_SOURCE_NAMES
    )


def recorded_client_refusal(domain: Any) -> str | None:
    """The refusal for a recorded-case fixture run whose client is another host."""
    host = normalize_host(str(domain or ""))
    if host == RECORDED_CLIENT_HOST:
        return None
    return (
        f"The fixture source holds recorded data for {RECORDED_CLIENT_HOST} only. "
        f"A report for {host or 'this domain'} would show {RECORDED_CLIENT_HOST} pages, "
        "queries and anchors, so this run is refused before any manifest, clock or stage "
        "file is written. There is no "
        "offline data for this client; collect it through an authorized source. A "
        f"mechanics rehearsal as {RECORDED_CLIENT_HOST} is a different run that needs the "
        "user's explicit consent."
    )

# The source whose ``backlink_stats`` call is in flight, paired with that
# call's effective day, so the year-ago snapshot is chosen against the same
# clock that stamps the records. Scoping it here instead of adding a parameter
# keeps ``_stats_payload``'s historical one-argument override and
# instance-patch contract intact, and a ContextVar is per-thread and per-task,
# exactly as the Ahrefs source already scopes its telemetry capture. The owner
# is carried so a nested call on a *different* source does not inherit this
# one's clock; a read that finds no entry, or an entry belonging to another
# source, falls back to that source's own stored clock.
_STATS_PIVOT: ContextVar[tuple[Any, date] | None] = ContextVar(
    "fixture_stats_pivot", default=None
)


class FixtureSource(MetricSource):
    """Reads offline_ahrefs cases or the worked-example raw.json."""

    def __init__(
        self,
        case: str = "healthy",
        *,
        raw_path: Path | str | None = None,
        today: date | None = None,
        row_limits: RowLimits | None = None,
        plan: str = MEASURED_PLAN,
    ) -> None:
        if case not in _OFFLINE_CASES and case != "manual_example":
            raise ValueError(
                f"unknown fixture case {case!r}; expected "
                f"healthy/empty/partial/manual_example"
            )
        self.case = case
        self._today = today
        self._row_limits = row_limits or RowLimits(
            top_pages=MVP_TOP_PAGES_LIMIT,
            organic_keywords=MVP_ORGANIC_KEYWORDS_LIMIT,
        )
        self._plan = resolve_plan(plan)
        self._cache: dict[str, Any] = {}
        self._raw: dict[str, Any] | None = None
        if case == "manual_example" or raw_path is not None:
            path = Path(raw_path) if raw_path is not None else _MANUAL_RAW
            self._raw = _load_json(path)
            self.case = "manual_example"

    @classmethod
    def from_case(cls, case: str, **kwargs: Any) -> FixtureSource:
        return cls(case, **kwargs)

    @classmethod
    def from_manual_example(
        cls, path: Path | str | None = None, **kwargs: Any
    ) -> FixtureSource:
        return cls("manual_example", raw_path=path, **kwargs)

    def domain_rating(
        self, target: str, *, on: date | str | None = None
    ) -> DomainRating:
        host, day = self._host_day(target, on)
        if self._raw is not None:
            row = self._manual_domain(host)
            value = as_float(row.get("domain_rating")) if row else None
            return DomainRating(
                target=host,
                on=day,
                domain_rating=value,
                partial=row is None or "domain_rating" not in row,
            )
        return parse_domain_rating(self._payload("domain-rating"), host, day)

    def backlink_stats(
        self,
        target: str,
        *,
        today: date | str | None = None,
        year_ago: date | str | None = None,
    ) -> BacklinkStatsPair:
        host, day = self._host_day(target, today)
        past = as_date(year_ago, year_ago_of(day))
        if self._raw is not None:
            return self._manual_backlink_pair(host, day, past)
        now = parse_backlink_stats(self._payload("backlinks-stats"), host, day)
        # Publish this call's owner and effective day for the snapshot choice
        # without changing the seam's signature; reset even if an override
        # raises.
        token = _STATS_PIVOT.set((self, day))
        try:
            past_body = self._stats_payload(past)
        finally:
            _STATS_PIVOT.reset(token)
        then = parse_backlink_stats(past_body, host, past)
        return BacklinkStatsPair(today=now, year_ago=then)

    def organic_metrics(
        self, target: str, *, on: date | str | None = None
    ) -> OrganicMetrics:
        host, day = self._host_day(target, on)
        if self._raw is not None:
            row = self._manual_domain(host)
            if row is None:
                return OrganicMetrics(host, day, None, None, partial=True)
            return OrganicMetrics(
                target=host,
                on=day,
                org_traffic=as_int(row.get("url_traffic")),
                org_keywords=as_int(row.get("keywords")),
                partial=(
                    "url_traffic" not in row or "keywords" not in row
                ),
            )
        return parse_organic_metrics(self._payload("metrics"), host, day)

    def homepage_url_rating(
        self, target: str, *, on: date | str | None = None
    ) -> HomepageUrlRating:
        host, day = self._host_day(target, on)
        if self._raw is not None:
            row = self._manual_domain(host)
            ur = as_float(row.get("url_rating")) if row else None
            return HomepageUrlRating(
                target=host,
                on=day,
                url_rating=ur if ur is not None else 0.0,
                source="manual_example" if ur is not None else "missing",
                extra_history_call=False,
                url=f"https://{host}/",
                partial=row is None or "url_rating" not in row,
            )
        pages = inner_list(self._payload("top-pages"), "pages")
        ur, _url, matched = match_homepage(pages, host)
        need_history = not (matched and ur not in (None, 0, 0.0))
        history = (
            inner_list(self._payload("url-rating-history"), "url_ratings")
            if need_history
            else None
        )
        return resolve_homepage_ur(
            pages, history, host, day, history_fetched=need_history
        )

    def dofollow_sample(
        self, target: str, *, limit: int | None = None
    ) -> DofollowSample:
        host = normalize_host(target)
        requested = (
            self._row_limits.dofollow_backlinks if limit is None else limit
        )
        if self._raw is not None:
            return self._manual_dofollow(host, requested)
        rows = inner_list(self._payload("all-backlinks"), "backlinks")
        # Clamp exactly like every other bounded fixture list. A negative depth
        # is an empty sample, not a reversed Python slice that would invent a
        # dofollow share from rows the caller never asked for. The requested
        # depth is still reported verbatim.
        rows = rows[: self._limit(requested, self._row_limits.dofollow_backlinks)]
        return build_dofollow_sample(rows, host, requested_limit=requested)

    def organic_keywords(
        self,
        target: str,
        *,
        country: str,
        on: date | str | None = None,
        limit: int | None = None,
    ) -> tuple[OrganicKeyword, ...]:
        del country, on
        cap = self._limit(limit, self._row_limits.organic_keywords)
        if self._raw is not None:
            return ()
        rows = inner_list(self._payload("organic-keywords"), "keywords")[:cap]
        if not all(organic_keyword_row_valid(row) for row in rows):
            raise SourceResponseError("fixture organic-keywords row does not have the documented shape")
        return tuple(parse_organic_keyword(row) for row in rows)

    def organic_competitors(
        self,
        target: str,
        *,
        country: str,
        on: date | str | None = None,
        limit: int | None = None,
    ) -> tuple[OrganicCompetitor, ...]:
        del country, on
        cap = self._limit(limit, self._row_limits.organic_competitors)
        if self._raw is not None:
            names = list(self._raw.get("competitors") or [])
            return tuple(
                OrganicCompetitor(domain=str(name)) for name in names[:cap]
            )
        rows = inner_list(self._payload("organic-competitors"), "competitors")
        parsed = [parse_organic_competitor(row) for row in rows]
        return sort_competitors(parsed)[:cap]

    def top_pages(
        self,
        target: str,
        *,
        on: date | str | None = None,
        limit: int | None = None,
    ) -> tuple[TopPage, ...]:
        del on
        cap = self._limit(limit, self._row_limits.top_pages)
        if self._raw is not None:
            return ()
        rows = inner_list(self._payload("top-pages"), "pages")[:cap]
        return tuple(parse_top_page(row) for row in rows)

    def referring_domains(
        self,
        target: str,
        *,
        on: date | str | None = None,
        limit: int | None = None,
    ) -> tuple[ReferringDomain, ...]:
        del on
        cap = self._limit(limit, 250)
        if self._raw is not None:
            return ()
        rows = inner_list(self._payload("refdomains"), "refdomains")[:cap]
        return tuple(parse_referring_domain(row) for row in rows)

    def anchors(
        self,
        target: str,
        *,
        on: date | str | None = None,
        limit: int | None = None,
    ) -> tuple[AnchorRow, ...]:
        del on
        cap = self._limit(limit, self._row_limits.anchors)
        if self._raw is not None:
            return ()
        rows = inner_list(self._payload("anchors"), "anchors")[:cap]
        return tuple(parse_anchor(row) for row in rows)

    def limits_and_usage(self) -> LimitsAndUsage:
        if self._raw is not None:
            return parse_limits_and_usage({"limits_and_usage": {}})
        return parse_limits_and_usage(self._payload("limits-and-usage"))

    def classification_backlinks(
        self,
        target: str,
        *,
        fields: Sequence[str] | None = None,
        limit: int | None = None,
    ) -> tuple[ClassificationBacklink, ...]:
        del target
        wanted = tuple(fields or CLASSIFICATION_FIELDS)
        requested = (
            self._row_limits.classification_donors if limit is None else limit
        )
        if requested <= 0:
            return ()
        if self._raw is not None:
            return ()
        cap = self._plan.row_cap
        take = requested if cap is None else min(requested, cap)
        rows = inner_list(self._payload("all-backlinks"), "backlinks")[:take]
        return tuple(parse_classification_backlink(row, wanted) for row in rows)

    def exact_non_spam_refdomains(
        self,
        target: str,
        *,
        today: date | str | None = None,
        year_ago: date | str | None = None,
    ) -> ExactNonSpamRefdomains | None:
        """Expose declared fixture population values without sample inference."""
        del today, year_ago
        host = normalize_host(target)
        if self._raw is not None:
            row = self._manual_domain(host)
            current = (
                _declared_exact_count(row.get("referring_domains_non_spam"), "current")
                if row else None
            )
            if current is None:
                return None
            return ExactNonSpamRefdomains(
                target=host,
                current=current,
                year_ago=None,
                source="manual_example_declared",
            )
        if self.case != "healthy":
            return None
        payload = self._payload("exact-non-spam-refdomains")
        if not isinstance(payload, dict) or payload.get("basis") != "exact_population":
            raise SourceError("invalid exact non-spam fixture provenance")
        current = _declared_exact_count(payload.get("current"), "current")
        historical = _declared_exact_count(payload.get("year_ago"), "year_ago")
        if current is None:
            raise SourceError("exact non-spam fixture has no current value")
        return ExactNonSpamRefdomains(
            target=host,
            current=current,
            year_ago=historical,
            source=str(payload.get("source") or "synthetic_fixture_declared"),
        )

    def preflight(
        self,
        n_competitors: int,
        *,
        today: date | None = None,
        dept_daily_use: float = 0,
        reserve: str = "model",
    ) -> PreflightResult:
        require_competitor_count(n_competitors)
        usage = self.limits_and_usage()
        if usage.remaining is None:
            raise SourceError(
                "limits-and-usage is incomplete, cannot preflight"
            )
        report_units = estimate_collect_upper_units(
            n_competitors,
            self._plan,
            self._row_limits,
        )
        if reserve == "high":
            report_units = (report_units * 3 + 1) // 2
        result = preflight_may_start(
            usage.remaining,
            today or self._today or date.today(),
            usage.reset_day or DEFAULT_RESET_DAY,
            n_competitors,
            dept_daily_use,
            report_units=report_units,
            reserve=reserve,
        )
        if not result.allowed:
            raise PreflightRefused(result)
        return result

    def _host_day(
        self, target: str, on: date | str | None
    ) -> tuple[str, date]:
        return normalize_host(target), as_date(on, self._today)

    def _limit(self, requested: int | None, default: int) -> int:
        value = default if requested is None else requested
        cap = self._plan.row_cap
        if cap is None:
            return max(0, value)
        return max(0, min(value, cap))

    def _payload(self, name: str) -> Any:
        if name not in self._cache:
            self._cache[name] = deepcopy(load_fixture(self.case, name))
        return deepcopy(self._cache[name])

    def _stats_payload(self, on: date) -> Any:
        # Pivot on the effective day of the in-flight call when there is one, so
        # a per-call date that overrides the constructor clock also decides which
        # snapshot is served. Comparing against the real system date served the
        # current snapshot to both ends of the pair and zeroed growth; comparing
        # against the stored clock alone did the same whenever a per-call date
        # disagreed with it. Falling back to the stored clock keeps a direct
        # call, and any one-argument override, behaving as they always have.
        carried = _STATS_PIVOT.get()
        if carried is not None and carried[0] is self:
            pivot = carried[1]
        else:
            pivot = self._today
        if self.case == "healthy" and is_historical_date(on, today=pivot):
            try:
                return deepcopy(load_fixture("healthy", "backlinks-stats-year-ago"))
            except FileNotFoundError:
                pass
        return self._payload("backlinks-stats")

    def _manual_domain(self, host: str) -> dict[str, Any] | None:
        assert self._raw is not None
        domains = self._raw.get("domains") or {}
        row = domains.get(host)
        return row if isinstance(row, dict) else None

    def _manual_backlink_pair(
        self, host: str, day: date, past: date
    ) -> BacklinkStatsPair:
        row = self._manual_domain(host) or {}
        live = as_int(row.get("backlinks"))
        refs = as_int(row.get("referring_domains"))
        links_g = as_int(row.get("links_growth"))
        refs_g = as_int(row.get("referring_domains_growth"))
        past_live = None if live is None or links_g is None else live - links_g
        past_refs = None if refs is None or refs_g is None else refs - refs_g
        return BacklinkStatsPair(
            today=BacklinkStats(
                target=host,
                on=day,
                live=live,
                live_refdomains=refs,
                partial="backlinks" not in row,
            ),
            year_ago=BacklinkStats(
                target=host,
                on=past,
                live=past_live,
                live_refdomains=past_refs,
                partial=past_live is None,
            ),
        )

    def _manual_dofollow(self, host: str, requested: int) -> DofollowSample:
        row = self._manual_domain(host) or {}
        share = as_float(row.get("dofollow_share"))
        formatted = row.get("dofollow_nofollow")
        if not isinstance(formatted, str):
            formatted = "0%/0%"
        if share is None:
            return DofollowSample(
                target=host,
                dofollow=0,
                nofollow=0,
                total=0,
                dofollow_share=None,
                formatted=formatted,
                partial=True,
                sampled=0,
                requested_limit=requested,
            )
        # The example has no raw sample: return the share, counts are unknown.
        return DofollowSample(
            target=host,
            dofollow=0,
            nofollow=0,
            total=0,
            dofollow_share=share,
            formatted=formatted,
            partial=False,
            sampled=0,
            requested_limit=requested,
        )


def _declared_exact_count(value: Any, field: str) -> int | None:
    """Preserve legacy integer input dialects without forging exact evidence.

    The general metric coercer intentionally remains permissive. Declared
    population counts must additionally reject flags and lossy truncation
    before an integer can bypass ExactNonSpamRefdomains' record validation.
    Resolve the fixture's numeric callback at each use, as other readers do.
    """
    if isinstance(value, bool):
        raise SourceError(f"exact non-spam {field} must not be a boolean")
    count = as_int(value)
    if count is not None and not isinstance(value, (int, str)) and value != count:
        raise SourceError(f"exact non-spam {field} must not lose a fractional part")
    return count


def _load_json(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise SourceError(f"manual fixture is not an object: {path}")
    return data
