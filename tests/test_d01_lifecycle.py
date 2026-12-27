"""D01 collection lifetime and run-ledger regressions (all checks unexecuted here).

Use public collect/run_pipeline, synthetic transport and a socket block. No
run scope is opened directly by these tests and no aggregate cache is seeded.
Baseline predictions distinguish corrected behavior from protected contracts.
"""

from __future__ import annotations

from datetime import date, timedelta
from threading import RLock
from typing import Any

import pytest

from linkscope.collect import engine
from linkscope.modules import collect as facade
from linkscope.modules.collect import collect
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.status import ResultStatus
from linkscope.sources.ahrefs import AhrefsSource, COST_KEY_REFDOMAINS_EXACT, HttpResponse, PATHS
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import DUMMY_API_KEY, FakeTransport, block_sockets

DAY = date(2026, 9, 13)
CLIENT = "client.example"
RIVALS = ("rival-a.example", "rival-b.example", "rival-c.example")
METRIC = "referring_domains_non_spam"


class CollectionTransport:
    def __init__(self, *, total: Any = 2, parallel: bool = False) -> None:
        self.total = total
        self.supports_concurrent_requests = parallel
        self.fallback = FakeTransport.for_case("healthy")
        self.lock = RLock()
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.exact_calls: list[str] = []
        self.failure: tuple[str, str, int] | None = None
        self.before = None

    def request(self, method, path, *, params=None, headers=None, timeout=None):
        params = dict(params or {})
        host = params.get("target")
        with self.lock:
            self.calls.append((path, params))
        before = self.before
        if before is not None:
            before(path, params)
        if self.failure is not None and (path, host) == self.failure[:2]:
            return HttpResponse(status_code=self.failure[2], body={"error": "synthetic refusal"})
        if path == PATHS["backlinks-stats"]:
            return HttpResponse(status_code=200, body={
                "metrics": {"live": 20, "live_refdomains": self.total},
            })
        if path == PATHS["refdomains"] and "where" in params:
            with self.lock:
                self.exact_calls.append(host)
            return HttpResponse(status_code=200, body={"refdomains": []})
        with self.lock:
            return self.fallback.request(
                method, path, params=params, headers=headers, timeout=timeout,
            )


def settings(**overrides):
    result = {
        "geo": "tier1", "vertical": "standard", "currency": "USD", "country_code": "US",
        "monotonicity": True,
        "backlink_sample_limit": 100, "top_pages_limit": 25, "organic_keywords_limit": 25,
        "preflight_unknown": "require", "remaining_units": 1_000_000_000,
    }
    result.update(overrides)
    return result


def source_for(transport: CollectionTransport, *, budget: int = 10) -> AhrefsSource:
    return AhrefsSource(
        transport=transport, api_key=DUMMY_API_KEY, exact_nonspam_row_budget=budget,
        today=DAY, retries=0, sleep=lambda _seconds: None, clock=lambda: 0.0,
    )


def run(source, *, on=DAY, form=None, **kwargs):
    return collect(
        CLIENT, list(RIVALS), settings=settings() if form is None else form,
        source=source, ahrefs_date=on, **kwargs,
    )


def profiles(result):
    assert result.status is not ResultStatus.FAILED
    assert result.document is not None
    return [result.document["client"], *result.document["competitors"]]


def assert_exact(result, expected):
    rows = profiles(result)
    assert [row["domain"] for row in rows] == [CLIENT, *RIVALS]
    for row in rows:
        metric = row["metrics"][METRIC]
        assert metric["available"] is True and metric["value"] == expected
        assert metric["basis"] == "exact_population"
        assert METRIC + "_year_ago" not in row["metrics"]


@pytest.fixture(autouse=True)
def no_network():
    with block_sockets():
        yield


@pytest.mark.parametrize("parallel", [False, True], ids=["serial", "copied-worker-contexts"])
def test_refused_run_then_authorized_run_has_fresh_exact_state_not_fresh_counters(parallel):
    """BASELINE FAIL: the first collection's sticky refusal poisoned the second."""
    transport = CollectionTransport(total=4, parallel=parallel)
    source = source_for(transport)
    refused = run(source)
    assert all(METRIC not in row["metrics"] for row in profiles(refused))
    assert transport.exact_calls == [CLIENT, *RIVALS[:2]]
    assert sum(params["limit"] for path, params in transport.calls
               if path == PATHS["refdomains"] and "where" in params) == 10
    assert sum(row.failed for row in source.ledger if row.endpoint == COST_KEY_REFDOMAINS_EXACT) == 1
    prefix = list(source.ledger)
    units, calls = source.measured_units, source.paid_calls
    transport.total = 2
    admitted = run(source, on=DAY + timedelta(days=1))
    assert_exact(admitted, 2)
    assert sorted(transport.exact_calls[3:]) == sorted([CLIENT, *RIVALS])
    assert source.ledger[:len(prefix)] == prefix
    assert source.measured_units > units and source.paid_calls > calls
    assert source._exact_nonspam_rows_reserved == 8
    assert source.exact_non_spam_refdomains(CLIENT) is None
    assert len(transport.exact_calls) == 7


