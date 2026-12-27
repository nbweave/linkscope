# -*- coding: utf-8 -*-
"""Ahrefs API v3 client behind MetricSource (TZ 4.1-4.5, 12.2).

Public: AhrefsSource(transport=None, api_key=None, ...)
  input:  Transport + AHREFS_API_KEY (env or ctor). Tests inject FakeTransport;
          do not construct HttpxTransport there.
  output: MetricSource methods; preflight raises PreflightRefused

Timeout 20s, 2 retries (2s then 5s), report wall 140s (TZ 12.2).
Missing key -> MissingApiKeyError. Do not search the disk for a key.

Must not: be constructed live from tests, read a key from a file, or
bypass preflight / the 140s budget. Paid calls belong to collect via
this source, not to analysis / classify / forecast.
"""

from __future__ import annotations

import json as json
import os
import sys as _sys
import time
from contextlib import contextmanager as _contextmanager
from contextvars import ContextVar as _ContextVar
from contextvars import Token as _Token
from dataclasses import dataclass, field
from datetime import date, timedelta
from threading import Event as _Event
from threading import RLock as _RLock
from typing import Any, Callable, Iterator as _Iterator, Mapping, Protocol, Sequence

from linkscope.pipeline.concurrency import ConcurrentWorkCancelled as _ConcurrentWorkCancelled
from linkscope.pipeline.deadline import (
    DeadlineExceeded as DeadlineExceeded,
    current_deadline as current_deadline,
)
from linkscope.budget.units import (
    DEFAULT_RESET_DAY,
    DOCUMENT_PER_ROW,
    MEASURED_PLAN,
    VENDOR_PER_ROW,
    Plan,
    PreflightResult,
    RowLimits,
    apply_row_cap,
    estimate_collect_upper_units,
    preflight_may_start,
    resolve_plan,
    unit_cost as unit_cost,
)
from linkscope.constants import MVP_ORGANIC_KEYWORDS_LIMIT, MVP_TOP_PAGES_LIMIT
from linkscope.sources.base import (
    CLASSIFICATION_FIELDS,
    AnchorRow,
    BacklinkStatsPair,
    ClassificationBacklink,
    DofollowSample,
    DomainRating,
    ExactNonSpamRefdomains,
    HomepageUrlRating,
    LimitsAndUsage,
    MetricSource,
    MissingApiKeyError,
    ORGANIC_KEYWORD_FIELDS,
    OrganicCompetitor,
    OrganicKeyword,
    OrganicMetrics,
    PreflightRefused,
    ReferringDomain,
    SourceError,
    SourceHttpError as SourceHttpError,
    SourceResponseError,
    SourceTimeout,
    TopPage,
    as_date,
    build_dofollow_sample,
    inner_list,
    match_homepage,
    normalize_host,
    organic_keyword_row_valid as organic_keyword_row_valid,
    parse_anchor,
    parse_backlink_stats as parse_backlink_stats,
    parse_classification_backlink,
    parse_domain_rating,
    parse_limits_and_usage,
    parse_organic_competitor,
    parse_organic_keyword,
    parse_organic_metrics,
    parse_referring_domain,
    parse_top_page,
    require_competitor_count,
    resolve_homepage_ur,
    sort_competitors,
    year_ago_of as year_ago_of,
)
from linkscope.sources import (
    _ahrefs_accounting as _accounting,
    _ahrefs_exact as _exact,
    _ahrefs_request as _request_policy,
    _ahrefs_response as _response,
    _exact_run as _exact_run,
    classification_profiles as _classification_profiles,
    vendor_link_context as _vendor_link_context,
)

# This facade owns transport lifetime, endpoint contracts, public identities and
# source state. Private modules own request policy, accounting, exact-population
# orchestration and response interpretation.
#
# Pass the live facade, not a snapshot of helpers or settings. Private operations
# resolve legacy global names here at their original call sites, even when a
# caller patches a helper after construction. No private module owns source state
# or needs a runtime import back to this facade.
_api = _sys.modules[__name__]

# Table 12.2: 20s timeout, 2 retries, pauses 2 then 5, report budget 140s.
CALL_TIMEOUT = 20.0
MAX_RETRIES = 2
RETRY_PAUSES: tuple[float, ...] = (2.0, 5.0)
REPORT_BUDGET_SECONDS = 140.0
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
NO_RETRY_STATUS = frozenset({400, 401, 403, 404})

AHREFS_API_BASE = "https://api.ahrefs.com"
_SE = "/v3/site-explorer"

PATHS: Mapping[str, str] = {
    "domain-rating": f"{_SE}/domain-rating",
    "backlinks-stats": f"{_SE}/backlinks-stats",
    "metrics": f"{_SE}/metrics",
    "top-pages": f"{_SE}/top-pages",
    "url-rating-history": f"{_SE}/url-rating-history",
    "all-backlinks": f"{_SE}/all-backlinks",
    "organic-keywords": f"{_SE}/organic-keywords",
    "organic-competitors": f"{_SE}/organic-competitors",
    "refdomains": f"{_SE}/refdomains",
    "anchors": f"{_SE}/anchors",
    "limits-and-usage": "/v3/subscription-info/limits-and-usage",
}

