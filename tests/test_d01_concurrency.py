"""D01 deterministic concurrency falsifiers, using production entrypoints.

Events/barriers, not sleeps, control the contested boundaries. Every worker is
released and joined in finally. The fixtures are independently specified fake
responses from the other D01 test files, never production-state oracles.
"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest

from linkscope.pipeline.concurrency import ConcurrentWorkCancelled
from linkscope.pipeline.status import ResultStatus
from linkscope.sources.ahrefs import PATHS
from linkscope.sources.base import SourceError, SourceTimeout
from tests.offline_ahrefs import block_sockets
from tests.test_d01_lifecycle import (
    CLIENT, CollectionTransport, assert_exact, run, settings,
    source_for as collection_source,
)
from tests.test_d01_snapshots import (
    DAY, HOST, SnapshotTransport, aggregate, source_for,
)

WAIT = 10


@pytest.fixture(autouse=True)
def no_network():
    with block_sockets():
        yield


def test_concurrent_overlapping_cohorts_reserve_the_unique_union():
    """BASELINE FAIL: shared B was double-counted, so one valid cohort was refused."""
    transport = SnapshotTransport()
    source = source_for(transport)
    for host, total in [("a.example", 4), ("b.example", 3), ("c.example", 2)]:
        transport.current = aggregate(total)
        source.backlink_stats(host)
    ready = Barrier(2)

    def admit(hosts):
        ready.wait(timeout=WAIT)
        return source.admit_exact_nonspam_cohort(hosts)

    with ThreadPoolExecutor(max_workers=2) as pool:
        left = pool.submit(admit, ["a.example", "b.example"])
        right = pool.submit(admit, ["b.example", "c.example"])
        assert left.result(timeout=WAIT) is True
        assert right.result(timeout=WAIT) is True
    assert source._exact_nonspam_rows_reserved == 9
    assert source._admitted_exact_nonspam_hosts == {"a.example", "b.example", "c.example"}
    assert transport.exact_calls == []


def test_concurrent_same_host_read_does_not_launch_a_second_enumeration():
    """BASELINE FAIL: both callers traversed the paid endpoint; one claim must win."""
    transport = SnapshotTransport(4, ({"refdomains": []},))
    source = source_for(transport)
    source.backlink_stats(HOST)
    entered, release = Event(), Event()
    original = transport.request

    def hold(method, path, **kwargs):
        if path == PATHS["refdomains"]:
            entered.set()
            assert release.wait(timeout=WAIT), "test did not release the exact request"
        return original(method, path, **kwargs)

    transport.request = hold
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(source.exact_non_spam_refdomains, HOST)
        try:
            assert entered.wait(timeout=WAIT)
            second = pool.submit(source.exact_non_spam_refdomains, "https://www.A.example/x")
            assert second.result(timeout=WAIT) is None
        finally:
            release.set()
        result = first.result(timeout=WAIT)
    assert result is not None and result.current == 4
    assert source.exact_non_spam_refdomains(HOST) is result
    assert len(transport.exact_calls) == 1


def test_reentrant_exact_read_from_transport_callback_fails_closed_without_deadlock():
    """BASELINE FAIL: recursive reading minted another paid request graph."""
    transport = SnapshotTransport(4, ({"refdomains": []},))
    source = source_for(transport)
    source.backlink_stats(HOST)
    original = transport.request
    nested = []

    def reenter(method, path, **kwargs):
        if path == PATHS["refdomains"]:
            transport.request = original
            nested.append(source.exact_non_spam_refdomains(HOST))
        return original(method, path, **kwargs)

    transport.request = reenter
    result = source.exact_non_spam_refdomains(HOST)
    assert result is not None and result.current == 4
    assert nested == [None] and len(transport.exact_calls) == 1


def test_refresh_during_inflight_page_invalidates_result_and_stops_next_page():
    """BASELINE FAIL: the old enumeration continued after its aggregate changed."""
    transport = SnapshotTransport(4, ({"refdomains": [{"domain": "spam.example"}]},))
    source = source_for(transport)
    source.backlink_stats(HOST)
    entered, release = Event(), Event()
    original = transport.request

    def hold(method, path, **kwargs):
        if path == PATHS["refdomains"]:
            entered.set()
            assert release.wait(timeout=WAIT)
        return original(method, path, **kwargs)

    transport.request = hold
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(source.exact_non_spam_refdomains, HOST)
        try:
            assert entered.wait(timeout=WAIT)
            transport.current = aggregate(9)
            source.backlink_stats(HOST)
        finally:
            release.set()
        assert first.result(timeout=WAIT) is None
    assert source.exact_non_spam_refdomains(HOST) is None
    assert not source.admit_exact_nonspam_cohort([HOST])
    assert len(transport.exact_calls) == 1
    assert transport.exact_calls[0]["limit"] == 4


def test_overlapping_aggregate_read_and_collection_cannot_replace_inflight_evidence():
    """BASELINE FAIL: a new collect could reset/use state while a prior read was pending."""
    transport = CollectionTransport()
    source = collection_source(transport)
    entered, release = Event(), Event()

    def hold(path, params):
        if path == PATHS["backlinks-stats"] and params.get("date") == DAY.isoformat():
            entered.set()
            assert release.wait(timeout=WAIT)

    transport.before = hold
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(source.backlink_stats, CLIENT)
        try:
            assert entered.wait(timeout=WAIT)
            before = len(transport.calls)
            with pytest.raises(SourceError, match="overlapping"):
                source.backlink_stats(CLIENT)
            refused = run(source, form=settings(preflight_unknown="skip"))
            assert refused.status is ResultStatus.FAILED
            assert refused.failure == "incomplete"
            assert len(transport.calls) == before
        finally:
            release.set()
        assert first.result(timeout=WAIT).today.live_refdomains == 2
    transport.before = None
    assert_exact(run(source), 2)


def test_concurrent_collections_on_one_instance_refuse_only_the_second_run():
    """BASELINE FAIL: overlapping collections shared/overwrote paid authority and caches."""
    transport = CollectionTransport()
    source = collection_source(transport)
    entered, release = Event(), Event()

    def hold(path, params):
        if path == PATHS["domain-rating"] and params.get("target") == CLIENT:
            entered.set()
            assert release.wait(timeout=WAIT)

    transport.before = hold
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(run, source, form=settings(preflight_unknown="skip"))
        try:
            assert entered.wait(timeout=WAIT)
            before = len(transport.calls)
            refused = run(source, form=settings(preflight_unknown="skip"))
            assert refused.status is ResultStatus.FAILED
            assert "active collection" in (refused.error or "")
            assert len(transport.calls) == before
        finally:
            release.set()
        assert_exact(first.result(timeout=WAIT), 2)
    assert len(transport.exact_calls) == 4
    transport.before = None
    assert_exact(run(source), 2)
    assert len(transport.exact_calls) == 8


def test_reentrant_public_collect_does_not_reset_its_parent_run():
    """BASELINE FAIL: a nested collection reused the parent's mutable exact state."""
    transport = CollectionTransport()
    source = collection_source(transport)
    nested = []

    def reenter(path, params):
        if path == PATHS["domain-rating"]:
            transport.before = None
            nested.append(run(source, form=settings(preflight_unknown="skip")))

    transport.before = reenter
    assert_exact(run(source, form=settings(preflight_unknown="skip")), 2)
    assert len(nested) == 1 and nested[0].status is ResultStatus.FAILED
    assert len(transport.exact_calls) == 4


