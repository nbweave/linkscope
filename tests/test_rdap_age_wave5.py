"""RDAP event and failure characterization; no real transport or socket is allowed."""

from __future__ import annotations

import copy
import socket
from datetime import date
from threading import Event
from unittest.mock import patch

import pytest

from linkscope import fetch
from linkscope.modules import rdap
from linkscope.pipeline.concurrency import concurrent_cancellation
from linkscope.pipeline.deadline import RunDeadline, activate_run_deadline, current_deadline

HOST = "client.example"
REGISTRY = "https://registry.example/v1/"
TODAY = date(2026, 9, 6)
GOOD = {"eventAction": "registration", "eventDate": "2020-01-02T12:34:56Z"}


def deny_socket(*args, **kwargs):
    raise AssertionError("Wave 5 prohibits network access")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(socket, "create_connection", deny_socket)
    monkeypatch.setattr(socket, "getaddrinfo", deny_socket)
    monkeypatch.setattr(socket.socket, "connect", deny_socket)
    monkeypatch.setattr(socket.socket, "connect_ex", deny_socket)


class TracedMap(dict):
    def __init__(self, values, events, label, fail=None):
        super().__init__(values)
        self.events, self.label, self.fail = events, label, fail

    def get(self, key, default=None):
        self.events.append((self.label, key))
        if key == self.fail:
            raise ValueError(f"{self.label}:{key}")
        return super().get(key, default)


def observe_case(module, case):
    """Record ordered result, failures, accesses, retries, cache and context state."""
    clock, waits, accesses, calls = [0.0], [], [], []
    abort = Event()
    if case.get("cancel") == "before":
        abort.set()
    body = copy.deepcopy(case.get("body", {"events": [GOOD]}))
    if isinstance(body, dict):
        events = body.get("events")
        if isinstance(events, list):
            body["events"] = [
                TracedMap(event, accesses, f"event-{i}", case.get("event_fail"))
                if isinstance(event, dict) else event for i, event in enumerate(events)
            ]
        body = TracedMap(body, accesses, "payload", case.get("payload_fail"))
    attempts = [0]
    failures = list(case.get("failures", ()))

    class Transport:
        def fetch(self, url):
            calls.append(url)
            if url == module.IANA_BOOTSTRAP_URL:
                return fetch.PageResponse(body=case.get("bootstrap", {
                    "services": [[["example"], [REGISTRY]]]}))
            attempts[0] += 1
            clock[0] = case.get("after_call_time", clock[0])
            if case.get("cancel") == "after-call":
                abort.set()
            if failures:
                kind = failures.pop(0)
                if isinstance(kind, int):
                    return fetch.PageResponse(status_code=kind, headers=case.get("headers", {}))
                raise kind("synthetic transport failure")
            return fetch.PageResponse(status_code=case.get("status", 200), body=body,
                                      headers=case.get("headers", {}))

    def sleep(seconds):
        waits.append(seconds)
        clock[0] += seconds
        if case.get("cancel") == "sleep":
            abort.set()

    transport = Transport()
    run = RunDeadline(duration=case.get("duration", 300), clock=lambda: clock[0])
    before = current_deadline()
    with patch.object(module.time, "monotonic", lambda: clock[0]), patch.object(fetch.time, "sleep", sleep):
        with concurrent_cancellation(abort), activate_run_deadline(run):
            try:
                result = module.lookup_domain_age(case.get("host", HOST), transport, today=TODAY)
                outcome = ("return", list(result.items()) if isinstance(result, dict) else result)
            except BaseException as error:
                outcome = ("raise", type(error).__qualname__, str(error))
    cached = module._cache_get(transport)
    cache = None if cached is None else (cached.expires_at, list(cached.registries.items()))
    return outcome, calls, waits, accesses, cache, current_deadline() is before


