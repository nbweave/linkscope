# -*- coding: utf-8 -*-
"""Wave 11 admission, import-order and runtime-retry contracts."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping

import pytest

from linkscope.budget.gate import evaluate_collect_preflight
from linkscope.budget.units import (
    BASE_COST,
    VENDOR_PER_ROW,
    RowLimits,
    estimate_collect_upper_units,
)
from linkscope.modules.collect import collect
from linkscope.pipeline.concurrency import ConcurrentWorkCancelled
from linkscope.preflight_evidence import exact_nonspam_reserve
from linkscope.sources.ahrefs import AhrefsSource
from linkscope.sources.base import PreflightRefused, SourceHttpError, SourceTimeout
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import (
    DUMMY_API_KEY,
    FakeTransport,
    TransportResponse,
    block_sockets,
)

ROOT = Path(__file__).resolve().parents[1]
AHREFS_DAY = date(2026, 8, 17)
CLIENT = "client.example"

_SOCKET_GUARD = """
import socket
class _BlockedSocket:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("socket blocked before import")
    def connect(self, *args, **kwargs):
        raise RuntimeError("socket blocked before import")
    def connect_ex(self, *args, **kwargs):
        raise RuntimeError("socket blocked before import")
socket.socket = _BlockedSocket
socket.create_connection = lambda *a, **k: (_ for _ in ()).throw(
    RuntimeError("socket blocked before import")
)
if hasattr(socket, "create_server"):
    socket.create_server = lambda *a, **k: (_ for _ in ()).throw(
        RuntimeError("socket blocked before import")
    )
