"""Event-controlled exact-G settlement through the real collection entrypoint.

No sleeps, vendor calls or teardown-based accounting assertions. The observing
map delegates to the production ordered map and always re-raises worker errors.
"""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from threading import Barrier, Event, Lock

import pytest

from linkscope.collect import _exact, engine
from linkscope.pipeline import concurrency
from linkscope.sources.base import SourceTimeout
from tests import test_d02_exact_failure_telemetry as support
from tests.test_d02_exact_failure_telemetry import offline as offline


HOSTS = (support.CLIENT, *support.RIVALS)


def observe_exact_workers(monkeypatch):
    """Observe real worker exits, not just transport-return or executor teardown."""
    finished = [Event() for _host in HOSTS]
    failures = {}
    order = []
    lock = Lock()
    original = concurrency.ordered_parallel_map

    def observing_map(function, items, **kwargs):
        if kwargs.get("thread_name_prefix") != "ahrefs-exact":
            return original(function, items, **kwargs)

        def observed(pair):
            index, item = pair
            try:
                return function(item)
            except BaseException as exc:
                with lock:
                    failures[index] = exc
                raise
            finally:
                with lock:
                    order.append(index)
                finished[index].set()

        return original(observed, enumerate(items), **kwargs)

    monkeypatch.setattr(engine, "_ordered_parallel_map", observing_map)
    return finished, failures, order


def staged_failure(monkeypatch, failed_index, failure="timeout"):
    """One completed sibling, one late success, one stopped pagination sibling."""
    finished, failures, order = observe_exact_workers(monkeypatch)
    early, late, stopped = [index for index in range(4) if index != failed_index]
    entered = Barrier(4)
    scripts = {}
    units = {early: 11, failed_index: 21, late: 31, stopped: 41}

    def first(index):
        entered.wait(timeout=5)
        if index in {late, stopped}:
            assert finished[failed_index].wait(timeout=5), "failing worker never escaped"
        domains = ["spam.example"] if index in {failed_index, stopped} else []
        return support.response(domains, units=units[index])

    def fail_after_early_completion():
        assert finished[early].wait(timeout=5), "early sibling did not complete"
        if failure == "timeout":
            raise SourceTimeout("controlled exact timeout")
        return support.response(status=int(failure), body={"error": "controlled rejection"})

    for index, host in enumerate(HOSTS):
        scripts[host] = [lambda index=index: first(index)]
    scripts[HOSTS[failed_index]].append(fail_after_early_completion)
    # A swallowed abort would reach this perfectly successful extra response.
    # The oracle below rejects the call itself, not merely its result/status.
    scripts[HOSTS[stopped]].append(support.response(units=97))
    transport = support.ScriptedTransport(scripts)
    transport.supports_concurrent_requests = True
    source = support.new_source(transport)
    return source, transport, finished, failures, order, units, (early, late, stopped)


@pytest.mark.parametrize("failed_index", [0, 2, 3], ids=["first", "middle", "last"])
@pytest.mark.parametrize("failure", ["timeout", "401", "403"])
def test_failed_wave_drains_completed_and_late_siblings_without_extra_calls(
    monkeypatch, tmp_path, failed_index, failure,
):
    source, transport, finished, failures, order, units, roles = staged_failure(
        monkeypatch, failed_index, failure,
    )
    applied = []
    monkeypatch.setattr(_exact, "apply_exact_metric", lambda profile, evidence: applied.append(profile["domain"]))
    result = support.run_collect(source, tmp_path)

    assert not result.ok and result.document is None
    assert result.failure == ("incomplete" if failure == "timeout" else "credentials")
    assert result.error == str(failures[failed_index])
    assert all(event.is_set() for event in finished)
    early, late, stopped = roles
    assert order.index(early) < order.index(failed_index)
    assert order.index(failed_index) < order.index(late)
    assert order.index(failed_index) < order.index(stopped)
    assert sorted(transport.calls) == sorted([
        *((host, 0) for host in HOSTS), (HOSTS[failed_index], 1),
    ]), "a new sibling paid request crossed the abort boundary"
    rows = support.exact_rows(source)
    assert [row.measured_units for row in rows] == [units[index] for index in range(4)], (
        "settled captures must survive in input order, including the late response"
    )
    assert len(rows) == 4 and all(not row.failed for row in rows)
    assert [row.returned_rows for row in rows] == [int(i in {failed_index, stopped}) for i in range(4)]
    assert [row["subject"] for row in result.call_log if row.get("call") == "exact_non_spam_refdomains"] == list(HOSTS)
    assert applied == [], "settled accounting is not successful exact evidence publication"
    assert not (tmp_path / "raw.json").exists()
    support.assert_cumulative_accounting(source)


