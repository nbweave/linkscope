"""Offline characterization of request, successful-response accounting and exact-G callers."""

from __future__ import annotations

import copy
import socket
from contextlib import nullcontext
from dataclasses import fields, is_dataclass
from datetime import date
from threading import Event, RLock
from types import SimpleNamespace

import pytest

from linkscope.sources import ahrefs
from linkscope.pipeline.deadline import RunDeadline, activate_run_deadline


DUMMY = "wave5-offline-placeholder-not-a-credential"
TODAY = date(2026, 9, 6)
HOST = "client.example"


def deny_socket(*args, **kwargs):
    raise AssertionError("Wave 5 prohibits network access")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(socket, "create_connection", deny_socket)
    monkeypatch.setattr(socket, "getaddrinfo", deny_socket)
    monkeypatch.setattr(socket.socket, "connect", deny_socket)
    monkeypatch.setattr(socket.socket, "connect_ex", deny_socket)
    monkeypatch.setattr(ahrefs, "HttpxTransport", deny_socket)


def freeze(value):
    if is_dataclass(value) and not isinstance(value, type):
        return (type(value).__name__, [(field.name, freeze(getattr(value, field.name))) for field in fields(value)])
    if isinstance(value, dict):
        return [(key, freeze(item)) for key, item in value.items()]
    if isinstance(value, (tuple, list)):
        return [freeze(item) for item in value]
    if isinstance(value, float) and value != value:
        return "float:nan"
    return value


def new_source(module, transport, clock, sleep, case):
    """Exercise real request methods without constructor/environment/live-client access."""
    source = object.__new__(module.AhrefsSource)
    source._api_key = DUMMY
    source._transport = transport
    source._owns_transport = case.get("owns", False)
    source._timeout = case.get("timeout", 20.0)
    source._retries = case.get("retries", 2)
    source._pauses = tuple(case.get("pauses", (2.0, 5.0)))
    source._report_budget = case.get("budget", 140.0)
    source._clock, source._sleep, source._today = clock, sleep, TODAY
    source._state_lock = RLock()
    source._started_at = None
    source._field_cost_mode = case.get("mode", "vendor")
    source._plan = SimpleNamespace(row_cap=case.get("row_cap", 2))
    source._row_limits = SimpleNamespace(anchors=2)
    source.planned_upper_units = source.requested_rows = source.returned_rows = 0
    source.measured_units = source.units_consumed = source.paid_calls = 0
    source.ledger = []
    source.exact_nonspam_row_budget = case.get("exact_budget", 10)
    source._live_refdomains = copy.deepcopy(case.get("totals", {HOST: 3}))
    source._exact_nonspam_rows_reserved = 0
    source._admitted_exact_nonspam_hosts = set()
    source._exact_nonspam_budget_refused = False
    return source


