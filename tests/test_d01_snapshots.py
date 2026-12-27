"""D01 snapshot and one-attempt regressions through the real Ahrefs adapter.

Predicted baseline failures/preservations are stated per test. No live client,
private aggregate seeding, implementation-derived expected counts or execution
claim is involved. The transport refuses an unexpected extra exact request.
"""

from __future__ import annotations

from collections import deque
from datetime import date, timedelta
from threading import Event
from typing import Any

import pytest

from linkscope.pipeline.concurrency import ConcurrentWorkCancelled
from linkscope.sources import ahrefs as api
from linkscope.sources.ahrefs import AhrefsSource, HttpResponse, PATHS
from linkscope.sources.base import SourceHttpError, SourceTimeout
from tests.offline_ahrefs import DUMMY_API_KEY, block_sockets

DAY = date(2026, 9, 13)
HOST = "a.example"


def aggregate(value: Any) -> dict[str, Any]:
    return {"metrics": {"live": 20, "live_refdomains": value}}


class SnapshotTransport:
    def __init__(self, total: Any = 4, pages: tuple[Any, ...] = ()) -> None:
        self.on = DAY
        self.current: Any = aggregate(total)
        self.historical: Any = aggregate(2)
        self.pages = deque(pages)
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.exact_calls: list[dict[str, Any]] = []
        self.fail_date: str | None = None
        self.failure: BaseException = RuntimeError("synthetic aggregate interruption")

    def request(self, method, path, *, params=None, headers=None, timeout=None):
        del headers, timeout
        assert method == "GET"
        params = dict(params or {})
        self.calls.append((path, params))
        if path == PATHS["backlinks-stats"]:
            if params["date"] == self.fail_date:
                raise self.failure
            body = self.current if params["date"] == self.on.isoformat() else self.historical
        else:
            assert path == PATHS["refdomains"]
            assert params["history"] == "live" and params["select"] == "domain"
            self.exact_calls.append(params)
            assert self.pages, "unexpected second enumeration or extra page"
            body = self.pages.popleft()
            if isinstance(body, BaseException):
                raise body
            if isinstance(body, HttpResponse):
                return body
        return HttpResponse(status_code=200, body=body)


def source_for(transport: SnapshotTransport, *, budget: int = 10) -> AhrefsSource:
    return AhrefsSource(
        transport=transport, api_key=DUMMY_API_KEY, today=DAY,
        retries=0, clock=lambda: 0.0, exact_nonspam_row_budget=budget,
    )


@pytest.fixture(autouse=True)
def no_network():
    with block_sockets():
        yield


def test_default_off_never_starts_an_exact_attempt():
    """PRESERVE: no opt-in, no exact request, refusal or accounting mutation."""
    transport = SnapshotTransport()
    source = source_for(transport, budget=0)
    assert source.exact_non_spam_refdomains(HOST) is None
    assert transport.calls == [] and source.ledger == []


@pytest.mark.parametrize("raw, expected", [(0, 0), (4, 4), (4.0, 4), ("4", 4)])
def test_lossless_populations_and_zero_preserve_fresh_source_behavior(raw, expected):
    """PRESERVE: lossless dialects are valid; measured zero makes no listing call."""
    transport = SnapshotTransport(raw, ({"refdomains": []},))
    source = source_for(transport)
    pair = source.backlink_stats(HOST)
    assert pair.today.live_refdomains == expected
    result = source.exact_non_spam_refdomains(HOST)
    assert result is not None and result.current == expected and result.year_ago is None
    assert len(transport.exact_calls) == (0 if expected == 0 else 1)


@pytest.mark.parametrize("raw", [True, False, 1.5, -0.5, -1, float("nan"), float("inf"), None, "1.5"])
def test_invalid_raw_refresh_evicts_the_old_population(raw):
    """BASELINE FAIL: malformed current values leave the old count or are truncated."""
    transport = SnapshotTransport(4, ({"refdomains": []},))
    source = source_for(transport)
    source.backlink_stats(HOST)
    transport.current = aggregate(raw)
    pair = source.backlink_stats(HOST)
    if raw is True:
        assert pair.today.live_refdomains == 1  # ordinary metric compatibility
    assert HOST not in source._live_refdomains
    assert source.exact_non_spam_refdomains(HOST) is None
    assert transport.exact_calls == []


