"""D02 real collection regressions. Authored offline; execution is a local gate."""

from __future__ import annotations

import socket
from datetime import date
from threading import RLock

import pytest

from linkscope.budget.units import RowLimits
from linkscope.modules.collect import collect
from linkscope.pipeline.status import ResultStatus
from linkscope.sources import ahrefs
from linkscope.sources.base import SourceTimeout
from tests.offline_ahrefs import DUMMY_API_KEY, FakeTransport, TransportResponse


DAY = date(2026, 9, 13)
CLIENT = "client.example"
RIVALS = ("rival-a.example", "rival-b.example", "rival-c.example")
EXACT = ahrefs.COST_KEY_REFDOMAINS_EXACT


def deny_network(*args, **kwargs):
    raise AssertionError("D02 forbids sockets and live transport construction")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    monkeypatch.setattr(socket, "create_connection", deny_network)
    monkeypatch.setattr(socket, "getaddrinfo", deny_network)
    monkeypatch.setattr(socket.socket, "connect", deny_network)
    monkeypatch.setattr(socket.socket, "connect_ex", deny_network)
    monkeypatch.setattr(ahrefs, "HttpxTransport", deny_network)


def response(domains=(), *, units=17, status=200, body=None):
    return TransportResponse(
        status_code=status,
        body={"refdomains": [{"domain": domain} for domain in domains]} if body is None else body,
        headers={
            "X-API-Units-Cost-Total-Actual": str(units),
            "X-API-Cache": " HIT ",
            "Authorization": "never-retain-this-header",
            "Set-Cookie": "never-retain-this-cookie",
        },
    )


class ScriptedTransport:
    """Only the exact endpoint is scripted; required calls use real fixtures."""

    supports_concurrent_requests = False

    def __init__(self, scripts):
        self.base = FakeTransport.for_case("healthy")
        self.scripts = scripts
        self.calls = []
        self.lock = RLock()

    def request(self, method, path, *, params=None, headers=None, timeout=None):
        params = dict(params or {})
        assert not path.endswith("limits-and-usage"), "unexpected free subscription read"
        if path.endswith("refdomains") and "where" in params:
            host = params["target"]
            with self.lock:
                index = sum(target == host for target, _page in self.calls)
                self.calls.append((host, index))
            script = self.scripts.get(host, [response(units=31)])
            assert index < len(script), "unexpected extra exact request"
            item = script[index]
            if callable(item):
                item = item()
            if isinstance(item, BaseException):
                raise item
            return item
        with self.lock:
            return self.base.request(method, path, params=params, headers=headers, timeout=timeout)


def new_source(transport, **overrides):
    return ahrefs.AhrefsSource(
        transport=transport, api_key=DUMMY_API_KEY, retries=0,
        sleep=lambda _seconds: None, today=DAY,
        row_limits=RowLimits(top_pages=25, organic_keywords=25),
        exact_nonspam_row_budget=5000, **overrides,
    )


def settings():
    return {
        "geo": "tier1", "vertical": "standard", "currency": "USD",
        "country_code": "US", "language_code": "en", "horizon_months": 12,
        "monotonicity": True, "backlink_sample_limit": 5,
        "top_pages_limit": 25, "organic_keywords_limit": 25,
        "remaining_units": 1_000_000_000, "preflight_unknown": "skip",
    }


def run_collect(source, tmp_path):
    return collect(
        CLIENT, list(RIVALS), settings=settings(), source=source,
        ahrefs_date=DAY, run_id="d02", out_path=tmp_path / "raw.json",
    )


def exact_rows(source):
    return [row for row in source.ledger if row.endpoint == EXACT]


def assert_cumulative_accounting(source):
    assert source.measured_units == sum(row.measured_units for row in source.ledger)
    assert source.units_consumed == source.measured_units
    assert source.paid_calls == sum(not row.failed for row in source.ledger)
    assert source.requested_rows == sum(row.requested_rows for row in source.ledger)
    assert source.returned_rows == sum(row.returned_rows for row in source.ledger)
    assert source.planned_upper_units == sum(row.planned_upper_units for row in source.ledger)


@pytest.mark.parametrize("failure", ["timeout", "401", "403", "decode"])
def test_paid_first_page_survives_later_failure(failure, tmp_path):
    later = (
        SourceTimeout("scripted timeout") if failure == "timeout"
        else response(body="not-json") if failure == "decode"
        else response(status=int(failure), body={"error": "scripted rejection"})
    )
    transport = ScriptedTransport({CLIENT: [response(["spam.example"]), later]})
    source = new_source(transport)
    result = run_collect(source, tmp_path)

    assert result.status is ResultStatus.FAILED
    assert result.document is None
    assert not (tmp_path / "raw.json").exists()
    assert result.failure == ("credentials" if failure in {"401", "403"} else "incomplete")
    assert transport.calls == [(CLIENT, 0), (CLIENT, 1)]
    rows = exact_rows(source)
    assert len(rows) == 1, "the already observed response must survive the failed worker"
    assert rows[0].measured_units == 17  # actual wins over vendor cache HIT
    assert rows[0].returned_rows == 1 and not rows[0].failed
    assert rows[0].modeled_units == 50
    # No fabricated charge or zero-cost row for the failed/lost response.
    calls = [row for row in result.call_log if row.get("call") == "exact_non_spam_refdomains"]
    assert [row["subject"] for row in calls] == [CLIENT]
    if failure in {"401", "403"}:
        assert calls[0]["status_code"] == int(failure)
    assert "never-retain" not in repr([row.to_dict() for row in source.ledger])
    assert DUMMY_API_KEY not in repr(result.call_log)
    assert_cumulative_accounting(source)


@pytest.mark.parametrize("status", [400, 404, 429, 500])
def test_optional_refusal_keeps_prior_charge_and_healthy_siblings(status, tmp_path):
    transport = ScriptedTransport({CLIENT: [
        response(["spam.example"]),
        response(status=status, body={"error": "not-for-refusal-ledger"}),
    ]})
    source = new_source(transport)
    result = run_collect(source, tmp_path)

    assert result.ok and result.document is not None
    assert "referring_domains_non_spam" not in result.document["client"]["metrics"]
    assert all("referring_domains_non_spam" in p["metrics"] for p in result.document["competitors"])
    rows = exact_rows(source)
    assert [row.measured_units for row in rows] == [17, 0, 31, 31, 31]
    assert [row.failed for row in rows] == [False, True, False, False, False]
    assert rows[1].status_code == status
    assert rows[1].requested_rows == rows[1].returned_rows == rows[1].modeled_units == 0
    assert "not-for-refusal-ledger" not in repr(rows)
    assert transport.calls == [(CLIENT, 0), (CLIENT, 1), *((host, 0) for host in RIVALS)]
    assert_cumulative_accounting(source)


@pytest.mark.parametrize("body", [{}, {"refdomains": None}, {"refdomains": [], "error": "malformed"}])
def test_decoded_malformed_page_is_paid_but_not_exact_evidence(body, tmp_path):
    transport = ScriptedTransport({CLIENT: [response(["spam.example"]), response(body=body, units=23)]})
    source = new_source(transport)
    result = run_collect(source, tmp_path)
    assert result.ok and result.document is not None
    assert "referring_domains_non_spam" not in result.document["client"]["metrics"]
    assert [row.measured_units for row in exact_rows(source)] == [17, 23, 31, 31, 31]
    assert len(transport.calls) == 5
    assert_cumulative_accounting(source)
