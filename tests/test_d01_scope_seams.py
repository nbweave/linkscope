"""D01 public-wrapper and escaped-context regressions; never use live I/O.

Each test states its baseline prediction. No private lifecycle is invoked,
no aggregate is hand-seeded, and no expected value is computed by the code
under test. The transport helpers supply only independent synthetic inputs.
"""

from __future__ import annotations

from contextvars import copy_context
from dataclasses import replace
from datetime import timedelta

import pytest

from linkscope.modules.collect import collect
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.status import ResultStatus
from linkscope.sources import ahrefs
from linkscope.sources.ahrefs import AhrefsSource, PATHS
from linkscope.sources.base import SourceError
from tests.offline_ahrefs import DUMMY_API_KEY, block_sockets
from tests.test_d01_lifecycle import (
    CLIENT, DAY, RIVALS, CollectionTransport, assert_exact, run, settings, source_for,
)


@pytest.fixture(autouse=True)
def no_network():
    with block_sockets():
        yield


def test_escaped_worker_context_cannot_read_or_overwrite_a_later_run():
    """BASELINE FAIL: an old context had no run identity or closed-state guard."""
    transport = CollectionTransport()
    source = source_for(transport)
    contexts = []

    def remember_context(path, params):
        if path == PATHS["domain-rating"] and not contexts:
            contexts.append(copy_context())

    transport.before = remember_context
    assert_exact(run(source), 2)
    assert len(contexts) == 1
    stale = contexts[0]

    def assert_stale_is_inert():
        before = len(transport.calls)
        assert stale.run(source.exact_non_spam_refdomains, CLIENT, today=DAY) is None
        with pytest.raises(SourceError, match="overlapping Ahrefs aggregate"):
            stale.run(source.backlink_stats, CLIENT, today=DAY)
        assert len(transport.calls) == before

    # Closing a collection revokes its context even before the next run exists.
    assert_stale_is_inert()

    def probe_during_next_run(path, params):
        if path == PATHS["domain-rating"]:
            assert_stale_is_inert()

    transport.before = probe_during_next_run
    assert_exact(run(source), 2)
    assert len(transport.exact_calls) == 8


@pytest.mark.parametrize("budget", [0, 10], ids=["default-off", "explicit-exact"])
def test_named_pipeline_source_is_fresh_but_cached_resume_mints_no_source(
    tmp_path, monkeypatch, budget,
):
    """PRESERVE: named runs construct fresh sources; an accepted cached run does not."""
    instances = []
    constructor_options = []

    class OfflineAhrefs(AhrefsSource):
        def __init__(self, **kwargs):
            transport = CollectionTransport()
            super().__init__(
                transport=transport, api_key=DUMMY_API_KEY, today=DAY,
                retries=0, sleep=lambda _seconds: None, clock=lambda: 0.0,
                **kwargs,
            )
            instances.append(self)
            constructor_options.append(dict(kwargs))

    monkeypatch.setattr(ahrefs, "AhrefsSource", OfflineAhrefs)
    form = settings(exact_nonspam_row_budget=budget)
    for directory in ("first", "second"):
        result = run_pipeline(
            CLIENT, list(RIVALS), form, source="ahrefs", outdir=tmp_path / directory,
            stop_after="collect",
        )
        assert result.status is not ResultStatus.FAILED
        assert result.ran == ("collect",)
    assert len(instances) == 2 and instances[0] is not instances[1]
    expected_options = {} if budget == 0 else {"exact_nonspam_row_budget": budget}
    assert constructor_options == [expected_options, expected_options]
    for source in instances:
        assert source.exact_nonspam_row_budget == budget
        assert len(source._transport.exact_calls) == (0 if budget == 0 else 4)
    resumed = run_pipeline(
        CLIENT, list(RIVALS), form, source="ahrefs", outdir=tmp_path / "first",
        stop_after="collect",
    )
    assert resumed.status is not ResultStatus.FAILED
    assert resumed.ran == () and "collect" in resumed.skipped
    assert len(instances) == 2


def test_candidate_approval_proxy_closes_scope_without_admitting_subjects():
    """Approval boundary PRESERVE; BASELINE FAIL on stale exact authority afterward."""
    transport = CollectionTransport()
    source = source_for(transport)
    assert_exact(run(source), 2)
    before = len(transport.calls)
    automatic = collect(
        CLIENT, None, settings=settings(), source=source, ahrefs_date=DAY,
    )
    assert automatic.document is None and automatic.failure == "competitor_approval"
    assert all(path in {PATHS["limits-and-usage"], PATHS["organic-competitors"]}
               for path, _params in transport.calls[before:])
    assert len(transport.exact_calls) == 4
    assert source.exact_non_spam_refdomains(CLIENT) is None
    assert_exact(run(source), 2)
    assert len(transport.exact_calls) == 8


@pytest.mark.parametrize("mutation", [
    {"target": "wrong.example"},
    {"on": DAY + timedelta(days=1)},
    {"live_refdomains": True},
], ids=["wrong-host", "wrong-day", "coerced-boolean"])
def test_late_bound_aggregate_parser_cannot_publish_a_mismatched_proof(monkeypatch, mutation):
    """BASELINE FAIL: bad current evidence could update or retain the host-only cache."""
    transport = CollectionTransport()
    source = source_for(transport)
    source.backlink_stats(CLIENT, today=DAY)
    original = ahrefs.parse_backlink_stats
    observed = []

    def parse(body, host, on):
        row = original(body, host, on)
        if on == DAY:
            observed.append(on)
            return replace(row, **mutation)
        return row

    monkeypatch.setattr(ahrefs, "parse_backlink_stats", parse)
    source.backlink_stats(CLIENT, today=DAY)
    assert observed == [DAY]
    assert source.exact_non_spam_refdomains(CLIENT, today=DAY) is None
    assert transport.exact_calls == []
