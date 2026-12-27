"""Free-call causes survive preflight without changing refusal or requests."""

from datetime import date
import json
from types import SimpleNamespace

import pytest

from linkscope.preflight_evidence import evaluate_preflight_evidence
from linkscope.pipeline.logging import RunLog
from linkscope.pipeline.steps import _record_preflight
from linkscope.sources._safe_diagnostics import balance_diagnostic
from linkscope.sources.ahrefs import AhrefsSource, HttpResponse, PATHS
from tests.offline_ahrefs import DUMMY_API_KEY, block_sockets
from tests import test_vendor_context_collection as vendor


@pytest.fixture(autouse=True)
def sockets_blocked():
    with block_sockets():
        yield


def evaluate(source, **kwargs):
    return evaluate_preflight_evidence(source, 3, today=date(2026, 10, 30), remaining=None,
                                      reset_day=14, dept_daily_use=0, unknown_policy="refuse",
                                      reserve="model", report_units=10, **kwargs)


class Transport:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def request(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def source(result):
    transport = Transport(result)
    instance = AhrefsSource(transport=transport, api_key=DUMMY_API_KEY, retries=0,
                            sleep=lambda _seconds: None, clock=lambda: 0.0)
    return instance, transport


@pytest.mark.parametrize("result,category,exception_class,status", [
    (HttpResponse(401, body={"error": "private secret"}), "http_error", "SourceHttpError", 401),
    (HttpResponse(503, body={"error": "private secret"}), "http_error", "SourceHttpError", 503),
    (TimeoutError("private secret"), "transport_timeout", "SourceTimeout", None),
    (ConnectionError("private secret"), "transport_connection", "ConnectionError", None),
    (ValueError("private secret"), "response_decode_error", "ValueError", None),
    (RuntimeError("private secret"), "unexpected_error", "OtherError", None),
])
def test_error_cause_is_finite_and_only_one_free_call(result, category, exception_class, status):
    instance, transport = source(result)
    evidence = evaluate(instance)
    assert evidence.reason == "unknown_balance" and evidence.allowed is False
    assert evidence.measurement_diagnostic == dict(category=category, http_status=status,
                                                   exception_class=exception_class, fields=None)
    assert len(transport.calls) == 1 and transport.calls[0][1] == PATHS["limits-and-usage"]
    assert instance.ledger == []
    assert "private" not in json.dumps(evidence.measurement_diagnostic)


@pytest.mark.parametrize("body,category,expected", [
    ({}, "response_malformed", None),
    ({"error": "private"}, "provider_error", None),
    ({"limits_and_usage": {}}, "parsed_balance_unknown", "missing"),
    ({"limits_and_usage": {"units_limit_workspace": None}}, "parsed_balance_unknown", "null"),
    ({"limits_and_usage": {"units_limit_workspace": "private"}}, "parsed_balance_unknown", "invalid"),
    ({"limits_and_usage": {"units_limit_workspace": 100000, "units_usage_workspace": 0}}, "balance_known", "present"),
])
def test_parsed_balance_shape_and_admission_preserved(body, category, expected):
    instance, transport = source(HttpResponse(200, body=body))
    evidence = evaluate(instance)
    diagnostic = evidence.measurement_diagnostic
    assert diagnostic["category"] == category
    assert evidence.allowed is (category == "balance_known")
    if expected is not None:
        assert diagnostic["fields"]["workspace_limit"] == expected
    assert len(transport.calls) == 1 and "private" not in json.dumps(diagnostic)


def test_preflight_record_keeps_safe_projection_and_legacy_records_unchanged():
    instance, _ = source(HttpResponse(403, body={"error": "private"}))
    safe = evaluate(instance).measurement_diagnostic
    log = RunLog(run_id="diagnostic-test")
    _record_preflight(log, [{"kind": "preflight", "allowed": False, "reason": "unknown_balance",
                             "measurement_diagnostic": safe}])
    assert log.records()[0]["measurement_diagnostic"] == safe
    legacy = RunLog(run_id="legacy-test")
    _record_preflight(legacy, [{"kind": "preflight", "allowed": False, "reason": "unknown_balance"}])
    assert "measurement_diagnostic" not in legacy.records()[0]
    safe["http_status"] = True
    assert balance_diagnostic(safe) is None


def test_source_unavailable_and_injected_unknown_still_refuse():
    assert evaluate(None).measurement_diagnostic["category"] == "source_unavailable"
    injected = SimpleNamespace(limits_and_usage=lambda: SimpleNamespace(remaining=None, reset_day=None))
    evidence = evaluate(injected)
    assert evidence.reason == "unknown_balance" and not evidence.allowed
    assert evidence.measurement_diagnostic["category"] == "parsed_balance_unknown"


@pytest.mark.parametrize("response,category", [
    (HttpResponse(status_code=401, body={"error": "private secret"}), "http_error"),
    (HttpResponse(status_code=200, body={"limits_and_usage": {"units_limit_workspace": "private"}}), "parsed_balance_unknown"),
])
def test_real_collect_preflight_logs_cause_before_failed_run(tmp_path, response, category):
    from linkscope.pipeline import runner

    instance = vendor.source()
    calls = []

    def request(method, path, **kwargs):
        calls.append(path)
        return response

    instance._transport.request = request
    settings = vendor.settings()
    settings.pop("remaining_units", None)
    result = runner.run_pipeline(vendor.CLIENT, list(vendor.RIVALS), settings,
                                 outdir=tmp_path, source=instance, run_id=vendor.RUN_ID,
                                 classification_mode="host", stop_after="classify")
    assert result.status.value == "FAILED"
    run = json.loads((tmp_path / "run.json").read_bytes())
    preflight = next(record for record in run["log"]["records"] if record["event"] == "preflight")
    assert preflight["reason"] == "unknown_balance" and preflight["allowed"] is False
    diagnostic = preflight["measurement_diagnostic"]
    assert diagnostic["category"] == category and balance_diagnostic(diagnostic) == diagnostic
    if category == "http_error":
        assert diagnostic["http_status"] == 401
    else:
        assert diagnostic["fields"]["workspace_limit"] == "invalid"
        assert diagnostic["fields"]["key_limit"] == "missing"
    assert calls == [PATHS["limits-and-usage"]] and instance.ledger == []
    assert "private" not in json.dumps(preflight)