SELECT_TOP_PAGES = "url,ur"
SELECT_DOFOLLOW = "is_dofollow"
SELECT_COMPETITORS = "competitor_domain,keywords_common,domain_rating,traffic"
SELECT_KEYWORDS = ",".join(ORGANIC_KEYWORD_FIELDS)
SELECT_ANCHORS = "anchor"
ORDER_KEYWORDS = "sum_traffic:desc"

# Only active links count. The
# all-backlinks and anchors default is all_time, which admits lost links, and
# lost flags are not selected, so each request itself asks for live links.
# Both endpoints document history=live; exact-G already sends it.
HISTORY_ACTIVE_ONLY = "live"

# A rejected credential is systemic, never one call's bad luck.
_CREDENTIAL_STATUS = frozenset({401, 403})

# Exact non-spam referring domains.
# The endpoint has no offset and no aggregate total field, so completeness is
# proved by keyset pagination over the only totally ordered column it exposes.
SELECT_REFDOMAINS_EXACT = "domain"
ORDER_REFDOMAINS_EXACT = "domain:asc"
COST_KEY_REFDOMAINS_EXACT = "refdomains-exact-nonspam"
REFDOMAINS_EXACT_PAGE_ROWS = 1000

_RETURN_LIST_FIELDS: Mapping[str, str] = {
    "top-pages": "pages",
    "url-rating-history": "url_ratings",
    "all-backlinks-dofollow": "backlinks",
    "all-backlinks-classification": "backlinks",
    "organic-keywords": "keywords",
    "organic-competitors": "competitors",
    "refdomains": "refdomains",
    "refdomains-exact-nonspam": "refdomains",
    "anchors": "anchors",
}


class Transport(Protocol):
    """HTTP-shaped client. Implementations must not read AHREFS_API_KEY."""

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> Any: ...


@dataclass(slots=True)
class HttpResponse:
    """Duck-typed sibling of the offline TransportResponse."""

    status_code: int
    headers: dict[str, str] = field(default_factory=dict)
    body: Any = None
    url: str = ""

    def json(self) -> Any:
        return self.body

    @property
    def retry_after(self) -> float | None:
        raw = self.headers.get("Retry-After")
        if raw is None:
            raw = self.headers.get("retry-after")
        if raw is None:
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None


_ALLOWLISTED_VENDOR_HEADERS = frozenset(
    {
        "x-api-units-cost-total-actual",
        "x-api-units-cost-total",
        "x-api-rows",
        "x-api-cache",
    }
)

_VENDOR_CACHE_HEADER = "x-api-cache"
_VENDOR_CACHE_VALUES = frozenset({"hit", "miss", "no_cache"})


def _coerce_vendor_cache_value(raw_val: Any) -> str | None:
    """Coerce a raw x-api-cache value into its normalized enum, or None."""
    return _accounting.coerce_vendor_cache_value(_api, raw_val)


def _coerce_vendor_numeric_value(raw_val: Any) -> int | None:
    """Coerce a raw numeric header value into a non-negative int, or None."""
    return _accounting.coerce_vendor_numeric_value(raw_val)


def _parse_vendor_headers(headers: Any) -> dict[str, int | str]:
    """Extract allowlisted vendor headers case-insensitively.

    The three numeric headers keep strict non-negative int parsing. The
    x-api-cache header is the documented textual enum (hit/miss/no_cache),
    matched case-insensitively and stored normalized lowercase.
    """
    return _accounting.parse_vendor_headers(_api, headers)


def _normalize_headers(
    headers: Mapping[str, int | str] | None,
) -> tuple[tuple[str, int | str], ...]:
    """Freeze a header mapping into a deterministic, hashable tuple of pairs."""
    return _accounting.normalize_headers(headers)


@dataclass(frozen=True, slots=True)
class RequestTelemetry:
    """One paid response: plan ceiling versus rows actually returned."""

    endpoint: str
    requested_rows: int
    returned_rows: int
    per_row_units: int
    planned_upper_units: int
    measured_units: int
    modeled_units: int | None = None
    headers: tuple[tuple[str, int | str], ...] = ()
    # Refusals retain legacy zero-unit records; this is not evidence that
    # the vendor charged nothing. Actual error-response billing is unknown.
    # Only a status and redacted reason are recorded, never request secrets.
    status_code: int | None = None
    error: str | None = None
    failed: bool = False

    def to_dict(self) -> dict[str, Any]:
        modeled = (
            self.modeled_units
            if self.modeled_units is not None
            else self.measured_units
        )
        res: dict[str, Any] = {
            "endpoint": self.endpoint,
            "requested_rows": self.requested_rows,
            "returned_rows": self.returned_rows,
            "per_row_units": self.per_row_units,
            "planned_upper_units": self.planned_upper_units,
            "measured_units": self.measured_units,
            "units": self.measured_units,
            "modeled_units": modeled,
        }
        if self.headers:
            res["headers"] = dict(self.headers)
        if self.status_code is not None:
            res["status_code"] = self.status_code
        if self.error is not None:
            res["error"] = self.error
        return res


