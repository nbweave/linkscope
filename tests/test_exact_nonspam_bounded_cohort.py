"""Paid-admission bounds through real offline preflight and collection."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import timedelta
from threading import Barrier, Event

import pytest

from linkscope.collect import _exact, engine
from linkscope.pipeline.concurrency import concurrent_cancellation
from linkscope.sources import ahrefs
from linkscope.sources.ahrefs import HttpResponse, PATHS
from linkscope.sources.base import SourceError
from tests.offline_ahrefs import block_sockets
from tests.test_d01_lifecycle import (
    CLIENT, DAY, METRIC, RIVALS, CollectionTransport, profiles, run, settings, source_for,
)

HOSTS = (CLIENT, *RIVALS)


@pytest.fixture(autouse=True)
def offline():
    with block_sockets():
        yield


class PopulationTransport(CollectionTransport):
    def __init__(self, totals=(2553, 587, 1093, 25025), spam=(0, 0, 0, 0)):
        super().__init__(parallel=True)
        self.totals = dict(zip(HOSTS, totals))
        self.spam = dict(zip(HOSTS, spam))
        self.attempts = []
        self.scripts = {}
        self.after_exact = None

    def request(self, method, path, *, params=None, headers=None, timeout=None):
        params = dict(params or {})
        if path == PATHS["backlinks-stats"]:
            self.calls.append((path, params))
            return HttpResponse(200, body={"metrics": {
                "live": 100000, "live_refdomains": self.totals[params["target"]],
            }})
        if path == PATHS["refdomains"] and "where" in params:
            self.attempts.append(params)
            host = params["target"]
            script = self.scripts.get(host, [])
            if script:
                response = script.pop(0)
                if isinstance(response, BaseException):
                    raise response
            else:
                query = ahrefs.json.loads(params["where"])
                start = int(query["and"][1]["is"][1].split(".")[0][2:]) + 1 if "and" in query else 0
                end = min(start + params["limit"], self.spam[host])
                response = HttpResponse(200, body={"refdomains": [
                    {"domain": f"s-{i:06d}.example"} for i in range(start, end)
                ]})
            if self.after_exact is not None:
                self.after_exact(params, response)
            return response
        return super().request(method, path, params=params, headers=headers, timeout=timeout)


def metric_count(result):
    return sum(METRIC in row["metrics"] for row in profiles(result))


def assert_bound(transport, budget, units):
    assert sum(call["limit"] for call in transport.attempts) <= budget
    assert sum(max(50, 2 * call["limit"]) for call in transport.attempts) <= units


@pytest.mark.parametrize("spam,requested,units,calls", [
    ((0, 0, 0, 0), 1000, 2000, 4),
    ((2, 3, 4, 5), 1004, 2200, 8),
])
def test_large_sparse_cohort_proves_exact_complements(spam, requested, units, calls):
    transport = PopulationTransport(spam=spam)
    source = source_for(transport, budget=10000)
    result = run(source)
    assert metric_count(result) == 4
    assert [row["metrics"][METRIC]["value"] for row in profiles(result)] == [
        total - count for total, count in zip((2553, 587, 1093, 25025), spam)
    ]
    assert len(transport.attempts) == calls
    assert sum(call["limit"] for call in transport.attempts) == requested
    assert sum(max(50, 2 * call["limit"]) for call in transport.attempts) == units
    assert_bound(transport, 10000, 20400)


@pytest.mark.parametrize("totals,spam", [
    ((2553, 587, 1093, 25025), (0, 0, 0, 25025)),
    ((0, 587, 1093, 25025), (0, 0, 0, 25025)),
    ((2553, 587, 1093, 25025), (2553, 587, 1093, 25025)),
])
def test_late_exhaustion_withholds_earlier_and_measured_zero_metrics(totals, spam):
    transport = PopulationTransport(totals, spam)
    source = source_for(transport, budget=10000)
    assert metric_count(run(source)) == 0
    assert transport.attempts
    assert_bound(transport, 10000, 20400)
    assert sum(row.failed for row in source.ledger if row.endpoint == ahrefs.COST_KEY_REFDOMAINS_EXACT) == 1


@pytest.mark.parametrize("budget,expected,limits", [(250, 0, [250]), (251, 4, [250, 1]), (252, 4, [250, 1])])
def test_short_page_needs_an_affordable_empty_proof(budget, expected, limits):
    transport = PopulationTransport((25025, 0, 0, 0), (1, 0, 0, 0))
    assert metric_count(run(source_for(transport, budget=budget))) == expected
    assert [call["limit"] for call in transport.attempts] == limits


@pytest.mark.parametrize("budget,attempts,expected", [(499, 1, 0), (500, 2, 4), (501, 2, 4)])
@pytest.mark.parametrize("failure", [HttpResponse(429, body={"error": "synthetic"}), ConnectionError("synthetic")])
def test_retries_debit_the_same_requested_rows_before_transport(budget, attempts, expected, failure):
    transport = PopulationTransport((25025, 0, 0, 0))
    transport.scripts[CLIENT] = [failure]
    source = source_for(transport, budget=budget)
    source._retries = 1
    assert metric_count(run(source)) == expected
    assert len(transport.attempts) == attempts
    assert_bound(transport, budget, 1500)


@pytest.mark.parametrize("body", [{}, {"refdomains": None}, {"refdomains": [], "error": None}])
def test_malformed_exhaustion_is_not_population_evidence(body):
    transport = PopulationTransport()
    transport.scripts[CLIENT] = [HttpResponse(200, body=body)]
    result = run(source_for(transport, budget=10000))
    assert METRIC not in profiles(result)[0]["metrics"]
    assert metric_count(result) == 3


@pytest.mark.parametrize("kind", ["overbill", "oversized"])
def test_truthful_response_evidence_stops_subsequent_fallback_work(kind):
    transport = PopulationTransport()
    body = {"refdomains": []}
    headers = {"x-api-units-cost-total-actual": "20401"}
    if kind == "oversized":
        body = {"refdomains": [{"domain": f"s-{i:06d}.example"} for i in range(251)]}
        headers = {}
    transport.scripts[CLIENT] = [HttpResponse(200, headers=headers, body=body)]
    source = source_for(transport, budget=10000)
    assert metric_count(run(source)) == 0
    assert len(transport.attempts) == 1
    row = next(row for row in source.ledger if row.endpoint == ahrefs.COST_KEY_REFDOMAINS_EXACT and not row.failed)
    assert (row.measured_units if kind == "overbill" else row.returned_rows) == (20401 if kind == "overbill" else 251)


@pytest.mark.parametrize("policy", ["skip", "warn"])
def test_unmeasured_preflight_does_not_authorize_fallback(policy):
    transport = PopulationTransport()
    if policy == "warn":
        transport.failure = (PATHS["limits-and-usage"], None, 400)
    source = source_for(transport, budget=10000)
    result = run(source, form=settings(preflight_unknown=policy, remaining_units=None))
    assert metric_count(result) == 0
    assert transport.attempts == []


def test_preflight_parameter_mutation_cannot_expand_fallback_authority():
    transport = PopulationTransport((25025, 25025, 25025, 25025))
    source = source_for(transport, budget=250)
    def mutate(path, params):
        if path == PATHS["limits-and-usage"]:
            source.exact_nonspam_row_budget = 10000
    transport.before = mutate
    assert metric_count(run(source)) == 0
    assert transport.attempts == []


def test_fallback_stages_before_any_metric_application(monkeypatch):
    transport = PopulationTransport()
    applied = []
    original = _exact.apply_exact_metric
    def apply(profile, evidence):
        assert len(transport.attempts) == 4
        applied.append(profile["domain"])
        original(profile, evidence)
    monkeypatch.setattr(_exact, "apply_exact_metric", apply)
    assert metric_count(run(source_for(transport, budget=10000))) == 4
    assert applied == list(HOSTS)


def test_cancellation_after_response_keeps_charge_and_stops_next_request():
    transport = PopulationTransport(spam=(1, 0, 0, 0))
    event = Event()
    transport.after_exact = lambda *args: event.set()
    source = source_for(transport, budget=10000)
    with concurrent_cancellation(event):
        result = run(source)
    assert result.document is None
    assert len(transport.attempts) == 1
    assert any(row.endpoint == ahrefs.COST_KEY_REFDOMAINS_EXACT for row in source.ledger)


def test_same_run_refresh_invalidates_whole_staged_cohort():
    transport = PopulationTransport()
    source = source_for(transport, budget=10000)
    def refresh(params, response):
        if params["target"] == RIVALS[-1]:
            source.backlink_stats(CLIENT, today=DAY)
    transport.after_exact = refresh
    assert metric_count(run(source)) == 0


def test_copied_preflight_context_cannot_steal_original_capsule(monkeypatch):
    transport = PopulationTransport()
    source = source_for(transport, budget=10000)
    original = source._exact_run_scope
    def scope(**kwargs):
        context = copy_context()
        def copied():
            with original(**kwargs):
                assert source._exact_run_state.capsule is None
        context.run(copied)
        return original(**kwargs)
    monkeypatch.setattr(source, "_exact_run_scope", scope)
    assert metric_count(run(source)) == 4


def test_custom_gate_cannot_consume_a_capsule_from_another_invocation(monkeypatch):
    transport = PopulationTransport()
    source = source_for(transport, budget=10000)
    # A separately evaluated gate is not the preflight for this collection.
    with _exact.collection_invocation():
        engine._DEFAULT_EVALUATE_COLLECT_PREFLIGHT(source, 3, today=DAY, remaining=10**9)
    from linkscope.budget.gate import PreflightGate
    from linkscope.modules import collect as facade
    monkeypatch.setattr(facade, "evaluate_collect_preflight", lambda *args, **kwargs: PreflightGate(
        allowed=True, reason="synthetic", needed=1, remaining_after_dept=10**9,
        n_estimated=3, unknown=False, skipped=False, message="synthetic",
    ))
    assert metric_count(run(source)) == 0
    assert transport.attempts == []


@pytest.mark.parametrize("units,expected,limits", [(549, 0, [250]), (550, 4, [250, 1]), (551, 4, [250, 1])])
def test_attempt_unit_boundary_includes_the_empty_request_floor(monkeypatch, units, expected, limits):
    transport = PopulationTransport((25025, 0, 0, 0), (1, 0, 0, 0))
    source = source_for(transport, budget=10000)
    prepare = source._prepare_exact_nonspam_preflight
    def narrower(**kwargs):
        # Fault injection only narrows the reserve actually evaluated by gate.
        assert kwargs["units"] == 20400
        return prepare(**{**kwargs, "units": units})
    monkeypatch.setattr(source, "_prepare_exact_nonspam_preflight", narrower)
    assert metric_count(run(source)) == expected
    assert [call["limit"] for call in transport.attempts] == limits
    assert_bound(transport, 10000, units)


def test_nonempty_short_page_proof_is_rejected():
    transport = PopulationTransport((25025, 0, 0, 0), (1, 0, 0, 0))
    transport.scripts[CLIENT] = [
        HttpResponse(200, body={"refdomains": [{"domain": "s-000000.example"}]}),
        HttpResponse(200, body={"refdomains": [{"domain": "s-000001.example"}]}),
    ]
    assert metric_count(run(source_for(transport, budget=10000))) == 3
    assert [call["limit"] for call in transport.attempts] == [250, 1]


def test_late_response_stops_without_refunding_attempt_authority():
    transport = PopulationTransport()
    source = source_for(transport, budget=10000)
    now = [0.0]
    source._clock = lambda: now[0]
    transport.after_exact = lambda *args: now.__setitem__(0, 10000.0)
    result = run(source)
    assert result.document is None
    assert len(transport.attempts) == 1
    assert source._exact_run_state.attempted_rows == 250
    assert source._exact_run_state.attempted_units == 500


def test_capsule_cannot_be_consumed_twice(monkeypatch):
    transport = PopulationTransport()
    source = source_for(transport, budget=10000)
    original = source._exact_run_scope
    consumed = []
    def scope(**kwargs):
        with original(**kwargs):
            consumed.append(source._exact_run_state.capsule)
        return original(**kwargs)
    monkeypatch.setattr(source, "_exact_run_scope", scope)
    assert metric_count(run(source)) == 0
    assert len(consumed) == 1 and consumed[0].consumed
    assert source._exact_run_state.capsule is None
    assert transport.attempts == []


@pytest.mark.parametrize("mismatch", [{"on": DAY + timedelta(days=1)}, {"subjects": 5}])
def test_mismatched_scope_consumes_without_grant_and_cannot_replay(monkeypatch, mismatch):
    transport = PopulationTransport()
    source = source_for(transport, budget=10000)
    original = source._exact_run_scope
    def scope(**kwargs):
        with original(**{**kwargs, **mismatch}):
            assert source._exact_run_state.capsule is None
        return original(**kwargs)
    monkeypatch.setattr(source, "_exact_run_scope", scope)
    assert metric_count(run(source)) == 0
    assert transport.attempts == []


def test_nested_preflight_preserves_the_outer_evaluation():
    transport = PopulationTransport()
    source = source_for(transport, budget=10000)
    nested = []
    def recurse(path, params):
        if path == PATHS["limits-and-usage"] and not nested:
            nested.append(None)
            nested[0] = run(source)
    transport.before = recurse
    assert metric_count(run(source)) == 4
    assert metric_count(nested[0]) == 0
    assert len(transport.attempts) == 4


def test_concurrent_evaluations_cannot_replace_each_others_capsules():
    transport = PopulationTransport()
    source = source_for(transport, budget=10000)
    ready = Barrier(2)
    entered, collided = Event(), Event()
    capsules = []
    def worker(first):
        with _exact.collection_invocation():
            gate = engine._DEFAULT_EVALUATE_COLLECT_PREFLIGHT(source, 3, today=DAY, remaining=10**9)
            assert gate.allowed
            ready.wait(timeout=10)
            if not first:
                assert entered.wait(timeout=10)
                try:
                    with pytest.raises(SourceError, match="active collection"):
                        with source._exact_run_scope(on=DAY, subjects=4):
                            pytest.fail("overlapping scope admitted")
                finally:
                    collided.set()
                return
            with source._exact_run_scope(on=DAY, subjects=4):
                capsules.append(source._exact_run_state.capsule)
                entered.set()
                assert collided.wait(timeout=10)
                assert source._exact_run_state.capsule is capsules[0]
                assert capsules[0].accepted and capsules[0].consumed
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(worker, True), pool.submit(worker, False)
        try:
            a.result(timeout=15)
            b.result(timeout=15)
        finally:
            entered.set()
            collided.set()
    assert len(capsules) == 1 and capsules[0] is not None


def test_failed_preflight_restores_context_and_next_invocation_can_succeed():
    transport = PopulationTransport()
    source = source_for(transport, budget=10000)
    refused = run(source, form=settings(remaining_units=0))
    assert refused.document is None and transport.attempts == []
    assert metric_count(run(source)) == 4


def test_fallback_cache_and_closed_context_cannot_mint_another_attempt(monkeypatch):
    transport = PopulationTransport()
    source = source_for(transport, budget=10000)
    original = source.exact_non_spam_refdomains
    contexts = []
    def repeated(*args, **kwargs):
        first = original(*args, **kwargs)
        before = len(transport.attempts)
        assert original(*args, **kwargs) is first
        assert len(transport.attempts) == before
        contexts.append(copy_context())
        return first
    monkeypatch.setattr(source, "exact_non_spam_refdomains", repeated)
    assert metric_count(run(source)) == 4
    assert contexts[0].run(original, CLIENT, today=DAY) is None
    assert len(transport.attempts) == 4


def test_preflight_exception_restores_context_before_a_new_collection(monkeypatch):
    from linkscope.budget import gate
    transport = PopulationTransport()
    source = source_for(transport, budget=10000)
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise ValueError("synthetic preflight failure")
        patch.setattr(gate, "_evaluate_preflight_evidence", fail)
        with pytest.raises(ValueError, match="synthetic preflight failure"):
            run(source)
    assert transport.attempts == []
    assert metric_count(run(source)) == 4


def test_revoked_capsule_withholds_completed_cohort():
    transport = PopulationTransport()
    source = source_for(transport, budget=10000)
    def revoke(params, response):
        if params["target"] == RIVALS[-1]:
            source._exact_run_state.capsule.accepted = False
    transport.after_exact = revoke
    assert metric_count(run(source)) == 0
    assert len(transport.attempts) == 4


def test_copied_workers_cannot_debit_the_same_remaining_rows_twice(monkeypatch):
    transport = PopulationTransport((25025, 25025, 25025, 25025))
    source = source_for(transport, budget=499)
    request = source._request
    ready = Barrier(2)
    def contested(path, params, **kwargs):
        if kwargs.get("cost_key") == ahrefs.COST_KEY_REFDOMAINS_EXACT and params["target"] in RIVALS[:2]:
            ready.wait(timeout=10)
        return request(path, params, **kwargs)
    monkeypatch.setattr(source, "_request", contested)
    def reenter(params, response):
        if params["target"] != CLIENT:
            return
        contexts = [copy_context(), copy_context()]
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(context.run, source.exact_non_spam_refdomains, host, today=DAY)
                       for context, host in zip(contexts, RIVALS[:2])]
            for future in futures:
                future.result(timeout=15)
    transport.after_exact = reenter
    assert metric_count(run(source)) == 0
    assert len(transport.attempts) == 2
    assert sum(call["limit"] for call in transport.attempts) == 499
    assert_bound(transport, 499, 1400)


def test_shared_capture_cannot_hide_an_earlier_overbill(monkeypatch):
    transport = PopulationTransport()
    transport.scripts[CLIENT] = [HttpResponse(
        200, headers={"x-api-units-cost-total-actual": "20401"}, body={"refdomains": []},
    )]
    source = source_for(transport, budget=10000)
    consume = source._consume_response
    nested = []
    def overlap(response, **kwargs):
        body = consume(response, **kwargs)
        if kwargs.get("cost_key") == ahrefs.COST_KEY_REFDOMAINS_EXACT and not nested:
            nested.append(None)
            nested[0] = source.exact_non_spam_refdomains(RIVALS[0], today=DAY)
        return body
    monkeypatch.setattr(source, "_consume_response", overlap)
    assert metric_count(run(source)) == 0
    assert len(transport.attempts) == 2
    assert source._exact_run_state.observed_units == 20451
    assert sum(row.measured_units for row in source.ledger
               if row.endpoint == ahrefs.COST_KEY_REFDOMAINS_EXACT) == 20451


@pytest.mark.parametrize("change", ["increase-plan", "decrease-budget"])
def test_runtime_parameter_change_cannot_expand_fallback(monkeypatch, change):
    transport = PopulationTransport()
    source = source_for(transport, budget=10000)
    def mutate(params, response):
        if change == "increase-plan":
            source._plan = ahrefs.resolve_plan("Advanced")
        else:
            source.exact_nonspam_row_budget = 249
    transport.after_exact = mutate
    assert metric_count(run(source)) == 0
    assert len(transport.attempts) == 1
    assert source._exact_run_state.attempted_rows == 250


def exact_ledger(source):
    return [row for row in source.ledger if row.endpoint == ahrefs.COST_KEY_REFDOMAINS_EXACT]


@pytest.mark.parametrize("status", [400, 429, 500])
def test_explicit_error_overbilling_stops_before_wait_retry_or_next_subject(status):
    transport = PopulationTransport()
    transport.scripts[CLIENT] = [HttpResponse(
        status, headers={"X-API-Units-Cost-Total-Actual": "20401"}, body={"error": "synthetic"},
    )]
    source = source_for(transport, budget=10000)
    source._retries = 1
    waits = []
    source._sleep = waits.append
    assert metric_count(run(source)) == 0
    assert len(transport.attempts) == 1 and waits == []
    fees = [row for row in exact_ledger(source) if row.measured_units]
    assert len(fees) == 1 and fees[0].failed and fees[0].status_code == status
    assert fees[0].measured_units == 20401
    assert dict(fees[0].headers)["x-api-units-cost-total-actual"] == 20401
    assert source._exact_run_state.observed_units == 20401


@pytest.mark.parametrize("fee", [0, 17, 200])
@pytest.mark.parametrize("status", [429, 500])
def test_explicit_affordable_error_fee_is_recorded_once_before_successful_retry(status, fee):
    transport = PopulationTransport()
    transport.scripts[CLIENT] = [
        HttpResponse(status, headers={"x-api-units-cost-total-actual": str(fee)}, body={"error": "synthetic"}),
        HttpResponse(200, headers={"x-api-units-cost-total-actual": "300"}, body={"refdomains": []}),
    ]
    source = source_for(transport, budget=10000)
    source._retries = 1
    before_wait = []
    source._sleep = lambda seconds: before_wait.append(source._exact_run_state.observed_units)
    assert metric_count(run(source)) == 4
    rows = exact_ledger(source)
    assert len(transport.attempts) == 5 and len(rows) == 5
    assert [row.measured_units for row in rows] == [fee, 300, 50, 50, 50]
    assert rows[0].failed and rows[0].status_code == status
    assert sum(row.failed for row in rows) == 1
    assert source._exact_run_state.observed_units == fee + 450
    assert source._exact_run_state.attempted_units == 2500
    assert source._exact_run_state.attempted_rows == 1250
    assert before_wait == [fee]


@pytest.mark.parametrize("status", [400, 429, 500])
def test_terminal_explicit_error_fee_does_not_add_a_second_response_record(status):
    transport = PopulationTransport()
    transport.scripts[CLIENT] = [HttpResponse(
        status, headers={"x-api-units-cost-total-actual": "17"}, body={"error": "synthetic"},
    )]
    source = source_for(transport, budget=10000)
    assert metric_count(run(source)) == 3
    rows = exact_ledger(source)
    assert [row.measured_units for row in rows] == [17, 50, 50, 50]
    assert len([row for row in rows if row.status_code == status]) == 1


@pytest.mark.parametrize("headers", [
    {}, {"x-api-units-cost-total-actual": True}, {"x-api-units-cost-total-actual": "-1"},
    {"x-api-units-cost-total-actual": "1.5"}, {"x-api-units-cost-total-actual": None},
    {"x-api-units-cost-total": "20401", "x-api-cache": "hit"},
])
def test_unknown_error_billing_does_not_fabricate_a_fee(headers):
    transport = PopulationTransport()
    transport.scripts[CLIENT] = [HttpResponse(429, headers=headers, body={"error": "synthetic"})]
    source = source_for(transport, budget=10000)
    source._retries = 1
    assert metric_count(run(source)) == 4
    assert len(transport.attempts) == 5
    assert [row.measured_units for row in exact_ledger(source)] == [50, 50, 50, 50]
    assert source._exact_run_state.observed_units == 200


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("fee", [17, 20401])
def test_billed_credentials_keep_systemic_failure_precedence(status, fee):
    transport = PopulationTransport()
    transport.scripts[CLIENT] = [HttpResponse(
        status, headers={"x-api-units-cost-total-actual": str(fee)}, body={"error": "synthetic"},
    )]
    source = source_for(transport, budget=10000)
    result = run(source)
    assert result.document is None and result.failure == "credentials"
    assert len(transport.attempts) == 1
    assert [row.measured_units for row in exact_ledger(source) if row.status_code == status] == [fee]


def test_billed_error_cancellation_preserves_fee_and_incomplete_failure():
    transport = PopulationTransport()
    transport.scripts[CLIENT] = [HttpResponse(
        429, headers={"x-api-units-cost-total-actual": "20401"}, body={"error": "synthetic"},
    )]
    event = Event()
    transport.after_exact = lambda *args: event.set()
    source = source_for(transport, budget=10000)
    source._retries = 1
    with concurrent_cancellation(event):
        result = run(source)
    assert result.document is None and result.failure == "incomplete"
    assert len(transport.attempts) == 1
    assert sum(row.measured_units for row in exact_ledger(source)) == 20401


def test_ordinary_error_actual_header_retains_legacy_unmeasured_convention():
    transport = PopulationTransport((2, 2, 2, 2))
    transport.scripts[CLIENT] = [HttpResponse(
        429, headers={"x-api-units-cost-total-actual": "20401"}, body={"error": "synthetic"},
    )]
    source = source_for(transport, budget=10000)
    source._retries = 1
    assert metric_count(run(source)) == 4
    assert not source._exact_run_state.bounded
    assert [row.measured_units for row in exact_ledger(source)] == [50, 50, 50, 50]


@pytest.mark.parametrize("status,expected", [(400, None), (429, 2553)])
def test_direct_error_actual_header_retains_legacy_convention(status, expected):
    transport = PopulationTransport()
    transport.scripts[CLIENT] = [HttpResponse(
        status, headers={"x-api-units-cost-total-actual": "20401"}, body={"error": "synthetic"},
    )]
    source = source_for(transport, budget=100000)
    source._retries = 1
    source.backlink_stats(CLIENT, today=DAY)
    result = source.exact_non_spam_refdomains(CLIENT, today=DAY)
    assert (None if result is None else result.current) == expected
    assert not source._exact_run_state.bounded
    assert [row.measured_units for row in exact_ledger(source)] == ([0] if status == 400 else [50])