def observe_case(module, case):
    events, calls, header_refs, waits = [], [], [], []
    now = [0.0]
    abort = Event()
    if case.get("cancel") == "before":
        abort.set()
    specs = copy.deepcopy(case.get("responses", [{"body": {"pages": [{"url": "https://client.example/"}]}}]))
    params = copy.deepcopy(case.get("params", {"target": HOST, "limit": 25, "select": "url,ur"}))

    class Body(dict):
        def get(self, key, default=None):
            events.append(("body-get", key))
            if case.get("body_fail"):
                raise ValueError("body access failed")
            return super().get(key, default)

    class Headers(dict):
        def items(self):
            events.append("headers-items")
            if case.get("headers_fail"):
                raise ValueError("headers access failed")
            return super().items()

    class Response:
        def __init__(self, spec):
            self.spec = spec
            raw = spec.get("body")
            self.raw = Body(raw) if isinstance(raw, dict) else raw

        @property
        def status_code(self):
            events.append("status")
            return self.spec.get("status", 200)

        @property
        def retry_after(self):
            events.append("retry-after")
            if case.get("retry_after_fail"):
                raise ValueError("retry-after access failed")
            return self.spec.get("retry_after")

        def json(self):
            events.append("json")
            if self.spec.get("json_error"):
                raise ValueError("JSON decode failed")
            return self.raw

        @property
        def headers(self):
            events.append("headers")
            raw = self.spec.get("headers", {})
            return Headers(raw) if isinstance(raw, dict) else raw

        @property
        def text(self):
            events.append("text")
            return self.spec.get("text", "")

    class Transport:
        closed = 0
        last_response = None

        def request(self, method, path, *, params, headers, timeout):
            assert len(calls) < 20, "unbounded request sequence"
            calls.append((method, path, freeze(params), list(headers.items()), timeout,
                          params is original_params, not header_refs or headers is header_refs[0]))
            header_refs.append(headers)
            events.append("request")
            spec = specs.pop(0) if specs else {"body": {"refdomains": []}}
            now[0] = spec.get("after_time", now[0])
            if case.get("cancel") == "after-call":
                abort.set()
            error = spec.get("error")
            if error:
                cls = {"timeout": TimeoutError, "connection": ConnectionError,
                       "source-timeout": module.SourceTimeout, "value": ValueError}[error]
                raise cls(spec.get("message", "synthetic failure"))
            self.last_response = Response(spec)
            return self.last_response

        def close(self):
            events.append("close")
            self.closed += 1

    def sleep(seconds):
        events.append("sleep")
        waits.append(seconds)
        now[0] += seconds
        if case.get("cancel") == "sleep":
            abort.set()

    original_params = params
    transport = Transport()
    source = new_source(module, transport, lambda: now[0], sleep, case)
    run = RunDeadline(duration=case.get("run_budget", 300), clock=lambda: now[0])
    active = activate_run_deadline(run) if case.get("active") else nullcontext()
    captured = []
    capture = source._capture_collection_telemetry() if case.get("capture") else nullcontext(captured)
    with active, source._collection_abort_scope(abort), capture as captured:
        try:
            if case.get("exact"):
                result = source.exact_non_spam_refdomains(HOST, today=TODAY)
            elif "cohort" in case:
                result = source.admit_exact_nonspam_cohort(case["cohort"])
            else:
                result = source._request("/v3/site-explorer/top-pages", params,
                                         cost_key=case.get("cost_key", "top-pages"),
                                         rows=case.get("rows", 25), per_row=case.get("per_row"),
                                         charge=case.get("charge", True))
            outcome = ("return", freeze(result),
                       transport.last_response is not None and result is transport.last_response.raw)
        except BaseException as error:
            cause = error.__cause__
            outcome = ("raise", type(error).__name__, str(error),
                       None if cause is None else (type(cause).__name__, str(cause), cause is error))
    before_commit = (source.paid_calls, len(source.ledger))
    if case.get("capture"):
        source._commit_collection_telemetry(captured)
    state = (
        source.planned_upper_units, source.requested_rows, source.returned_rows,
        source.measured_units, source.units_consumed, source.paid_calls,
        [freeze(item.to_dict()) for item in source.ledger],
        source._exact_nonspam_rows_reserved, sorted(source._admitted_exact_nonspam_hosts),
        source._exact_nonspam_budget_refused, abort.is_set(),
    )
    assert transport.closed == 0
    source.close()
    return outcome, events, calls, waits, state, before_commit, transport.closed


@pytest.mark.parametrize("body", [None, [], "junk", {}, {"pages": []}, {"pages": ()}, {"pages": [1, 2]}, {"error": "payload error"}])
@pytest.mark.parametrize("charge", [True, False])
def test_success_body_identity_and_optional_charge(body, charge):
    observed = observe_case(ahrefs, {"responses": [{"body": body}], "charge": charge})
    assert observed[0] == ("return", freeze(body), True)
    assert observed[4][5] == int(charge)
    assert observed[1][:5] == ["request", "status", "retry-after", "json", "headers"]
    assert observed[2][0][-2:] == (True, True)


@pytest.mark.parametrize("status", [400, 401, 403, 404, 418, 429, 500, 502, 503, 504])
def test_http_failure_precedes_success_accounting(status):
    observed = observe_case(ahrefs, {"responses": [{"status": status, "body": {"error": "bad query"}}],
                                    "retries": 0, "headers_fail": True})
    assert observed[0][:3] == ("raise", "SourceHttpError", f"source HTTP {status}: bad query")
    assert observed[4][5] == 0
    assert "headers" not in observed[1]
    assert observed[4][-1] is (status in {401, 403, 429, 500, 502, 503, 504})


@pytest.mark.parametrize("status", [429, 503, 500])
def test_retry_after_is_only_authoritative_for_429(status):
    result = observe_case(ahrefs, {"responses": [{"status": status, "retry_after": 7}, {"body": {}}]})
    assert result[3] == ([7.0] if status == 429 else [2.0])
    assert len(result[2]) == 2 and result[4][5] == 1
    assert result[2][1][-2:] == (True, True)


@pytest.mark.parametrize("case", [{"charge": False}, {"cost_key": None}, {"cost_key": ""}])
def test_free_response_still_validates_headers(case):
    result = observe_case(ahrefs, {**case, "headers_fail": True})
    assert result[0][:3] == ("raise", "ValueError", "headers access failed")
    assert result[4][5] == 0


def test_json_failure_precedes_headers_and_rows():
    result = observe_case(ahrefs, {"responses": [{"json_error": True}], "headers_fail": True, "rows": -1})
    assert result[0][:3] == ("raise", "ValueError", "JSON decode failed")
    assert "headers" not in result[1] and result[4][5] == 0


def test_header_failure_precedes_returned_rows():
    result = observe_case(ahrefs, {"headers_fail": True, "body_fail": True})
    assert result[0][:3] == ("raise", "ValueError", "headers access failed")
    assert not any(isinstance(event, tuple) and event[0] == "body-get" for event in result[1])


