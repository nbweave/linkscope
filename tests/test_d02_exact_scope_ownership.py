"""Custom scope ownership must not weaken the fatal exact-G handoff boundary."""

from contextlib import contextmanager
from datetime import date

import pytest

from linkscope.collect import engine
from linkscope.collect.models import CollectIncompleteError, CollectSourceError
from linkscope.sources.base import ExactNonSpamRefdomains
from tests import test_d02_exact_compatibility as compatibility
from tests import test_d02_exact_failure_telemetry as support
from tests import test_d02_exact_handoff_failures as handoff
from tests.test_d02_exact_failure_telemetry import offline as offline


@pytest.mark.parametrize("suppress", [False, True])
def test_abort_scope_cleanup_cannot_replace_or_suppress_credentials(monkeypatch, tmp_path, suppress):
    transport = support.ScriptedTransport({support.CLIENT: [
        support.response(["spam.example"], units=17),
        support.response(status=401, body={"error": "original credentials rejection"}),
    ]})
    source = support.new_source(transport)
    original_scope = source._collection_abort_scope
    errors = handoff.observe_fetch_errors(monkeypatch)

    @contextmanager
    def scope(event):
        with original_scope(event):
            try:
                yield
            except (CollectIncompleteError, CollectSourceError):
                if not suppress:
                    raise RuntimeError("secondary scope failure")

    monkeypatch.setattr(source, "_collection_abort_scope", scope)
    result = support.run_collect(source, tmp_path)
    assert not result.ok and result.document is None
    assert len(errors) == 1 and result.error == str(errors[0])
    assert result.failure == "credentials"
    assert transport.calls == [(support.CLIENT, 0), (support.CLIENT, 1)]
    assert [row.measured_units for row in support.exact_rows(source)] == [17]
    assert source._collection_abort_event() is None
    assert not (tmp_path / "raw.json").exists()
    support.assert_cumulative_accounting(source)


def test_empty_capture_is_compatible_without_a_commit_sink():
    entered = []

    class Source:
        @contextmanager
        def _capture_collection_telemetry(self):
            entered.append("capture")
            yield []

        def exact_non_spam_refdomains(self, host, **kwargs):
            return ExactNonSpamRefdomains(host, 10, None, "custom-offline")

    subjects = compatibility.profiles()
    scratch = compatibility.exact_phase(Source(), subjects)
    assert entered == ["capture"] * 4
    assert [row["subject"] for row in scratch.call_log] == list(compatibility.HOSTS)
    assert all(p["metrics"]["referring_domains_non_spam"]["value"] == 10 for p in subjects)


def test_acquire_exact_subject_propagates_swallowed_typed_error(monkeypatch):
    primary = CollectSourceError("original credentials rejection")
    transport = support.ScriptedTransport({
        support.CLIENT: [
            support.response(["spam.example"], units=17),
            primary,
        ]
    })
    source = support.new_source(transport)
    source._live_refdomains[support.CLIENT] = 100
    original_capture = source._capture_collection_telemetry

    captured_telemetry = []

    @contextmanager
    def capture():
        with original_capture() as captured:
            captured_telemetry.append(captured)
            try:
                yield captured
            except (CollectIncompleteError, CollectSourceError):
                pass

    monkeypatch.setattr(source, "_capture_collection_telemetry", capture)
    profile = {"domain": support.CLIENT, "metrics": {"referring_domains": {"value": 100}}}
    with pytest.raises(CollectSourceError) as caught:
        engine._acquire_exact_subject(
            source, profile, on=support.DAY, year_ago=date(2025, 9, 13),
        )
    assert caught.value is primary
    assert len(captured_telemetry) == 1
    assert [row.measured_units for row in captured_telemetry[0]] == [17]