@pytest.mark.parametrize("body", [
    None, {}, {"metrics": {}}, {"metrics": {"live": 20}},
    {"error": None, "metrics": {"live": 20, "live_refdomains": 4}},
    {"errors": [], "metrics": {"live": 20, "live_refdomains": 4}},
])
def test_missing_or_error_current_envelope_cannot_reuse_history_or_old_cache(body):
    """BASELINE FAIL: neither a valid old count nor a valid year-ago count is current."""
    transport = SnapshotTransport(4, ({"refdomains": []},))
    source = source_for(transport)
    source.backlink_stats(HOST)
    transport.current = body
    source.backlink_stats(HOST)
    assert not source.admit_exact_nonspam_cohort([HOST])
    assert source.exact_non_spam_refdomains(HOST) is None
    assert transport.exact_calls == []


@pytest.mark.parametrize("current", [True, False])
def test_boolean_on_the_first_observation_is_not_an_exact_integer(current):
    """BASELINE FAIL for True; PRESERVE False absence, without relying on stale data."""
    transport = SnapshotTransport(current, ({"refdomains": []},))
    source = source_for(transport)
    source.backlink_stats(HOST)
    assert source.exact_non_spam_refdomains(HOST) is None
    assert transport.exact_calls == []


@pytest.mark.parametrize("at_current", [True, False], ids=["current", "history"])
def test_interrupted_refresh_invalidates_before_either_request(at_current):
    """BASELINE FAIL: exceptions used to leave an earlier successful host cache usable."""
    transport = SnapshotTransport(4, ({"refdomains": []},))
    source = source_for(transport)
    source.backlink_stats(HOST)
    transport.current = aggregate(9)
    transport.fail_date = (DAY if at_current else DAY - timedelta(days=365)).isoformat()
    with pytest.raises(RuntimeError) as raised:
        source.backlink_stats(HOST)
    assert raised.value is transport.failure
    assert HOST not in source._live_refdomains
    assert source.exact_non_spam_refdomains(HOST) is None
    assert transport.exact_calls == []


def test_new_date_is_not_a_new_direct_use_envelope():
    """BASELINE FAIL: a host-only cache ignored the requested snapshot date."""
    transport = SnapshotTransport(4, ({"refdomains": []},))
    source = source_for(transport)
    source.backlink_stats(HOST)
    tomorrow = DAY + timedelta(days=1)
    transport.on = tomorrow
    transport.current = aggregate(9)
    source.backlink_stats(HOST, today=tomorrow)
    assert source.exact_non_spam_refdomains(HOST, today=tomorrow) is None
    assert source.exact_non_spam_refdomains(HOST, today=DAY) is None
    assert transport.exact_calls == []


def test_repeated_normalized_read_reuses_exact_evidence_and_no_new_charge():
    """BASELINE FAIL: every read used to repeat the paid page sequence."""
    transport = SnapshotTransport(4, (
        {"refdomains": [{"domain": "spam.example"}]}, {"refdomains": []},
    ))
    source = source_for(transport)
    source.backlink_stats(HOST)
    first = source.exact_non_spam_refdomains(HOST)
    assert first is not None and first.current == 3
    before = (list(source.ledger), source.paid_calls, source.measured_units, source.requested_rows)
    assert source.exact_non_spam_refdomains("https://www.A.example/path") is first
    assert (source.ledger, source.paid_calls, source.measured_units, source.requested_rows) == before
    assert len(transport.exact_calls) == 2