@pytest.mark.parametrize("actual", ["0", "17", True, "-1", "1.5", None])
def test_vendor_actual_and_allowlist_preserve_accounting(actual):
    result = observe_case(ahrefs, {"responses": [{"body": {"pages": []}, "headers": {
        "X-API-Units-Cost-Total-Actual": actual, "X-API-Cache": " HIT ",
        "Authorization": DUMMY, "Set-Cookie": "not-for-ledger"}}]})
    # Documented cache hit with no valid actual usage is 0, not modeled 50.
    # Valid non-negative actual still wins ("0" and "17").
    assert result[4][3] == ({"0": 0, "17": 17}.get(actual, 0))
    assert DUMMY not in repr(result[4]) and "not-for-ledger" not in repr(result[4])


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("after", [139.999, 140.0, 300.0])
def test_exact_response_deadline_precedes_json(active, after):
    result = observe_case(ahrefs, {"active": active, "responses": [{"after_time": after, "body": {}}]})
    if after < 140:
        assert result[0][0] == "return" and result[4][5] == 1
    else:
        assert result[0][1] == "SourceTimeout" and "json" not in result[1]
        assert len(result[2]) == 1 and result[4][5] == 0


@pytest.mark.parametrize("cancel", ["before", "after-call", "sleep"])
def test_cancellation_boundary_and_buffered_accounting(cancel):
    case = {"cancel": cancel, "capture": True}
    if cancel == "sleep":
        case["responses"] = [{"status": 429}]
    result = observe_case(ahrefs, case)
    if cancel == "after-call":
        # Base accepts an already returned success; the next attempt checks cancellation.
        assert result[0][0] == "return" and result[4][5] == 1
    else:
        assert result[0][1] == "ConcurrentWorkCancelled" and result[4][5] == 0
    assert result[5] == (0, 0)


@pytest.mark.parametrize("owns", [False, True])
def test_only_owner_closes_injected_fake(owns):
    assert observe_case(ahrefs, {"owns": owns})[6] == int(owns)


def test_exact_pagination_requires_explicit_empty_terminal_page():
    result = observe_case(ahrefs, {"exact": True, "responses": [
        {"body": {"refdomains": [{"domain": "a.example"}, {"domain": "b.example"}]}},
        {"body": {"refdomains": []}},
    ]})
    assert result[0][0] == "return"
    assert dict(result[0][1][1])["current"] == 1
    assert result[4][5] == 2 and result[4][7] == 3
    params = dict(result[2][1][2])
    assert '"gt","b.example"' in params["where"] and params["limit"] == 1


@pytest.mark.parametrize("terminal", [{}, {"refdomains": None}, {"refdomains": [], "error": "bad"},
                                     {"refdomains": [{"domain": "a.example"}]}])
def test_exact_malformed_terminal_never_becomes_population_evidence(terminal):
    result = observe_case(ahrefs, {"exact": True, "responses": [
        {"body": {"refdomains": [{"domain": "a.example"}, {"domain": "b.example"}]}},
        {"body": terminal},
    ]})
    assert result[0][0:2] == ("return", None)
    assert result[4][5] == 2


@pytest.mark.parametrize("status", [400, 401, 403, 404, 429, 500])
def test_exact_refusal_mapping_and_redaction(status):
    result = observe_case(ahrefs, {"exact": True, "retries": 0,
                                 "responses": [{"status": status, "body": {"error": "synthetic vendor detail"}}]})
    if status in (401, 403):
        assert result[0][1] == "SourceHttpError"
        assert result[4][6] == []
    else:
        assert result[0][0:2] == ("return", None)
        assert "synthetic vendor detail" not in repr(result[4][6])
        assert len(result[4][6]) == 1
    assert result[4][5] == 0 and result[4][3] == 0


def test_free_call_does_not_eagerly_count_rows():
    result = observe_case(ahrefs, {"charge": False, "body_fail": True})
    assert result[0][0] == "return" and result[4][5] == 0
    assert not any(isinstance(event, tuple) and event[0] == "body-get" for event in result[1])


def test_existing_decode_header_and_row_monkeypatch_points(monkeypatch):
    seen = []
    original = ahrefs._as_json

    def decode(response):
        seen.append("decode")
        return original(response)

    def headers(raw):
        seen.append("headers")
        return {"x-api-units-cost-total-actual": 7}

    def count(body, cost_key):
        seen.append(("rows", cost_key))
        return 9

    monkeypatch.setattr(ahrefs, "_as_json", decode)
    monkeypatch.setattr(ahrefs, "_parse_vendor_headers", headers)
    monkeypatch.setattr(ahrefs, "_returned_row_count", count)
    result = observe_case(ahrefs, {})
    assert seen == ["decode", "headers", ("rows", "top-pages")]
    assert result[4][2:4] == (9, 7)


def test_admission_refusal_is_zero_unit_and_no_request():
    result = observe_case(ahrefs, {"cohort": [HOST, "other.example"],
                                 "totals": {HOST: 3, "other.example": 4}, "exact_budget": 6})
    assert result[0][0:2] == ("return", False)
    assert result[2] == [] and result[4][3:6] == (0, 0, 0)
    assert result[4][7:10] == (0, [], True)