@pytest.mark.parametrize(
    ("body", "registration"),
    [
        ({"events": [GOOD]}, "2020-01-02"),
        ({"events": [GOOD, {"action": " REGISTERED ", "date": "2010-03-04"}]}, "2010-03-04"),
        ({"events": [{"eventAction": "", "action": "create", "eventDate": "", "date": "2011-02-03"}]}, "2011-02-03"),
        ({"events": [None, 1, "junk", {}, GOOD]}, "2020-01-02"),
        ({"events": [{"eventAction": "updated", "eventDate": "1900-01-01"}, GOOD]}, "2020-01-02"),
        ({"events": [{"eventAction": "registration", "eventDate": "invalid", "date": "1900-01-01"}, GOOD]}, "2020-01-02"),
        ({"events": [{"eventAction": "registration", "eventDate": "2099-01-01"}]}, "2099-01-01"),
        ('{"events":[{"action":"create","date":"2012-04-05"}]}', "2012-04-05"),
        (b'{"events":[{"action":"create","date":"2012-04-05"}]}', "2012-04-05"),
        ({}, None), ({"events": ()}, None), ({"events": (GOOD,)}, None),
        ({"events": 123}, None), ({"events": None}, None),
        ({"events": []}, None), ([], None), (None, None), (True, None),
        ("junk", None), (b"\xff", None), ("null", None), (" ", None),
    ],
)
def test_response_and_event_dialects(body, registration):
    outcome, calls, waits, _, cache, restored = observe_case(rdap, {"body": body})
    expected = None if registration is None else [
        ("available", True), ("registration_date", registration),
        ("age_years", max(0.0, (TODAY - date.fromisoformat(registration)).days / 365.25)),
        ("source", "rdap"),
    ]
    assert outcome == ("return", expected)
    assert calls == [rdap.IANA_BOOTSTRAP_URL, f"{REGISTRY}domain/{HOST}"]
    assert waits == [] and cache is not None and restored


@pytest.mark.parametrize("status", [None, 201, 204, 400, 401, 403, 404, 429, 500, 502, 503, 504])
def test_status_is_rejected_before_body_access(status):
    outcome, calls, waits, accesses, _, _ = observe_case(rdap, {
        "status": status, "payload_fail": "events"})
    assert outcome == ("return", None)
    assert accesses == []
    assert len(calls) == (3 if status in fetch.RETRYABLE_STATUS else 2)
    assert waits == ([3.0] if status in fetch.RETRYABLE_STATUS else [])


@pytest.mark.parametrize("failure", [TimeoutError, ConnectionError, ValueError, RuntimeError])
def test_transport_failures_preserve_retry_classification(failure):
    outcome, calls, waits, *_ = observe_case(rdap, {"failures": [failure]})
    retryable = failure in (TimeoutError, ConnectionError)
    assert outcome[0] == "return"
    assert (outcome[1] is not None) is retryable
    assert len(calls) == (3 if retryable else 2)
    assert waits == ([3.0] if retryable else [])


@pytest.mark.parametrize("cancel", ["before", "after-call", "sleep"])
def test_cancellation_is_never_swallowed(cancel):
    result = observe_case(rdap, {"cancel": cancel, "failures": [429]})
    assert result[0] == ("raise", "ConcurrentWorkCancelled", "concurrent work cancelled by coordinator")
    assert len(result[1]) == (0 if cancel == "before" else 2)
    assert result[5]


@pytest.mark.parametrize(
    ("case", "kind", "calls", "waits"),
    [
        ({"after_call_time": 20}, "return", 2, []),
        ({"after_call_time": 300}, "raise", 2, []),
        ({"duration": 0}, "raise", 0, []),
        ({"failures": [429], "headers": {"Retry-After": "20"}}, "return", 2, []),
        ({"failures": [429], "headers": {"Retry-After": "19.999"}}, "return", 3, [19.999]),
        ({"failures": [503], "headers": {"Retry-After": "0"}}, "return", 3, []),
    ],
)
def test_exact_deadline_and_retry_after_boundaries(case, kind, calls, waits):
    observed = observe_case(rdap, case)
    assert observed[0][0] == kind
    assert len(observed[1]) == calls and observed[2] == waits
    if kind == "raise":
        assert observed[0][1] == "DeadlineExceeded"
    assert observed[5]


def test_event_action_precedes_date_and_primary_alias_short_circuits():
    result = observe_case(rdap, {"body": {"events": [GOOD]}, "event_fail": "date"})
    assert result[0][0] == "return"
    assert result[3] == [("payload", "events"), ("event-0", "eventAction"), ("event-0", "eventDate")]
    result = observe_case(rdap, {"body": {"events": [GOOD]}, "event_fail": "eventAction"})
    assert result[0] == ("raise", "ValueError", "event-0:eventAction")
    assert result[3] == [("payload", "events"), ("event-0", "eventAction")]


def test_date_monkeypatch_still_resolves_in_rdap_module(monkeypatch):
    seen = []

    def parse(value):
        seen.append(value)
        return date(2011, 1, 2)

    monkeypatch.setattr(rdap, "_date_part", parse)
    observed = observe_case(rdap, {})
    assert observed[0][1][1] == ("registration_date", "2011-01-02")
    assert seen == [GOOD["eventDate"]]


def test_normalization_precedes_missing_transport():
    with pytest.raises(AttributeError, match="strip"):
        rdap.lookup_domain_age(123, None, today=TODAY)