@pytest.mark.parametrize("budget", [11, 12, 13])
def test_public_collect_ordinary_boundary_and_bounded_below(budget):
    """Below aggregate size, bounded empty proofs can still complete all hosts."""
    transport = CollectionTransport(total=3, parallel=True)
    source = source_for(transport, budget=budget)
    result = run(source)
    assert_exact(result, 3)
    assert len(transport.exact_calls) == 4
    assert source._exact_nonspam_rows_reserved == (0 if budget == 11 else 12)
    assert sum(params["limit"] for path, params in transport.calls
               if path == PATHS["refdomains"] and "where" in params) <= budget


@pytest.mark.parametrize("budget, total", [(0, 2), (1, 0)])
def test_public_default_off_and_measured_zero_keep_their_distinct_meaning(budget, total):
    """PRESERVE: off omits exact evidence; measured zero is exact, both without listing."""
    transport = CollectionTransport(total=total)
    source = source_for(transport, budget=budget)
    result = run(source)
    if budget == 0:
        assert all(METRIC not in row["metrics"] for row in profiles(result))
        assert not any(row.endpoint == COST_KEY_REFDOMAINS_EXACT for row in source.ledger)
    else:
        assert_exact(result, 0)
    assert transport.exact_calls == []


def test_success_failed_required_call_and_reuse_do_not_leave_exact_authority():
    """BASELINE FAIL after the failed run: its host-only cache remained spendable."""
    transport = CollectionTransport()
    source = source_for(transport)
    assert_exact(run(source), 2)
    prefix = list(source.ledger)
    transport.failure = (PATHS["metrics"], CLIENT, 500)
    failed = run(source)
    assert failed.status is ResultStatus.FAILED and failed.document is None
    assert source.exact_non_spam_refdomains(CLIENT) is None
    assert len(transport.exact_calls) == 4
    assert source.ledger[:len(prefix)] == prefix
    transport.failure = None
    assert_exact(run(source), 2)
    assert len(transport.exact_calls) == 8


def test_failed_preflight_does_not_renew_or_spend_the_previous_run():
    """Guard PRESERVE; BASELINE FAIL on the subsequent stale direct exact read."""
    transport = CollectionTransport()
    source = source_for(transport)
    assert_exact(run(source), 2)
    prefix, calls = list(source.ledger), len(transport.calls)
    refused = run(source, form=settings(remaining_units=0))
    assert refused.status is ResultStatus.FAILED and refused.failure == "preflight"
    assert all(path == PATHS["limits-and-usage"] for path, _ in transport.calls[calls:])
    assert source.ledger == prefix
    assert source.exact_non_spam_refdomains(CLIENT) is None
    assert len(transport.exact_calls) == 4


def test_published_result_is_detached_and_a_writer_error_closes_the_run(tmp_path, monkeypatch):
    """Error identity PRESERVE; BASELINE FAIL on stale evidence after publication failure."""
    transport = CollectionTransport()
    source = source_for(transport)
    failure = OSError("synthetic raw writer failure")

    def fail_write(*args, **kwargs):
        raise failure

    with monkeypatch.context() as patch:
        patch.setattr(engine, "_write_json", fail_write)
        with pytest.raises(OSError) as raised:
            run(source, out_path=tmp_path / "raw.json")
        assert raised.value is failure
    assert source.exact_non_spam_refdomains(CLIENT) is None
    assert source._live_refdomains == {}
    assert_exact(run(source), 2)
    assert len(transport.exact_calls) == 8


@pytest.mark.parametrize("failure", [KeyboardInterrupt(), SystemExit(7)])
def test_base_exception_does_not_leak_an_open_collection(failure):
    """Exception PRESERVE; cleanup is NEW, with a fresh authorized following run."""
    transport = CollectionTransport()
    source = source_for(transport)

    def interrupt(path, params):
        if path == PATHS["metrics"] and params.get("target") == CLIENT:
            raise failure

    transport.before = interrupt
    with pytest.raises(type(failure)) as raised:
        run(source)
    assert raised.value is failure
    assert source.exact_non_spam_refdomains(CLIENT) is None
    transport.before = None
    assert_exact(run(source), 2)


def test_injected_source_without_lifecycle_capability_still_collects():
    """PRESERVE: third-party/default MetricSource implementations need no new method."""
    class CustomSource(FixtureSource):
        pass

    source = CustomSource()
    assert not hasattr(source, "_exact_run_scope")
    first = run(source, form=settings(preflight_unknown="skip"))
    second = run(source, form=settings(preflight_unknown="skip"))
    assert len(profiles(first)) == len(profiles(second)) == 4