def test_successful_reverse_completion_is_replayed_and_published_in_input_order(monkeypatch, tmp_path):
    finished, failures, order = observe_exact_workers(monkeypatch)
    entered = Barrier(4)

    def page(index):
        entered.wait(timeout=5)
        if index < 3:
            assert finished[index + 1].wait(timeout=5)
        return support.response(units=11 + 10 * index)

    transport = support.ScriptedTransport({
        host: [lambda index=index: page(index)] for index, host in enumerate(HOSTS)
    })
    transport.supports_concurrent_requests = True
    source = support.new_source(transport)
    applied = []
    original_apply = _exact.apply_exact_metric

    def apply(profile, evidence):
        assert all(event.is_set() for event in finished)
        applied.append(profile["domain"])
        original_apply(profile, evidence)

    monkeypatch.setattr(_exact, "apply_exact_metric", apply)
    result = support.run_collect(source, tmp_path)
    assert result.ok and result.document is not None
    assert failures == {} and order == [3, 2, 1, 0]
    assert applied == list(HOSTS)
    assert [row.measured_units for row in support.exact_rows(source)] == [11, 21, 31, 41]
    assert [row["subject"] for row in result.call_log if row.get("call") == "exact_non_spam_refdomains"] == list(HOSTS)
    support.assert_cumulative_accounting(source)


@pytest.mark.parametrize("status", [400, 404, 429, 500])
def test_parallel_optional_refusal_does_not_abort_other_exact_workers(monkeypatch, tmp_path, status):
    finished, failures, _order = observe_exact_workers(monkeypatch)
    entered = Barrier(4)

    def first(index):
        entered.wait(timeout=5)
        if index:
            assert finished[0].wait(timeout=5)
        return support.response(["spam.example"], units=11 + index)

    scripts = {
        host: [lambda index=index: first(index), support.response(units=31 + index)]
        for index, host in enumerate(HOSTS)
    }
    scripts[HOSTS[0]][1] = support.response(status=status, body={"error": "optional"})
    transport = support.ScriptedTransport(scripts)
    transport.supports_concurrent_requests = True
    source = support.new_source(transport)
    result = support.run_collect(source, tmp_path)
    assert result.ok and result.document is not None and failures == {}
    assert len(transport.calls) == 8
    assert [row.measured_units for row in support.exact_rows(source)] == [11, 0, 12, 32, 13, 33, 14, 34]
    assert "referring_domains_non_spam" not in result.document["client"]["metrics"]
    assert all("referring_domains_non_spam" in p["metrics"] for p in result.document["competitors"])
    support.assert_cumulative_accounting(source)


def test_unstarted_futures_are_cancelled_and_running_sibling_is_accounted(monkeypatch, tmp_path):
    """Hold two genuine unstarted futures, retaining the production map's exit.

    A pending Future has a bounded result wait solely to make a swallowed-error
    mutant fail rather than hang. The normal path must cancel it, not await it.
    """
    finished, _failures, _order = observe_exact_workers(monkeypatch)
    sibling_entered = Event()
    pools = []
    real_pool = ThreadPoolExecutor

    class Pending(Future):
        def result(self, timeout=None):
            return super().result(timeout=5 if timeout is None else timeout)

    class ControlledPool:
        def __init__(self, **kwargs):
            self.pool = real_pool(**kwargs)
            self.submitted = 0
            self.pending = []
            pools.append(self)

        def submit(self, function, *args, **kwargs):
            self.submitted += 1
            if self.submitted <= 2:
                return self.pool.submit(function, *args, **kwargs)
            pending = Pending()
            self.pending.append(pending)
            return pending

        def shutdown(self, **kwargs):
            self.pool.shutdown(**kwargs)

    def executor(**kwargs):
        if kwargs.get("thread_name_prefix") == "ahrefs-exact":
            return ControlledPool(**kwargs)
        return real_pool(**kwargs)

    def fail():
        assert sibling_entered.wait(timeout=5)
        raise SourceTimeout("queue cancellation witness")

    def late_success():
        sibling_entered.set()
        assert finished[0].wait(timeout=5)
        return support.response(units=31)

    monkeypatch.setattr(concurrency, "ThreadPoolExecutor", executor)
    monkeypatch.setattr(support.ahrefs.AhrefsSource, "_collection_parallelism", property(lambda _self: 2))
    transport = support.ScriptedTransport({
        HOSTS[0]: [support.response(["spam.example"], units=21), fail],
        HOSTS[1]: [late_success],
    })
    transport.supports_concurrent_requests = True
    source = support.new_source(transport)
    result = support.run_collect(source, tmp_path)
    assert not result.ok and result.document is None
    assert len(pools) == 1 and len(pools[0].pending) == 2
    assert all(future.cancelled() for future in pools[0].pending)
    assert finished[0].is_set() and finished[1].is_set()
    assert not finished[2].is_set() and not finished[3].is_set()
    assert sorted(transport.calls) == sorted([(HOSTS[0], 0), (HOSTS[0], 1), (HOSTS[1], 0)])
    assert [row.measured_units for row in support.exact_rows(source)] == [21, 31]
    assert [row["subject"] for row in result.call_log if row.get("call") == "exact_non_spam_refdomains"] == list(HOSTS[:2])
    support.assert_cumulative_accounting(source)