"""


@pytest.fixture(autouse=True)
def _no_network() -> None:
    with block_sockets():
        yield


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    env.pop("AHREFS_API_KEY", None)
    return env


def _run_fresh(script: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", _SOCKET_GUARD + script, *args],
        cwd=str(ROOT),
        env=_env(),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def _source(**kwargs: Any) -> AhrefsSource:
    packed: dict[str, Any] = {
        "transport": FakeTransport.for_case("healthy"),
        "api_key": DUMMY_API_KEY,
        "sleep": lambda _seconds: None,
        "today": AHREFS_DAY,
    }
    packed.update(kwargs)
    return AhrefsSource(**packed)


def _one_attempt_units(
    source: Any,
    n_competitors: int,
    *,
    auto_selection: bool = True,
    backlink_sample_limit: int = 100,
    top_pages_limit: int = 25,
    organic_keywords_limit: int = 25,
) -> int:
    report = estimate_collect_upper_units(
        n_competitors,
        getattr(source, "_plan", "Standard"),
        getattr(source, "_row_limits", None),
        field_cost_mode=str(getattr(source, "_field_cost_mode", "vendor")),
        auto_selection=auto_selection,
        backlink_sample_limit=backlink_sample_limit,
        top_pages_limit=top_pages_limit,
        organic_keywords_limit=organic_keywords_limit,
    )
    plan = getattr(source, "_plan", None)
    row_cap = getattr(plan, "row_cap", 250)
    report += exact_nonspam_reserve(
        getattr(source, "exact_nonspam_row_budget", 0),
        domains=n_competitors + 1,
        row_cap=row_cap,
        per_row_cost=VENDOR_PER_ROW["refdomains-exact-nonspam"],
    )
    return report


def _form(**overrides: object) -> dict[str, Any]:
    base: dict[str, Any] = {
        "run_id": "wave11-admission",
        "geography": {
            "country_code": "US",
            "region": None,
            "language_code": "en",
            "price_geo": "tier1",
        },
        "currency": "USD",
        "vertical": "standard",
        "horizon_months": 12,
        "monotonicity": True,
        "client_budget": {"amount": 2000, "currency": "USD", "period": "month"},
        "backlink_sample_limit": 100,
        "top_pages_limit": 25,
        "organic_keywords_limit": 25,
        "preflight_unknown": "skip",
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize(
    "module",
    [
        "linkscope.preflight_evidence",
        "linkscope.budget.gate",
        "linkscope.collect.engine",
        "linkscope.pipeline.runner",
        "linkscope.modules.collect",
    ],
)
def test_entry_modules_import_in_a_fresh_interpreter(module: str) -> None:
    completed = _run_fresh(
        "import importlib, sys\n"
        "importlib.import_module(sys.argv[1])\n"
        "print('ok')\n",
        module,
    )
    assert completed.returncode == 0, completed.stderr
    assert "ok" in completed.stdout


def test_pipeline_help_exits_zero_in_a_fresh_interpreter() -> None:
    completed = _run_fresh(
        "import runpy, sys\n"
        "sys.argv = ['linkscope.pipeline', '--help']\n"
        "try:\n"
        "    runpy.run_module('linkscope.pipeline', run_name='__main__')\n"
        "except SystemExit as exc:\n"
        "    raise SystemExit(int(exc.code or 0))\n"
    )
    assert completed.returncode == 0, completed.stderr + completed.stdout
    assert "usage:" in completed.stdout.lower()


def test_fixture_and_duck_sources_keep_a_single_attempt() -> None:
    fixture = FixtureSource("healthy", today=AHREFS_DAY)
    assert not hasattr(fixture, "_collection_request_attempts")
    duck = SimpleNamespace(
        _plan="Standard",
        _field_cost_mode="vendor",
        _row_limits=RowLimits(top_pages=25, organic_keywords=25),
        exact_nonspam_row_budget=0,
        limits_and_usage=lambda: SimpleNamespace(remaining=50_000, reset_day=14),
    )
    expected = _one_attempt_units(duck, 3, auto_selection=False)
    gate = evaluate_collect_preflight(
        duck,
        3,
        today=AHREFS_DAY,
        remaining=50_000,
        auto_selection=False,
    )
    assert gate.needed == expected


@pytest.mark.parametrize("retries", [0, 1, 2])
@pytest.mark.parametrize("n_competitors", [3, 6])
def test_collect_gate_admits_the_one_attempt_graph_regardless_of_retries(
    retries: int, n_competitors: int
) -> None:
    source = _source(retries=retries)
    assert source._collection_request_attempts == 1 + retries
    one = _one_attempt_units(source, n_competitors, auto_selection=False)
    gate = evaluate_collect_preflight(
        source,
        n_competitors,
        today=AHREFS_DAY,
        remaining=50_000,
        auto_selection=False,
    )
    assert gate.needed == one


@pytest.mark.parametrize("enabled", [False, True])
def test_exact_g_is_reserved_once_on_both_admission_paths(enabled: bool) -> None:
    source = _source(retries=2, exact_nonspam_row_budget=1000 if enabled else 0)
    one = _one_attempt_units(source, 3, auto_selection=False)
    if enabled:
        assert one > _one_attempt_units(
            _source(retries=2, exact_nonspam_row_budget=0), 3, auto_selection=False
        )
    gate = evaluate_collect_preflight(
        source, 3, today=AHREFS_DAY, remaining=200_000, auto_selection=False
    )
    assert gate.needed == one


def test_high_factor_is_applied_once_on_standalone_preflight() -> None:
    source = _source(retries=2, exact_nonspam_row_budget=1000)
    one = _one_attempt_units(source, 3, auto_selection=True)
    model = source.preflight(3, today=AHREFS_DAY, reserve="model")
    high = source.preflight(3, today=AHREFS_DAY, reserve="high")
    assert model.needed == one
    assert high.needed == (one * 3 + 1) // 2
    collect_gate = evaluate_collect_preflight(
        source, 3, today=AHREFS_DAY, remaining=200_000, auto_selection=True
    )
    assert collect_gate.needed == model.needed


def test_standalone_preflight_matches_collect_gate_under_equivalent_settings() -> None:
    source = _source(retries=2, exact_nonspam_row_budget=0)
    standalone = source.preflight(4, today=AHREFS_DAY, reserve="model")
    gate = evaluate_collect_preflight(
        source, 4, today=AHREFS_DAY, remaining=200_000, auto_selection=True
    )
    assert standalone.needed == gate.needed
    assert standalone.needed == _one_attempt_units(source, 4, auto_selection=True)


def test_default_retries_still_admit_a_one_attempt_balance() -> None:
    source = _source(retries=2)
    one = _one_attempt_units(source, 3, auto_selection=False)
    with pytest.raises(PreflightRefused) as refused:
        evaluate_collect_preflight(
            source, 3, today=AHREFS_DAY, remaining=one - 1, auto_selection=False
        )
    assert refused.value.result.needed == one
    allowed = evaluate_collect_preflight(
        source, 3, today=AHREFS_DAY, remaining=one, auto_selection=False
    )
    assert allowed.allowed is True
    assert allowed.needed == one


class _FastRetryTransport:
    """Every unique paid request fails twice instantly, then succeeds."""

    supports_concurrent_requests = False

    def __init__(self, base: FakeTransport, *, fail_times: int = 2, status: int = 429) -> None:
        self.base = base
        self.fail_times = fail_times
        self.status = status
        self.calls: list[dict[str, Any]] = []
        self._fails: dict[tuple[Any, ...], int] = {}

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> Any:
        frozen = tuple(sorted((params or {}).items()))
        key = (method, path, frozen)
        self.calls.append({"method": method, "path": path, "params": dict(params or {})})
        seen = self._fails.get(key, 0)
        if seen < self.fail_times:
            self._fails[key] = seen + 1
            return TransportResponse(
                status_code=self.status,
                headers={"Retry-After": "0"},
                body={"error": "transient"},
            )
        return self.base.request(
            method, path, params=params, headers=headers, timeout=timeout
        )


def test_fast_429_retries_then_continue_the_graph() -> None:
    """Timeout maxima are not minimum durations; the whole graph can retry."""
    clock = [0.0]
    transport = _FastRetryTransport(FakeTransport.for_case("healthy"), status=429)
    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=2,
        sleep=lambda _seconds: None,
        clock=lambda: clock[0],
        today=AHREFS_DAY,
    )
    result = collect(
        CLIENT,
        ["rival-a.example", "rival-b.example", "rival-c.example"],
        _form(),
        source=source,
        ahrefs_date=AHREFS_DAY,
    )
    assert result.ok
    assert clock[0] == 0.0
    assert source.paid_calls > 0
    # limits-and-usage is free and also retried; every charged request is
    # attempted three times when failures are instantaneous.
    charged_paths = [
        call["path"]
        for call in transport.calls
        if not str(call["path"]).endswith("limits-and-usage")
    ]
    assert len(charged_paths) == source.paid_calls * 3
    assert len(charged_paths) > 4
    top_pages = [call for call in charged_paths if str(call).endswith("top-pages")]
    assert len(top_pages) == 4 * 3


def test_fast_500_and_connection_errors_also_retry_without_burning_the_wall() -> None:
    clock = [0.0]

    class BoomThenOk:
        def __init__(self) -> None:
            self.base = FakeTransport.for_case("healthy")
            self.calls = 0

        def request(self, *args: object, **kwargs: object) -> Any:
            self.calls += 1
            if self.calls < 3:
                raise ConnectionError("instant reset")
            return self.base.request(*args, **kwargs)

    source = AhrefsSource(
        transport=BoomThenOk(),
        api_key=DUMMY_API_KEY,
        retries=2,
        sleep=lambda _seconds: None,
        clock=lambda: clock[0],
        today=AHREFS_DAY,
    )
    rating = source.domain_rating(CLIENT, on=AHREFS_DAY)
    assert rating.domain_rating is not None
    assert clock[0] == 0.0
    assert source.paid_calls == 1


def test_exhausted_retries_abort_and_do_not_charge() -> None:
    class Always429:
        def request(self, *args: object, **kwargs: object) -> TransportResponse:
            return TransportResponse(
                status_code=429,
                headers={"Retry-After": "0"},
                body={"error": "no"},
            )

    source = AhrefsSource(
        transport=Always429(),
        api_key=DUMMY_API_KEY,
        retries=2,
        sleep=lambda _seconds: None,
        today=AHREFS_DAY,
    )
    with pytest.raises(SourceHttpError):
        source.domain_rating(CLIENT, on=AHREFS_DAY)
    assert source.paid_calls == 0
    assert source.ledger == []


def test_classification_retry_exposure_exceeds_base_cost() -> None:
    """Failed-attempt vendor billing is unknown; a full page already exceeds 50."""
    transport = FakeTransport.for_case("healthy")
    transport.register(
        "GET",
        "/v3/site-explorer/all-backlinks",
        body={
            "backlinks": [
                {
                    "url_from": f"https://d{index}.example/",
                    "root_name_source": f"d{index}.example",
                    "is_content": True,
                    "link_type": "text",
                    "is_dofollow": True,
                    "page_type_source": "article",
                    "page_category_source": "blog",
                    "powered_by": None,
                    "is_spam": False,
                    "domain_rating_source": 10,
                }
                for index in range(100)
            ]
        },
        params_contains={"aggregation": "1_per_domain"},
    )
    source = _source(transport=transport, retries=0)
    rows = source.classification_backlinks(CLIENT, limit=100)
    assert len(rows) == 100
    charged = source.ledger[-1]
    assert charged.endpoint == "all-backlinks-classification"
    assert charged.modeled_units > BASE_COST
    assert charged.planned_upper_units > BASE_COST


def test_retry_wait_is_capped_by_remaining_report_budget() -> None:
    clock = [0.0]
    transport = _FastRetryTransport(
        FakeTransport.for_case("healthy"), fail_times=1, status=500
    )
    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=2,
        sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
        clock=lambda: clock[0],
        today=AHREFS_DAY,
        report_budget=1.0,
    )
    with pytest.raises(SourceTimeout, match="retry wait does not fit"):
        source.domain_rating(CLIENT, on=AHREFS_DAY)


def test_cache_hit_still_checks_abort_before_returning() -> None:
    source = _source(retries=0)
    host = CLIENT
    with source._capture_collection_telemetry():
        source.homepage_url_rating(host, on=AHREFS_DAY)
        from threading import Event

        abort = Event()
        abort.set()
        with source._collection_abort_scope(abort):
            with pytest.raises(ConcurrentWorkCancelled):
                source.top_pages(host, on=AHREFS_DAY, limit=25)
