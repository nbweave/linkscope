"""Exact-G admission and bounded spam-complement enumeration for Ahrefs.

The source lock protects snapshot-backed reservations and one work claim per
host. No lock is held over a transport call. Existing facade delegates remain
late-bound; request policy, parsing and cumulative telemetry keep their owners.
"""

from __future__ import annotations

from datetime import date
from types import ModuleType
from typing import TYPE_CHECKING, Any, Sequence

from linkscope.sources import _ahrefs_accounting as _accounting
from linkscope.sources import _exact_run as _run

if TYPE_CHECKING:
    from linkscope.sources.ahrefs import AhrefsSource
    from linkscope.sources.base import ExactNonSpamRefdomains


def spam_refdomains_where(api: ModuleType, cursor: str | None) -> str:
    """Serialize the spam-only filter without normalizing a vendor cursor."""
    spam_only: dict[str, Any] = {"field": "is_spam", "is": ["eq", True]}
    if cursor is None:
        return api.json.dumps(spam_only, separators=(",", ":"))
    after: dict[str, Any] = {"field": "domain", "is": ["gt", cursor]}
    return api.json.dumps(
        {"and": [spam_only, after]},
        separators=(",", ":"),
    )


def exact_page_advances(
    api: ModuleType,
    page: Sequence[str],
    *,
    cursor: str | None,
    seen_raw: set[str],
    seen_identity: set[str],
) -> bool:
    """Check vendor ordering separately from normalized identity uniqueness."""
    if cursor is not None and page[0] <= cursor:
        return False
    if any(later <= earlier for earlier, later in zip(page, page[1:])):
        return False
    if not seen_raw.isdisjoint(page):
        return False
    identities = [api.normalize_host(raw) for raw in page]
    if len(set(identities)) != len(identities):
        return False
    if not seen_identity.isdisjoint(identities):
        return False
    seen_identity.update(identities)
    return True


def _claim_exact_work(
    self: AhrefsSource,
    host: str,
    day: date,
) -> tuple[bool, _run.State | None, _run.Snapshot | None, _run.Work | None, ExactNonSpamRefdomains | None]:
    """Acquire work claim under lock or return cached result.

    Returns (is_cache_hit, state, proof, work, cached_result).
    """
    with self._state_lock:
        state = self._ensure_exact_run_state()
        if self._exact_nonspam_budget_refused:
            return False, None, None, None, None
        proof = _run.snapshot(self, state, host, on=day)
        if proof is None or not self._reserve_exact_nonspam_rows(host):
            return False, None, None, None, None
        if _run.snapshot(self, state, host, on=day) is not proof:
            return False, None, None, None, None
        work = state.work.get(host)
        if work is not None:
            if work.snapshot is not proof or work.running:
                return True, None, None, None, None
            # A cache hit is not another provider response or ledger entry,
            # but it must still respect the active abort/deadline guards.
            self._check_budget("ahrefs:exact-cache")
            if work.error is not None:
                raise work.error
            return True, None, None, None, work.result
        work = _run.Work(proof)
        state.work[host] = work
        state.operations += 1
        return False, state, proof, work, None


def _execute_exact_spam_read(
    self: AhrefsSource,
    api: ModuleType,
    host: str,
    proof: _run.Snapshot,
) -> ExactNonSpamRefdomains | None:
    """Execute spam enumeration or return zero-count result."""
    if proof.total == 0:
        return api.ExactNonSpamRefdomains(
            target=host, current=0, year_ago=None, source="ahrefs",
        )
    try:
        spam = self._count_spam_refdomains(host)
    except _run.EnvelopeRefused:
        spam = None
    except api.SourceHttpError as exc:
        _run.note(self, "http_refused", host=host, status=exc.status_code)
        # Preserve optional HTTP refusal and systemic credential
        # propagation. No retry is created by a subsequent read.
        if exc.status_code in api._CREDENTIAL_STATUS:
            raise
        if not getattr(exc, "_exact_nonspam_fee_recorded", False):
            self._record_exact_nonspam_refusal(exc.status_code)
        spam = None
    if type(spam) is int and 0 <= spam <= proof.total:
        self._check_collection_abort()
        return api.ExactNonSpamRefdomains(
            target=host, current=proof.total - spam,
            year_ago=None, source="ahrefs",
        )
    return None


def _finish_exact_work(
    self: AhrefsSource,
    state: _run.State,
    host: str,
    day: date,
    proof: _run.Snapshot,
    work: _run.Work,
    result: ExactNonSpamRefdomains | None,
) -> None:
    """Complete work claim under lock, committing result if valid."""
    with self._state_lock:
        if (
            work.error is None and not self._exact_nonspam_budget_refused
            and _run.snapshot(self, state, host, on=day) is proof
            and self._exact_nonspam_rows_reserved <= self._exact_nonspam_budget()
        ):
            work.result = result
        work.running = False
        if state.managed and len(state.diagnostic_outcomes) < 64:
            state.diagnostic_outcomes[host] = None if work.result is None else work.result.current
        state.operations -= 1


def exact_non_spam_refdomains(
    self: AhrefsSource,
    api: ModuleType,
    target: str,
    *,
    today: date | str | None = None,
    year_ago: date | str | None = None,
) -> ExactNonSpamRefdomains | None:
    """Use each host's admitted request graph at most once in this run.

    Repeated reads return its immutable result (or terminal failure), not a
    second enumeration. A simultaneous/reentrant read returns no evidence;
    waiting there could deadlock a caller's own transport callback. Refreshing
    an attempted host cannot buy another attempt with the same reservation.
    """
    del year_ago
    if self._exact_nonspam_budget() <= 0:
        return None
    self._check_collection_abort()
    host, day = self._host_day(target, today)
    if not host:
        return None
    cached, state, proof, work, result = _claim_exact_work(self, host, day)
    if cached:
        return result
    if work is None or state is None or proof is None:
        return None

    try:
        with _run.work_scope(self, state, host, work):
            result = _execute_exact_spam_read(self, api, host, proof)
    except BaseException as exc:
        work.error = exc
        raise
    finally:
        _finish_exact_work(self, state, host, day, proof, work, result)
    return work.result