def test_late_bound_source_resolution_uses_the_resolved_instance_scope(monkeypatch):
    """Resolution hook PRESERVE; repeated resolved Ahrefs collections get distinct scopes."""
    transport = CollectionTransport()
    source = source_for(transport)
    sentinel = object()
    resolved = []

    def resolve(value):
        resolved.append(value)
        return source

    monkeypatch.setattr(facade, "resolve_source", resolve)
    assert_exact(run(sentinel), 2)
    assert_exact(run(sentinel), 2)
    assert resolved == [sentinel, sentinel]
    assert len(transport.exact_calls) == 8


def test_budget_increase_inside_a_run_does_not_expand_its_paid_authority():
    """BASELINE FAIL: reading a mutable budget again admitted 16 rows against 10."""
    transport = CollectionTransport(total=4)
    source = source_for(transport)

    def increase_after_preflight(path, params):
        if path == PATHS["domain-rating"]:
            source.exact_nonspam_row_budget = 100

    transport.before = increase_after_preflight
    result = run(source)
    assert all(METRIC not in row["metrics"] for row in profiles(result))
    assert transport.exact_calls == [CLIENT, *RIVALS[:2]]
    assert sum(params["limit"] for path, params in transport.calls
               if path == PATHS["refdomains"] and "where" in params) == 10
    # The next independent preflight is allowed to evaluate the new ceiling.
    transport.before = None
    assert_exact(run(source), 4)
    assert len(transport.exact_calls) == 7


def test_extra_unique_subject_cannot_add_an_unplanned_terminal_probe(monkeypatch):
    """BASELINE FAIL: a fifth host fitted rows but was outside the four-subject graph."""
    transport = CollectionTransport(total=1)
    source = source_for(transport)
    admit = source.admit_exact_nonspam_cohort
    decisions = []

    def inject_extra(hosts):
        assert admit(hosts)
        source.backlink_stats("unplanned.example", today=DAY)
        decisions.append(admit(["unplanned.example"]))
        return decisions[-1]

    monkeypatch.setattr(source, "admit_exact_nonspam_cohort", inject_extra)
    result = run(source)
    assert decisions == [False]
    assert all(METRIC not in row["metrics"] for row in profiles(result))
    assert transport.exact_calls == []


def test_pipeline_reuse_keeps_only_current_suffix_in_each_log(tmp_path):
    """Accounting PRESERVE; BASELINE FAIL on exact acquisition after a refused run."""
    transport = CollectionTransport(total=4)
    source = source_for(transport)
    # This is the existing explicit skip policy, not a change to runtime defaults.
    form = settings(preflight_unknown="skip")
    first = run_pipeline(
        CLIENT, list(RIVALS), form, source=source, outdir=tmp_path / "first",
        stop_after="collect",
    )
    assert first.status is not ResultStatus.FAILED
    prefix = list(source.ledger)
    first_units = source.measured_units
    transport.total = 2
    second = run_pipeline(
        CLIENT, list(RIVALS), form, source=source, outdir=tmp_path / "second",
        stop_after="collect",
    )
    assert second.status is not ResultStatus.FAILED
    suffix = source.ledger[len(prefix):]
    assert source.ledger[:len(prefix)] == prefix
    assert first.log.units_spent == first_units
    assert second.log.units_spent == source.measured_units - first_units
    assert len([row for row in first.log.records() if row.get("event") == "external_call"]) == len(prefix)
    assert len([row for row in second.log.records() if row.get("event") == "external_call"]) == len(suffix)
    assert sum(row.endpoint == COST_KEY_REFDOMAINS_EXACT and not row.failed for row in suffix) == 4
    assert source.paid_calls == sum(not row.failed for row in source.ledger)


def test_failed_pipeline_run_logs_its_new_usage_not_the_previous_run(tmp_path):
    """PRESERVE: failed-stage accounting still uses the source's cumulative-ledger suffix."""
    transport = CollectionTransport()
    source = source_for(transport)
    form = settings(preflight_unknown="skip")
    first = run_pipeline(
        CLIENT, list(RIVALS), form, source=source, outdir=tmp_path / "ok",
        stop_after="collect",
    )
    assert first.status is not ResultStatus.FAILED
    prefix, units = list(source.ledger), source.measured_units
    transport.failure = (PATHS["metrics"], CLIENT, 500)
    failed = run_pipeline(
        CLIENT, list(RIVALS), form, source=source, outdir=tmp_path / "failed",
        stop_after="collect",
    )
    assert failed.status is ResultStatus.FAILED
    assert source.ledger[:len(prefix)] == prefix
    assert failed.log.units_spent == source.measured_units - units > 0
    assert first.log.units_spent == units
    assert not (tmp_path / "failed" / "raw.json").exists()