@pytest.mark.parametrize("updated", [0, 2, 4, 9], ids=["zero", "smaller", "equal", "larger"])
def test_refresh_after_an_attempt_does_not_authorize_reenumeration(updated):
    """BASELINE FAIL: even equal totals do not prove the donor snapshot is unchanged."""
    transport = SnapshotTransport(4, ({"refdomains": []},))
    source = source_for(transport)
    source.backlink_stats(HOST)
    first = source.exact_non_spam_refdomains(HOST)
    assert first is not None and first.current == 4
    transport.current = aggregate(updated)
    source.backlink_stats(HOST)
    assert source.exact_non_spam_refdomains(HOST) is None
    assert not source.admit_exact_nonspam_cohort([HOST])
    assert len(transport.exact_calls) == 1


@pytest.mark.parametrize("status", [400, 404, 429, 500, 503])
def test_optional_http_refusal_is_terminal_for_this_attempt(status):
    """First-call PRESERVE; repeat BASELINE FAIL: no new request or duplicate refusal."""
    transport = SnapshotTransport(4, (HttpResponse(status_code=status, body={"error": "synthetic"}),))
    source = source_for(transport)
    source.backlink_stats(HOST)
    assert source.exact_non_spam_refdomains(HOST) is None
    ledger = list(source.ledger)
    assert source.exact_non_spam_refdomains(HOST) is None
    assert source.ledger == ledger and len(transport.exact_calls) == 1
    assert ledger[-1].failed and ledger[-1].measured_units == 0


@pytest.mark.parametrize("failure", [
    SourceTimeout("synthetic timeout"), ConcurrentWorkCancelled("synthetic cancellation"),
    RuntimeError("synthetic callback"), KeyboardInterrupt(), SystemExit(7),
])
def test_protected_exception_propagates_and_cannot_be_retried_by_reading(failure):
    """First-call PRESERVE; repeat BASELINE FAIL: terminal errors retain identity."""
    transport = SnapshotTransport(4, (failure,))
    source = source_for(transport)
    source.backlink_stats(HOST)
    for _ in range(2):
        with pytest.raises(type(failure)) as raised:
            source.exact_non_spam_refdomains(HOST)
        assert raised.value is failure
    assert len(transport.exact_calls) == 1


@pytest.mark.parametrize("status", [401, 403])
def test_credentials_stay_systemic_and_do_not_create_a_second_attempt(status):
    """First-call PRESERVE; repeat BASELINE FAIL, with no swallowed credential error."""
    transport = SnapshotTransport(4, (HttpResponse(status_code=status, body={"error": "synthetic"}),))
    source = source_for(transport)
    source.backlink_stats(HOST)
    with pytest.raises(SourceHttpError) as first:
        source.exact_non_spam_refdomains(HOST)
    with pytest.raises(SourceHttpError) as second:
        source.exact_non_spam_refdomains(HOST)
    assert second.value is first.value and second.value.status_code == status
    assert len(transport.exact_calls) == 1


def test_cached_result_does_not_bypass_cancellation():
    """PRESERVE abort propagation; the new cache must not weaken it."""
    transport = SnapshotTransport(4, ({"refdomains": []},))
    source = source_for(transport)
    source.backlink_stats(HOST)
    assert source.exact_non_spam_refdomains(HOST).current == 4
    cancelled = Event()
    cancelled.set()
    with source._collection_abort_scope(cancelled):
        with pytest.raises(ConcurrentWorkCancelled):
            source.exact_non_spam_refdomains(HOST)
    assert len(transport.exact_calls) == 1


def test_facade_parser_is_still_late_bound(monkeypatch):
    """PRESERVE: a facade hook replaced after construction still sees both pages."""
    transport = SnapshotTransport(4, (
        {"refdomains": [{"domain": "spam.example"}]}, {"refdomains": []},
    ))
    source = source_for(transport)
    source.backlink_stats(HOST)
    parser = api._parse_exact_refdomain_page
    seen = []

    def parse(body):
        seen.append(body)
        return parser(body)

    monkeypatch.setattr(api, "_parse_exact_refdomain_page", parse)
    result = source.exact_non_spam_refdomains(HOST)
    assert result is not None and result.current == 3
    assert len(seen) == 2