def test_cancel_after_first_page_never_requests_the_terminal_probe_or_retries():
    """PRESERVE cancellation; BASELINE FAIL after clearing it allowed paid re-enumeration."""
    transport = SnapshotTransport(4, ({"refdomains": [{"domain": "spam.example"}]},))
    source = source_for(transport)
    source.backlink_stats(HOST)
    cancelled = Event()
    original = transport.request

    def cancel_after_response(method, path, **kwargs):
        response = original(method, path, **kwargs)
        if path == PATHS["refdomains"]:
            cancelled.set()
        return response

    transport.request = cancel_after_response
    with source._collection_abort_scope(cancelled):
        with pytest.raises(ConcurrentWorkCancelled):
            source.exact_non_spam_refdomains(HOST)
        cancelled.clear()
        with pytest.raises(ConcurrentWorkCancelled):
            source.exact_non_spam_refdomains(HOST)
    assert len(transport.exact_calls) == 1
    assert source._exact_nonspam_rows_reserved == 4


def test_cached_result_keeps_the_existing_report_deadline_guard():
    """PRESERVE: a local exact hit does not bypass the source wall-clock ceiling."""
    transport = SnapshotTransport(4, ({"refdomains": []},))
    source = source_for(transport)
    source.backlink_stats(HOST)
    assert source.exact_non_spam_refdomains(HOST).current == 4
    source._clock = lambda: 10_000.0
    with pytest.raises(SourceTimeout):
        source.exact_non_spam_refdomains(HOST)
    assert len(transport.exact_calls) == 1