def _reserve_unique_hosts(self: AhrefsSource, hosts: Sequence[str]) -> bool:
    """Authoritative reservation delegate preserving the late-bound module seam."""
    return _run.reserve_unique_hosts(self, hosts)



def reserve_exact_nonspam_rows(self: AhrefsSource, host: str) -> bool:
    """Reserve the whole subject aggregate under the source's existing lock."""
    with self._state_lock:
        if self._exact_nonspam_budget() <= 0 or self._exact_nonspam_budget_refused:
            return False
        if host not in self._live_refdomains:
            # Preserve the ordinary absence path for a direct single read.
            return False
        return _reserve_unique_hosts(self, [host])


def admit_exact_nonspam_cohort(
    self: AhrefsSource, api: ModuleType, hosts: Sequence[str]
) -> bool:
    """Normalize a unique cohort and reserve it atomically, without refunds."""
    with self._state_lock:
        if self._exact_nonspam_budget() <= 0 or self._exact_nonspam_budget_refused:
            return False
        normalized: list[str] = []
        for raw_host in hosts:
            h = api.normalize_host(raw_host)
            if not h:
                self._record_exact_nonspam_budget_refusal()
                return False
            normalized.append(h)
        if _run.admit_bounded(self, normalized):
            return True
        return _reserve_unique_hosts(self, normalized)


def record_budget_refusal(self: AhrefsSource, api: ModuleType) -> None:
    """Latch admission closed before publishing its single refusal record."""
    with self._state_lock:
        if self._exact_nonspam_budget_refused or not _run.usable(self, self._ensure_exact_run_state()):
            return
        self._exact_nonspam_budget_refused = True
        _accounting.record_budget_refusal(self, api)


def _advance_spam_page(
    api: ModuleType,
    body: Any,
    *,
    request_rows: int,
    total: int,
    sequence: Any,
    seen_raw: set[str],
    seen_identity: set[str],
    cursor: str | None,
) -> tuple[bool, bool, str | None]:
    """Validate and advance one spam keyset page.

    Returns (is_valid, is_terminal, new_cursor).
    """
    page = api._parse_exact_refdomain_page(body)
    if page is None or len(page) > request_rows:
        return False, False, None
    if not page:
        return True, True, cursor
    if not sequence.accept(len(page)):
        return False, False, None
    if not api._exact_page_advances(
        page,
        cursor=cursor,
        seen_raw=seen_raw,
        seen_identity=seen_identity,
    ):
        return False, False, None
    seen_raw.update(page)
    if len(seen_raw) > total:
        return False, False, None
    return True, False, page[-1]


def _page_rows(self: AhrefsSource, api: ModuleType, state: _run.State) -> int:
    if state.bounded and state.capsule is not None:
        cap = state.capsule.envelope.row_cap
        return min(api.REFDOMAINS_EXACT_PAGE_ROWS, cap) if cap is not None else api.REFDOMAINS_EXACT_PAGE_ROWS
    return self._capped(api.REFDOMAINS_EXACT_PAGE_ROWS)


def count_spam_refdomains(self: AhrefsSource, api: ModuleType, host: str) -> int | None:
    """Enumerate raw keyset pages within one immutable aggregate-backed claim."""
    work = _run.current_work(self, host)
    if work is None:
        return None
    state = self._ensure_exact_run_state()
    page_rows = _page_rows(self, api, state)
    if page_rows <= 0:
        return None
    total = work.snapshot.total
    sequence = api._ExactPageSequence(
        page_rows=page_rows,
        full_pages_allowed=-(-total // page_rows),
    )
    seen_raw: set[str] = set()
    seen_identity: set[str] = set()
    cursor: str | None = None
    while True:
        self._check_collection_abort()
        if _run.current_work(self, host) is not work:
            return None
        # Never ask for more than the immutable aggregate remainder. The final
        # one-row probe is retained; a non-empty contradictory probe fails.
        remaining_total = total - len(seen_raw)
        request_rows = min(page_rows, max(1, remaining_total))
        if state.bounded:
            request_rows = _run.page_grant(self, 1 if sequence.short_page_seen else request_rows)
            if request_rows <= 0:
                return None
        body = self._request(
            api.PATHS["refdomains"],
            {
                "target": host,
                "mode": "subdomains",
                "history": "live",
                "select": api.SELECT_REFDOMAINS_EXACT,
                "order_by": api.ORDER_REFDOMAINS_EXACT,
                "where": api._spam_refdomains_where(cursor),
                "limit": request_rows,
            },
            cost_key=api.COST_KEY_REFDOMAINS_EXACT,
            rows=request_rows,
            per_row=(state.capsule.envelope.price if state.bounded and state.capsule is not None
                     else self._per_row_table()[api.COST_KEY_REFDOMAINS_EXACT]),
        )
        self._check_collection_abort()
        if _run.current_work(self, host) is not work:
            return None
        valid, terminal, cursor = _advance_spam_page(
            api,
            body,
            request_rows=request_rows,
            total=total,
            sequence=sequence,
            seen_raw=seen_raw,
            seen_identity=seen_identity,
            cursor=cursor,
        )
        if not valid:
            _run.note(self, "invalid_page", host=host)
            return None
        if terminal:
            return len(seen_raw)
