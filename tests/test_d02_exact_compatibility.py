"""Run suffix, cancellation, deadline and capture-less compatibility oracles."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from datetime import date, timedelta
from threading import Event

import pytest

from linkscope.collect import _exact, engine, telemetry
from linkscope.collect.models import CollectIncompleteError, CollectSourceError, Scratch
from linkscope.pipeline.concurrency import concurrent_cancellation, ordered_parallel_map
from linkscope.pipeline.deadline import RunDeadline, activate_run_deadline
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.status import ResultStatus
from linkscope.sources.base import ExactNonSpamRefdomains, MetricSource, SourceTimeout
from tests import test_d02_exact_failure_telemetry as support
from tests.test_d02_exact_failure_telemetry import offline as offline


HOSTS = (support.CLIENT, *support.RIVALS)


class PipelineTransport(support.ScriptedTransport):
    """Existing pipeline preflight may read the offline subscription fixture."""

    def request(self, method, path, *, params=None, headers=None, timeout=None):
        if path.endswith("limits-and-usage"):
            with self.lock:
                return self.base.request(method, path, params=params, headers=headers, timeout=timeout)
        return super().request(method, path, params=params, headers=headers, timeout=timeout)


def test_failed_then_successful_pipeline_logs_only_each_current_suffix(tmp_path):
    transport = PipelineTransport({support.CLIENT: [
        support.response(["spam.example"], units=17), SourceTimeout("first run lost response"),
        support.response(units=43),
    ]})
    # The public pipeline chooses today's date; match it rather than pinning a
    # source to DAY and accidentally testing an unmeasured-cohort refusal later.
    source = support.ahrefs.AhrefsSource(
        transport=transport, api_key=support.DUMMY_API_KEY, retries=0,
        sleep=lambda _seconds: None, today=date.today(),
        row_limits=support.RowLimits(top_pages=25, organic_keywords=25),
        exact_nonspam_row_budget=5000,
    )
    settings = {**support.settings(), "horizon": 12, "exact_nonspam_row_budget": 5000}
    first = run_pipeline(
        support.CLIENT, list(support.RIVALS), settings,
        outdir=tmp_path / "first", source=source, stop_after="collect",
    )
    first_ledger = tuple(source.ledger)
    first_units, first_paid = source.measured_units, source.paid_calls
    assert first.status is ResultStatus.FAILED
    assert [row.measured_units for row in first_ledger if row.endpoint == support.EXACT] == [17]
    assert first.log.units_spent == first_units
    assert not (tmp_path / "first" / "raw.json").exists()

    second = run_pipeline(
        support.CLIENT, list(support.RIVALS), settings,
        outdir=tmp_path / "second", source=source, stop_after="collect",
    )
    suffix = source.ledger[len(first_ledger):]
    assert second.status is not ResultStatus.FAILED
    assert tuple(source.ledger[:len(first_ledger)]) == first_ledger
    assert source.paid_calls > first_paid
    assert [row.measured_units for row in suffix if row.endpoint == support.EXACT] == [43, 31, 31, 31]
    assert second.log.units_spent == source.measured_units - first_units
    assert second.log.units_spent == sum(row.measured_units for row in suffix)
    first_external = [row for row in first.log.records() if row.get("event") == "external_call"]
    second_external = [row for row in second.log.records() if row.get("event") == "external_call"]
    assert len(first_external) == len(first_ledger)
    assert len(second_external) == len(suffix)
    assert "never-retain" not in repr(first.log.records()) + repr(second.log.records())
    assert support.DUMMY_API_KEY not in repr(first.log.records()) + repr(second.log.records())
    support.assert_cumulative_accounting(source)


@pytest.mark.parametrize("boundary", ["generic", "source", "deadline"])
def test_settled_parallel_accounting_precedes_cancellation_or_deadline_rejection(monkeypatch, tmp_path, boundary):
    transport = support.ScriptedTransport({
        host: [support.response(units=11 + 10 * index)] for index, host in enumerate(HOSTS)
    })
    transport.supports_concurrent_requests = True
    source = support.new_source(transport)
    signal = Event()
    now = [0.0]
    deadline = RunDeadline(duration=300, clock=lambda: now[0])
    applied = []

    def finishing_map(function, items, **kwargs):
        result = ordered_parallel_map(function, items, **kwargs)
        if kwargs.get("thread_name_prefix") == "ahrefs-exact":
            if boundary == "deadline":
                now[0] = 300.0
            else:
                signal.set()
        return result

    monkeypatch.setattr(engine, "_ordered_parallel_map", finishing_map)
    monkeypatch.setattr(_exact, "apply_exact_metric", lambda *args: applied.append(args))
    cancel_scope = concurrent_cancellation(signal) if boundary == "generic" else nullcontext()
    source_scope = source._collection_abort_scope(signal) if boundary == "source" else nullcontext()
    with activate_run_deadline(deadline), cancel_scope, source_scope:
        result = support.run_collect(source, tmp_path)
        assert result.status is ResultStatus.FAILED
        assert result.failure == "incomplete"
        if boundary == "source":
            assert source._collection_abort_event() is signal
    assert applied == [] and not (tmp_path / "raw.json").exists()
    assert len(transport.calls) == 4
    assert [row.measured_units for row in support.exact_rows(source)] == [11, 21, 31, 41]
    assert source._collection_abort_event() is None
    assert signal.is_set() is (boundary != "deadline")
    support.assert_cumulative_accounting(source)


def test_generic_cancellation_after_first_observed_page_stops_next_request(monkeypatch, tmp_path):
    transport = support.ScriptedTransport({support.CLIENT: [
        support.response(["spam.example"], units=17), support.response(units=97),
    ]})
    source = support.new_source(transport)
    signal = Event()
    original_consume = source._consume_response

    def consume(response, **kwargs):
        body = original_consume(response, **kwargs)
        if kwargs.get("cost_key") == support.EXACT:
            signal.set()
        return body

    monkeypatch.setattr(source, "_consume_response", consume)
    with concurrent_cancellation(signal):
        result = support.run_collect(source, tmp_path)
    assert not result.ok and result.document is None
    assert transport.calls == [(support.CLIENT, 0)]
    assert [row.measured_units for row in support.exact_rows(source)] == [17]
    assert signal.is_set() and not (tmp_path / "raw.json").exists()
    support.assert_cumulative_accounting(source)


def test_validation_after_paid_response_keeps_charge_without_exact_publication(monkeypatch, tmp_path):
    transport = support.ScriptedTransport({})
    source = support.new_source(transport)
    original = source.exact_non_spam_refdomains

    def wrong_target(*args, **kwargs):
        evidence = original(*args, **kwargs)
        assert evidence is not None
        return replace(evidence, target="wrong.example")

    monkeypatch.setattr(source, "exact_non_spam_refdomains", wrong_target)
    result = support.run_collect(source, tmp_path)
    assert not result.ok and result.document is None
    assert "target does not match subject" in result.error
    assert transport.calls == [(support.CLIENT, 0)]
    assert [row.measured_units for row in support.exact_rows(source)] == [31]
    assert not (tmp_path / "raw.json").exists()
    support.assert_cumulative_accounting(source)


@pytest.mark.parametrize("actual, expected", [(None, 0), (0, 0), (17, 17)])
def test_observed_cache_hit_keeps_actual_cost_precedence_and_record_cardinality(tmp_path, actual, expected):
    first = support.response(["spam.example"], units=0 if actual is None else actual)
    if actual is None:
        first.headers.pop("X-API-Units-Cost-Total-Actual")
    source = support.new_source(support.ScriptedTransport({support.CLIENT: [
        first, SourceTimeout("unknown failed response billing"),
    ]}))
    result = support.run_collect(source, tmp_path)
    assert not result.ok
    rows = support.exact_rows(source)
    assert len(rows) == 1 and rows[0].measured_units == expected
    assert rows[0].modeled_units == 50 and not rows[0].failed
    support.assert_cumulative_accounting(source)


def exact_phase(source, profiles, scratch=None):
    scratch = scratch if scratch is not None else Scratch()
    bindings = _exact._ExactBindings(
        fetch=telemetry.fetch,
        validate=lambda evidence, domain, profile: _exact.validate_exact_evidence(
            evidence, domain, profile, normalize=lambda value: value,
        ),
        merge_journal=telemetry.merge_scratch,
        default_implementation=lambda: MetricSource.exact_non_spam_refdomains,
        parallel_map=ordered_parallel_map,
    )
    _exact.acquire_exact_nonspam(
        source, profiles, on=support.DAY, year_ago=support.DAY - timedelta(days=365),
        scratch=scratch, bindings=bindings, commit_telemetry=None,
    )
    return scratch


def profiles():
    return [{"domain": host, "metrics": {"referring_domains": {"value": 20}}} for host in HOSTS]


@pytest.mark.parametrize("parallelism", [1, 4])
def test_custom_captureless_source_needs_no_ledger_sink(parallelism):
    calls = []

    class Source:
        _collection_parallelism = parallelism

        def exact_non_spam_refdomains(self, host, **kwargs):
            calls.append(host)
            return ExactNonSpamRefdomains(host, 10, 7, "custom-offline")

    subjects = profiles()
    scratch = exact_phase(Source(), subjects)
    assert sorted(calls) == sorted(HOSTS)
    assert [row["subject"] for row in scratch.call_log] == list(HOSTS)
    assert scratch.successful_calls == 0
    assert all(profile["metrics"]["referring_domains_non_spam"]["value"] == 10 for profile in subjects)
    assert all(profile["metrics"]["referring_domains_non_spam_year_ago"]["value"] == 7 for profile in subjects)


@pytest.mark.parametrize("case", ["empty", "absent", "default", "disabled", "refused", "optional-none"])
def test_empty_optional_and_default_source_paths_remain_compatible(case):
    calls = []

    class Source:
        def exact_non_spam_refdomains(self, host, **kwargs):
            calls.append(host)
            return None

    source = Source()
    subjects = [] if case == "empty" else profiles()
    if case == "absent":
        source.exact_non_spam_refdomains = None
    elif case == "default":
        Source.exact_non_spam_refdomains = MetricSource.exact_non_spam_refdomains
    elif case in {"disabled", "refused"}:
        source.exact_nonspam_row_budget = 0 if case == "disabled" else 1
    scratch = exact_phase(source, subjects)
    assert calls == (list(HOSTS) if case == "optional-none" else [])
    assert all("referring_domains_non_spam" not in profile["metrics"] for profile in subjects)
    if case != "optional-none":
        assert scratch.call_log == []


def test_successful_serial_metric_application_stays_immediate():
    subjects = profiles()
    calls = []

    class Source:
        def exact_non_spam_refdomains(self, host, **kwargs):
            index = len(calls)
            assert all("referring_domains_non_spam" in p["metrics"] for p in subjects[:index])
            assert all("referring_domains_non_spam" not in p["metrics"] for p in subjects[index:])
            calls.append(host)
            return ExactNonSpamRefdomains(host, 10, None, "custom-offline")

    exact_phase(Source(), subjects)
    assert calls == list(HOSTS)


@pytest.mark.parametrize("error_type", [CollectSourceError, KeyboardInterrupt])
def test_unwrapped_worker_exception_identity_and_detail_survive(error_type):
    primary = error_type("original detail")
    calls = []

    class Source:
        def exact_non_spam_refdomains(self, host, **kwargs):
            calls.append(host)
            raise primary

    scratch = Scratch()
    with pytest.raises(error_type) as caught:
        exact_phase(Source(), profiles(), scratch)
    assert caught.value is primary and str(caught.value) == "original detail"
    assert calls == [support.CLIENT]
    assert [row["subject"] for row in scratch.call_log] == [support.CLIENT]


def test_typed_incomplete_error_keeps_fields_and_identity():
    primary = CollectIncompleteError(support.CLIENT, "exact_non_spam_refdomains", "original", kind="incomplete", status_code=502)

    class Source:
        def exact_non_spam_refdomains(self, host, **kwargs):
            raise primary

    with pytest.raises(CollectIncompleteError) as caught:
        exact_phase(Source(), profiles())
    assert caught.value is primary
    assert (primary.subject, primary.endpoint, primary.kind, primary.status_code) == (
        support.CLIENT, "exact_non_spam_refdomains", "incomplete", 502,
    )
    assert str(primary) == "client.example exact_non_spam_refdomains: original"