_TELEMETRY_CAPTURE: _ContextVar[
    tuple[object, list[RequestTelemetry]] | None
] = _ContextVar("ahrefs_telemetry_capture", default=None)
_TOP_PAGES_REUSE: _ContextVar[
    tuple[object, dict[tuple[str, str, int], str]] | None
] = _ContextVar("ahrefs_top_pages_reuse", default=None)
_COLLECTION_ABORT: _ContextVar[tuple[object, _Event] | None] = _ContextVar(
    "ahrefs_collection_abort",
    default=None,
)


class HttpxTransport:
    """Live Ahrefs v3 transport. Production only; tests inject FakeTransport.

    Do not construct this in the test suite except the socket-block
    negative case, and never point it at api.ahrefs.com from tests.
    """

    supports_concurrent_requests = True

    def __init__(
        self,
        *,
        timeout: float = CALL_TIMEOUT,
        base_url: str = AHREFS_API_BASE,
    ) -> None:
        import httpx

        self._timeout = timeout
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            trust_env=False,
            follow_redirects=False,
        )

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> HttpResponse:
        import httpx

        try:
            resp = self._client.request(
                method,
                path,
                params=dict(params or {}),
                headers=dict(headers or {}),
                timeout=timeout if timeout is not None else self._timeout,
            )
        except httpx.TimeoutException as exc:
            raise SourceTimeout("Ahrefs request timed out") from exc
        except httpx.NetworkError as exc:
            raise ConnectionError("Ahrefs connection failed") from exc
        try:
            body: Any = resp.json()
        except Exception:
            body = resp.text
        return HttpResponse(
            status_code=resp.status_code,
            headers={key: value for key, value in resp.headers.items()},
            body=body,
            url=str(resp.url),
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> HttpxTransport:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _spam_refdomains_where(cursor: str | None) -> str:
    """Serialize the spam-only filter, optionally advanced past ``cursor``.

    Kept in one place because the wire encoding of ``where`` is the single
    request detail that no offline test can confirm against the vendor.
    """
    return _exact.spam_refdomains_where(_api, cursor)


@dataclass
class _ExactPageSequence:
    """Bounds how many requests one exhaustive enumeration may issue.

    A complete run is at most ``full_pages_allowed`` full pages, then at most
    one short non-empty page, then one empty page proving exhaustion.  Without
    that bound an endpoint returning one row per page would issue arbitrarily
    many requests, each billed at the 50-unit floor, and blow past a ceiling
    that was reserved from the row count alone.
    """

    page_rows: int
    full_pages_allowed: int
    full_pages: int = 0
    short_page_seen: bool = False

    def accept(self, page_length: int) -> bool:
        """Record one non-empty page, or refuse an inadmissible sequence."""
        if self.short_page_seen:
            # A short page is already the last page that may carry rows.
            return False
        if page_length < self.page_rows:
            self.short_page_seen = True
            return True
        self.full_pages += 1
        return self.full_pages <= self.full_pages_allowed


def _exact_page_advances(
    page: Sequence[str],
    *,
    cursor: str | None,
    seen_raw: set[str],
    seen_identity: set[str],
) -> bool:
    """True when this page strictly extends the enumeration, in vendor order.

    Ordering, progress and duplicate detection all compare the raw vendor
    string, because that is what the endpoint sorted and filtered on.  The
    normalized identity is checked separately: two raw rows that resolve to
    one host would make the complement ambiguous, so they are rejected rather
    than silently counted once.  ``seen_identity`` is updated only when the
    page is accepted.
    """
    return _exact.exact_page_advances(
        _api, page, cursor=cursor, seen_raw=seen_raw, seen_identity=seen_identity
    )


def _parse_exact_refdomain_page(body: Any) -> list[str] | None:
    """Return RAW vendor domains, or None for an invalid envelope or row.

    Only an explicit refdomains array without an error field can prove an
    empty page. The permissive inner_list helper used by other endpoints
    would turn missing or malformed data into false exhaustion evidence.

    The raw string is what the vendor ordered and filtered on, so it is what
    the caller must page with.  Normalization is only used here to reject a
    row that cannot be resolved to a host at all.
    """
    return _response.parse_exact_refdomain_page(_api, body)


class AhrefsSource(MetricSource):
    """Ahrefs implementation of MetricSource. Never call it live from tests."""

    def __init__(
        self,
        transport: Transport | None = None,
        api_key: str | None = None,
        *,
        plan: str | Plan = MEASURED_PLAN,
        row_limits: RowLimits | None = None,
        exact_nonspam_row_budget: int = 0,
        field_cost_mode: str = "vendor",
        timeout: float = CALL_TIMEOUT,
        retries: int = MAX_RETRIES,
        retry_pauses: Sequence[float] = RETRY_PAUSES,
        report_budget: float = REPORT_BUDGET_SECONDS,
        sleep: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None,
        today: date | None = None,
        live_base_url: str = AHREFS_API_BASE,
        classification_profile: str | None = None,
    ) -> None:
        self._classification_profile = _classification_profiles.resolve_classification_profile(
            classification_profile
        )
        if api_key is None:
            api_key = os.environ.get("AHREFS_API_KEY")
        if not api_key:
            raise MissingApiKeyError()
        self._api_key = api_key
        self._timeout = timeout
        self._retries = retries
        self._pauses = tuple(retry_pauses)
        self._report_budget = report_budget
        self._sleep = sleep or time.sleep
        self._clock = clock or time.monotonic
        self._today = today
        self._plan = resolve_plan(plan)
        self._row_limits = row_limits or RowLimits(
            top_pages=MVP_TOP_PAGES_LIMIT,
            organic_keywords=MVP_ORGANIC_KEYWORDS_LIMIT,
        )
        # Aggregate row ceiling for exact non-spam acquisition, shared by every
        # subject of one collection.  Zero disables the whole path: no request,
        # no preflight reserve and no exact metric.  It is a per-run operator
        # ceiling, never a stakeholder-owned population figure, and it lives
        # here rather than on RowLimits so the frozen budget contract and its
        # package size ratchet stay untouched.
        self.exact_nonspam_row_budget = max(0, int(exact_nonspam_row_budget or 0))
        mode = field_cost_mode.strip().lower()
        if mode not in {"vendor", "document"}:
            raise ValueError(
                f"field_cost_mode must be vendor/document, got {field_cost_mode!r}"
            )
        self._field_cost_mode = mode
        self._state_lock = _RLock()
        self._started_at: float | None = None
        self.planned_upper_units = 0
        self.requested_rows = 0
        self.returned_rows = 0
        self.measured_units = 0
        # Backwards-compatible name, now tied to returned rows rather than the
        # requested limit.  It must never be used as a planning ceiling.
        self.units_consumed = 0
        self.paid_calls = 0
        self.ledger: list[RequestTelemetry] = []
        # Exact state belongs to one collection, unlike the ledger/counters
        # above. Production observations carry a date and revision identity.
        # The constructor retains one direct-use envelope for compatibility;
        # only collect's post-preflight scope can renew an exhausted envelope.
        self._live_refdomains: dict[str, int] = {}
        self._exact_nonspam_reservations: dict[str, int] = {}
        self._exact_nonspam_rows_reserved = 0
        self._admitted_exact_nonspam_hosts: set[str] = set()
        self._exact_nonspam_budget_refused = False
        self._exact_run_state = _exact_run.State(self.exact_nonspam_row_budget)
        if transport is None:
            # Live path. Tests pass FakeTransport and do not enter here.
            self._transport: Transport = HttpxTransport(
                timeout=timeout, base_url=live_base_url
            )
            self._owns_transport = True
        else:
            self._transport = transport
            self._owns_transport = False

    @property
    def classification_profile(self) -> _classification_profiles.ClassificationProfile:
        """An explicit immutable capability; old unmanaged sources use legacy10."""
        return getattr(
            self, "_classification_profile", _classification_profiles.resolve_classification_profile()
        )

    @_contextmanager
    def _capture_classification_context(self, *, run_id: str) -> _Iterator[Any]:
        """Capture this run's vendor responses, sharing only copied contexts."""
        with _vendor_link_context.capture_scope(self, run_id=run_id) as capture:
            yield capture

    @staticmethod
    def _evaluate_legacy_reserve_floor(prior: Any, admitted: Any) -> tuple[int, bool]:
        floor = 0
        refused = False
        if isinstance(prior, int) and not isinstance(prior, bool):
            if prior > 0:
                floor = prior
            elif prior < 0:
                refused = True
        elif prior is not None and prior != 0:
            refused = True
        if admitted and floor == 0:
            refused = True
        return floor, refused



    def _ensure_exact_run_state(self) -> _exact_run.State:
        """Install an unmanaged constructor-equivalent State when absent.

        Taken under _state_lock. Legacy fields pre-populated by test harnesses
        or direct callers are preserved.
        """
        lock = getattr(self, "_state_lock", None)
        if lock is None:
            lock = _RLock()
            self._state_lock = lock
        with lock:
            state = getattr(self, "_exact_run_state_value", None)
            if not hasattr(self, "_exact_nonspam_budget_refused"):
                self._exact_nonspam_budget_refused = False
            if state is None:
                budget = max(0, int(getattr(self, "exact_nonspam_row_budget", 0) or 0))
                prior = getattr(self, "_exact_nonspam_rows_reserved", 0)
                admitted = getattr(self, "_admitted_exact_nonspam_hosts", None)
                floor, refused = self._evaluate_legacy_reserve_floor(prior, admitted)
                if refused:
                    self._exact_nonspam_budget_refused = True

                state = _exact_run.State(budget, legacy_reserve_floor=floor)
                self._exact_run_state_value = state
            for attr, default in (
                ("_exact_nonspam_reservations", {}),
                ("_exact_nonspam_rows_reserved", 0),
                ("_admitted_exact_nonspam_hosts", set()),
                ("_live_refdomains", {}),
            ):
                if not hasattr(self, attr):
                    setattr(self, attr, default.copy() if hasattr(default, "copy") else default)
            return state

    _get_exact_run_state = _ensure_exact_run_state

    @property
    def _exact_run_state(self) -> _exact_run.State:
        return self._ensure_exact_run_state()

    @_exact_run_state.setter
    def _exact_run_state(self, state: _exact_run.State) -> None:
        self._exact_run_state_value = state

    @property
    def _collection_request_attempts(self) -> int:
        """Private budget capability, shared with the actual retry loop."""
        return 1 + max(0, self._retries)

    @property
    def _collection_parallelism(self) -> int:
        """Private opt-in: unknown injected transports remain synchronous."""
        return (
            8
            if bool(
                getattr(
                    self._transport,
                    "supports_concurrent_requests",
                    False,
                )
            )
            else 1
        )

    @_contextmanager
    def _exact_run_scope(self, *, on: date, subjects: int) -> _Iterator[None]:
        """Collector-only renewal after preflight; never reset accounting."""
        with _exact_run.collection_scope(self, _api, on=on, subjects=subjects):
            yield

    def _prepare_exact_nonspam_preflight(self, **kwargs: Any) -> Callable[[bool], None]:
        """Private capture of this evaluation's unchanged exact-G reserve."""
        return _exact_run.prepare_preflight(self, **kwargs)

    @property
    def _exact_nonspam_bounded_cohort(self) -> bool:
        return self._ensure_exact_run_state().bounded

    def _exact_nonspam_cohort_accepted(self) -> bool:
        return _exact_run.bounded_accepted(self)

    def _exact_nonspam_diagnostics(self) -> dict[str, Any]:
        return _exact_run.diagnostics(self)

    @_contextmanager
    def _capture_collection_telemetry(
        self,
    ) -> _Iterator[list[RequestTelemetry]]:
        """Buffer charges and scope top-page reuse to this worker only."""
        buffer: list[RequestTelemetry] = []
        token: _Token[tuple[object, list[RequestTelemetry]] | None]
        token = _TELEMETRY_CAPTURE.set((self, buffer))
        reuse_token = _TOP_PAGES_REUSE.set((self, {}))
        try:
            yield buffer
        finally:
            _TOP_PAGES_REUSE.reset(reuse_token)
            _TELEMETRY_CAPTURE.reset(token)

    def _commit_collection_telemetry(
        self,
        entries: Sequence[RequestTelemetry],
    ) -> None:
        """Apply immutable charges atomically in coordinator-defined order."""
        _accounting.commit_collection_telemetry(self, entries)

    @_contextmanager
    def _collection_abort_scope(self, event: _Event) -> _Iterator[None]:
        """Share one cancellation signal across copied worker contexts."""
        token: _Token[tuple[object, _Event] | None]
        token = _COLLECTION_ABORT.set((self, event))
        try:
            yield
        finally:
            _COLLECTION_ABORT.reset(token)

    def _collection_abort_event(self) -> _Event | None:
        capture = _COLLECTION_ABORT.get()
        if capture is None or capture[0] is not self:
            return None
        return capture[1]

    def _abort_collection_wave(self, reason: str | None = None) -> None:
        event = self._collection_abort_event()
        if event is None:
            return
        abort_with_reason = getattr(event, "abort_with_reason", None)
        if callable(abort_with_reason):
            abort_with_reason(reason)
        else:
            event.set()

    def _check_collection_abort(self) -> None:
        event = self._collection_abort_event()
        if event is not None and event.is_set():
            raise _ConcurrentWorkCancelled(
                "Ahrefs collection cancelled after a sibling failure"
            )

    def close(self) -> None:
        closer = getattr(self._transport, "close", None)
        if self._owns_transport and callable(closer):
            closer()

    def domain_rating(
        self, target: str, *, on: date | str | None = None
    ) -> DomainRating:
        host, day = self._host_day(target, on)
        body = self._request(
            PATHS["domain-rating"],
            {"target": host, "date": day.isoformat()},
            cost_key="domain-rating",
            rows=1,
        )
        return parse_domain_rating(body, host, day)

    def backlink_stats(
        self,
        target: str,
        *,
        today: date | str | None = None,
        year_ago: date | str | None = None,
    ) -> BacklinkStatsPair:
        return _exact_run.backlink_stats(
            self, _api, target, today=today, year_ago=year_ago,
        )

    def organic_metrics(
        self, target: str, *, on: date | str | None = None
    ) -> OrganicMetrics:
        host, day = self._host_day(target, on)
        body = self._request(
            PATHS["metrics"],
            {"target": host, "date": day.isoformat(), "mode": "subdomains"},
            cost_key="metrics",
            rows=1,
        )
        return parse_organic_metrics(body, host, day)

    def homepage_url_rating(
        self, target: str, *, on: date | str | None = None
    ) -> HomepageUrlRating:
        host, day = self._host_day(target, on)
        page_limit = self._capped(self._row_limits.top_pages)
        pages_body = self._request(
            PATHS["top-pages"],
            {
                "target": host,
                "date": day.isoformat(),
                "limit": page_limit,
                "select": SELECT_TOP_PAGES,
            },
            cost_key="top-pages",
            rows=page_limit,
        )
        pages = inner_list(pages_body, "pages")
        ur, _url, matched = match_homepage(pages, host)
        need_history = not (matched and ur not in (None, 0, 0.0))
        history: list[Any] | None = None
        if need_history:
            hist_rows = self._capped(self._row_limits.url_rating_history)
            date_from = (day - timedelta(days=40)).isoformat()
            hist_body = self._request(
                PATHS["url-rating-history"],
                {
                    "target": f"https://{host}/",
                    "date_from": date_from,
                    "date_to": day.isoformat(),
                    "history_grouping": "monthly",
                },
                cost_key="url-rating-history",
                rows=hist_rows,
            )
            history = inner_list(hist_body, "url_ratings")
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
        page_limit = self._capped(requested)
        body = self._request(
            PATHS["all-backlinks"],
            {
                "target": host,
                "mode": "subdomains",
                "limit": page_limit,
                "select": SELECT_DOFOLLOW,
                "aggregation": "1_per_domain",
                "history": HISTORY_ACTIVE_ONLY,
            },
            cost_key="all-backlinks-dofollow",
            rows=page_limit,
        )
        rows = inner_list(body, "backlinks")
        return build_dofollow_sample(rows, host, requested_limit=requested)

    def organic_keywords(
        self,
        target: str,
        *,
        country: str,
        on: date | str | None = None,
        limit: int | None = None,
    ) -> tuple[OrganicKeyword, ...]:
        host, day = self._host_day(target, on)
        page_limit = self._capped(
            self._row_limits.organic_keywords if limit is None else limit
        )
        body = self._request(
            PATHS["organic-keywords"],
            {
                "target": host,
                "date": day.isoformat(),
                "country": country,
                "limit": page_limit,
                "select": SELECT_KEYWORDS,
                "order_by": ORDER_KEYWORDS,
            },
            cost_key="organic-keywords",
            rows=page_limit,
        )
        rows = _response.parse_organic_keyword_page(_api, body)
        if rows is None:
            raise SourceResponseError(
                "organic-keywords body is not an explicit keywords array of valid rows"
            )
        return tuple(parse_organic_keyword(row) for row in rows)

    def organic_competitors(
        self,
        target: str,
        *,
        country: str,
        on: date | str | None = None,
        limit: int | None = None,
    ) -> tuple[OrganicCompetitor, ...]:
        host, day = self._host_day(target, on)
        page_limit = self._capped(
            self._row_limits.organic_competitors if limit is None else limit
        )
        body = self._request(
            PATHS["organic-competitors"],
            {
                "target": host,
                "date": day.isoformat(),
                "mode": "subdomains",
                "country": country,
                "limit": page_limit,
                "select": SELECT_COMPETITORS,
            },
            cost_key="organic-competitors",
            rows=page_limit,
        )
        parsed = [
            parse_organic_competitor(row)
            for row in inner_list(body, "competitors")
        ]
        return sort_competitors(parsed)

    def top_pages(
        self,
        target: str,
        *,
        on: date | str | None = None,
        limit: int | None = None,
    ) -> tuple[TopPage, ...]:
        host, day = self._host_day(target, on)
        page_limit = self._capped(
            self._row_limits.top_pages if limit is None else limit
        )
        body = self._request(
            PATHS["top-pages"],
            {
                "target": host,
                "date": day.isoformat(),
                "limit": page_limit,
                "select": SELECT_TOP_PAGES,
            },
            cost_key="top-pages",
            rows=page_limit,
        )
        return tuple(
            parse_top_page(row) for row in inner_list(body, "pages")
        )

    def referring_domains(
        self,
        target: str,
        *,
        on: date | str | None = None,
        limit: int | None = None,
    ) -> tuple[ReferringDomain, ...]:
        host, day = self._host_day(target, on)
        requested = 250 if limit is None else limit
        page_limit = self._capped(requested)
        body = self._request(
            PATHS["refdomains"],
            {
                "target": host,
                "date": day.isoformat(),
                "mode": "subdomains",
                "limit": page_limit,
            },
            cost_key="refdomains",
            rows=page_limit,
            per_row=1,
        )
        return tuple(
            parse_referring_domain(row)
            for row in inner_list(body, "refdomains")
        )

    def exact_non_spam_refdomains(
        self,
        target: str,
        *,
        today: date | str | None = None,
        year_ago: date | str | None = None,
    ) -> ExactNonSpamRefdomains | None:
        """Exact current full-population non-spam referring domains, or None.

        Exact non-spam referring domains are required and policy forbids
        deriving it from the classification sample, so this enumerates the
        vendor's own refdomains list rather than estimating anything.

        It is the complement that is enumerated: ``backlinks-stats`` already
        returns an exact ``live_refdomains`` aggregate, so counting only the
        spam refdomains and subtracting costs a fraction of enumerating the
        non-spam ones, while the preflight reserve still assumes every
        refdomain could be spam.

        Returns ``None`` - never a partial count - unless the row budget is
        explicitly enabled, the aggregate was measured in this same
        collection and pagination proved its own completeness. Ordinary and
        direct callers reserve the whole aggregate. Managed large cohorts may
        instead use the same accepted preflight's hard row/attempt-unit envelope
        and withhold every cohort metric if that envelope is exhausted.
        ``year_ago`` is always ``None``: this endpoint takes no
        historical snapshot date, and a year-ago figure must not be inferred.

        Repeated reads reuse one completed attempt for that exact observation.
        Refresh after an attempt, overlapping reads and closed runs cannot
        authorize another enumeration. Only a new preflight-admitted collection
        renews run-scoped state; ledger and unit counters remain cumulative.
        """
        return _exact.exact_non_spam_refdomains(
            self, _api, target, today=today, year_ago=year_ago
        )

    def _exact_nonspam_budget(self) -> int:
        return _exact_run.budget(self)

    def _reserve_exact_nonspam_rows(self, host: str) -> bool:
        """Claim a subject under whole-aggregate or managed bounded admission.

        Ordinary concurrent subjects reserve the entire aggregate atomically.
        The managed fallback instead debits each transport attempt atomically;
        neither path refunds authority during the invocation.
        """
        return _exact.reserve_exact_nonspam_rows(self, host)

    def admit_exact_nonspam_cohort(self, hosts: Sequence[str]) -> bool:
        """Atomically admit all subjects, including managed bounded fallback.

        Ordinary and legacy paths reserve the whole aggregate. A large managed
        cohort can use only its accepted preflight capsule, debiting every
        attempt and requiring collection-level acceptance before application.
        """
        return _exact.admit_exact_nonspam_cohort(self, _api, hosts)

    def _record_exact_nonspam_budget_refusal(self) -> None:
        """Persist an aggregate-budget refusal as redacted, zero-unit telemetry."""
        _exact.record_budget_refusal(self, _api)

    def _record_exact_nonspam_refusal(self, status_code: int) -> None:
        """Persist a refused request as redacted, zero-unit telemetry."""
        _accounting.record_exact_refusal(self, _api, status_code)

    def _count_spam_refdomains(self, host: str) -> int | None:
        """Count spam refdomains by exhaustive keyset pagination, or fail.

        Cursors, ordering, progress and duplicate detection all use the exact
        raw vendor string, because ``where domain gt`` is compared by the
        vendor against its own value.  Normalizing before paging would move
        the cursor and silently skip every row between the raw and normalized
        forms.  Normalization is still applied, separately, to validate each
        row and to prove that no two raw domains collapse into one identity.

        The request sequence is bounded: at most the number of full pages the
        aggregate admits, then at most one short non-empty page, then exactly
        one empty page proving exhaustion.  Anything else - a non-empty page
        after a short one, an unparsable row, a repeated or non-increasing
        cursor, or more spam than the aggregate admits - returns ``None``.
        """
        return _exact.count_spam_refdomains(self, _api, host)

    def anchors(
        self,
        target: str,
        *,
        on: date | str | None = None,
        limit: int | None = None,
    ) -> tuple[AnchorRow, ...]:
        host, _day = self._host_day(target, on)
        page_limit = self._capped(
            self._row_limits.anchors if limit is None else limit
        )
        body = self._request(
            PATHS["anchors"],
            {
                "target": host,
                "mode": "subdomains",
                "limit": page_limit,
                "select": SELECT_ANCHORS,
                "history": HISTORY_ACTIVE_ONLY,
            },
            cost_key="anchors",
            rows=page_limit,
        )
        return tuple(parse_anchor(row) for row in inner_list(body, "anchors"))

    def limits_and_usage(self) -> LimitsAndUsage:
        from linkscope.sources._safe_diagnostics import balance_exception, parsed_balance

        self._balance_measurement_diagnostic = None
        try:
            body = self._request(
                PATHS["limits-and-usage"],
                {},
                cost_key=None,
                rows=0,
                charge=False,
            )
            usage = parse_limits_and_usage(body)
        except Exception as exc:
            self._balance_measurement_diagnostic = balance_exception(exc)
            raise
        self._balance_measurement_diagnostic = parsed_balance(body, usage.remaining)
        return usage

    def classification_backlinks(
        self,
        target: str,
        *,
        fields: Sequence[str] | None = None,
        limit: int | None = None,
    ) -> tuple[ClassificationBacklink, ...]:
        profile = _classification_profiles.profile_for_source(self)
        context_mode = profile.id == "vendor-context-v1"
        if context_mode and fields is not None and (type(fields) is not tuple or fields != profile.fields):
            raise ValueError("classification fields disagree with profile")
        host = normalize_host(target)
        wanted = profile.fields if context_mode else tuple(fields or CLASSIFICATION_FIELDS)
        requested = (
            self._row_limits.classification_donors if limit is None else limit
        )
        if requested <= 0:
            return ()
        page_limit = self._capped(requested)
        if context_mode:
            page_limit = min(page_limit, 100)
        if page_limit <= 0:
            return ()
        params = {
            "target": host,
            "mode": "subdomains",
            "limit": page_limit,
            "select": ",".join(wanted),
            "aggregation": "1_per_domain",
            "history": HISTORY_ACTIVE_ONLY,
        }
        body = self._request(
            PATHS["all-backlinks"], params,
            cost_key="all-backlinks-classification",
            rows=page_limit,
            per_row=len(wanted),
        )
        if context_mode:
            self._retain_classification_context(body, profile, host, params, page_limit)
        rows = inner_list(body, "backlinks")
        if context_mode:
            rows = [{name: row[name] for name in wanted if name in row} for row in rows]
        return tuple(
            parse_classification_backlink(row, wanted) for row in rows
        )

    def _retain_classification_context(
        self, body: Any, profile: _classification_profiles.ClassificationProfile,
        host: str, params: Mapping[str, Any], limit: int,
    ) -> None:
        capture = _vendor_link_context.current_capture(self)
        receipt = _vendor_link_context.response_receipt(
            body, profile=profile, subject=host, run_id=capture.run_id if capture is not None else None,
            endpoint=PATHS["all-backlinks"], params=params, limit=limit,
        )
        if capture is not None:
            capture.append(receipt)
        if receipt["outcome"] == "refused":
            raise SourceResponseError(f"classification context refused: {receipt['reason']}")

    def preflight(
        self,
        n_competitors: int,
        *,
        today: date | None = None,
        dept_daily_use: float = 0,
        reserve: str = "model",
    ) -> PreflightResult:
        profile = _classification_profiles.profile_for_source(self)
        require_competitor_count(n_competitors)
        usage = self.limits_and_usage()
        if usage.remaining is None:
            raise SourceError(
                "limits-and-usage is incomplete, cannot preflight"
            )
        on = today or self._today or date.today()
        # Function-local: a module-level import cycles through
        # linkscope.sources.base -> linkscope.sources -> this facade.
        from linkscope.preflight_evidence import exact_nonspam_reserve as _exact_nonspam_reserve

        report_units = estimate_collect_upper_units(
            n_competitors,
            self._plan,
            self._row_limits,
            field_cost_mode=self._field_cost_mode,
            classification_fields=profile.field_count,
        )
        report_units += _exact_nonspam_reserve(
            self.exact_nonspam_row_budget,
            domains=n_competitors + 1,
            row_cap=self._plan.row_cap,
            per_row_cost=self._per_row_table()[COST_KEY_REFDOMAINS_EXACT],
        )
        if reserve == "high":
            report_units = (report_units * 3 + 1) // 2
        result = preflight_may_start(
            usage.remaining,
            on,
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

    def _capped(self, requested: int) -> int:
        return apply_row_cap(max(0, requested), self._plan.row_cap)

    def _per_row_table(self) -> Mapping[str, int]:
        if self._field_cost_mode == "document":
            return DOCUMENT_PER_ROW
        return VENDOR_PER_ROW

    def _charge(
        self,
        cost_key: str,
        requested_rows: int,
        returned_rows: int,
        per_row: int | None = None,
        headers: Mapping[str, int | str] | None = None,
    ) -> None:
        _accounting.charge(
            self, _api, cost_key, requested_rows, returned_rows, per_row, headers
        )

    def _remaining_budget(self) -> float:
        return _request_policy.remaining_budget(self, _api)

    def _check_budget(self, point: str = "ahrefs:request") -> None:
        _request_policy.check_budget(self, _api, point)

    def _sleep_with_budget(self, requested: float) -> None:
        """Never let Retry-After or a configured pause cross a deadline."""
        _request_policy.sleep_with_budget(self, _api, requested)

    def _retry_wait(
        self,
        status: int | None,
        retry_after: float | None,
        attempt: int,
    ) -> float:
        return _request_policy.retry_wait(self, status, retry_after, attempt)

    def _request(
        self,
        path: str,
        params: Mapping[str, Any],
        *,
        cost_key: str | None,
        rows: int,
        per_row: int | None = None,
        charge: bool = True,
    ) -> Any:
        return _request_policy.request_with_reuse(
            self, _api, path, params,
            cost_key=cost_key, rows=rows, per_row=per_row, charge=charge,
        )

    def _consume_response(
        self,
        resp: Any,
        *,
        cost_key: str | None,
        rows: int,
        per_row: int | None,
        charge: bool,
    ) -> Any:
        """Decode a successful response and account only its observed rows.

        Header parsing also applies to free calls; body, header and accounting
        failures retain their original order. Retry/status policy stays in _request.
        """
        return _accounting.consume_response(
            self, _api, resp,
            cost_key=cost_key, rows=rows, per_row=per_row, charge=charge,
        )


def _as_json(resp: Any) -> Any:
    return _response.as_json(resp)


def _error_text(resp: Any) -> str:
    return _response.error_text(_api, resp)


def _returned_row_count(body: Any, cost_key: str) -> int:
    """Count observed result rows without treating a requested limit as fact."""
    return _response.returned_row_count(_api, body, cost_key)
