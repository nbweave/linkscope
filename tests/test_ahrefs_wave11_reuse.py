"""Wave 11: top-pages worker-scoped reuse and vendor-cache accounting pins."""

from __future__ import annotations

from copy import deepcopy
from datetime import date, timedelta
from threading import Barrier, Event, Thread
from typing import Any, Mapping

import pytest

from linkscope.modules.collect import collect
from linkscope.pipeline.concurrency import ConcurrentWorkCancelled
from linkscope.pipeline.deadline import RunDeadline, activate_run_deadline
from linkscope.sources import ahrefs as ahrefs_mod
from linkscope.sources.ahrefs import (
    PATHS,
    SELECT_TOP_PAGES,
    AhrefsSource,
    SourceTimeout,
    unit_cost,
)
from tests.offline_ahrefs import (
    DUMMY_API_KEY,
    FakeTransport,
    TransportResponse,
    block_sockets,
)

DAY = date(2026, 8, 17)
HOST = "client.example"
TOP_PAGES_PATH = PATHS["top-pages"]
BASE_PARAMS: dict[str, Any] = {
    "target": HOST,
    "date": DAY.isoformat(),
    "limit": 25,
    "select": SELECT_TOP_PAGES,
}
GOOD_BODY: dict[str, Any] = {
    "pages": [{"url": "https://client.example/", "ur": 28.5}],
}


@pytest.fixture(autouse=True)
def _no_network() -> None:
    with block_sockets():
        yield


def _top_pages_calls(transport: Any) -> list[dict[str, Any]]:
    return [
        call
        for call in transport.calls
        if str(call.get("path", "")).endswith("top-pages")
    ]


def _top_pages_charges(entries: list[Any]) -> list[Any]:
    return [row for row in entries if row.endpoint == "top-pages"]


class SeqTransport:
    """Deterministic offline transport that yields scripted responses."""

    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> TransportResponse:
        del headers, timeout
        self.calls.append(
            {"method": method, "path": path, "params": dict(params or {})}
        )
        if not self._responses:
            raise AssertionError("SeqTransport exhausted scripted responses")
        spec = self._responses.pop(0)
        if isinstance(spec, BaseException):
            raise spec
        if hasattr(spec, "json") and hasattr(spec, "status_code"):
            return spec
        body = deepcopy(spec.get("body"))
        return TransportResponse(
            status_code=int(spec.get("status", 200)),
            headers=dict(spec.get("headers") or {}),
            body=body,
        )

    def close(self) -> None:
        return None


def _source(
    transport: Any,
    *,
    retries: int = 0,
    clock: Any = None,
    report_budget: float = 140.0,
) -> AhrefsSource:
    kwargs: dict[str, Any] = {
        "transport": transport,
        "api_key": DUMMY_API_KEY,
        "retries": retries,
        "sleep": lambda _s: None,
        "today": DAY,
        "report_budget": report_budget,
    }
    if clock is not None:
        kwargs["clock"] = clock
    return AhrefsSource(**kwargs)


def _modeled_for_rows(returned_rows: int, *, price: int = 2) -> int:
    return max(unit_cost(returned_rows, price), 50)


def _expected_measured(
    *,
    cache: Any,
    actual: Any,
    modeled: int,
) -> int:
    """Mirror charge(): valid non-negative int actual wins; else hit => 0."""
    if isinstance(actual, int) and not isinstance(actual, bool) and actual >= 0:
        return actual
    if isinstance(actual, str):
        text = actual.strip()
        if text.isdigit():
            return int(text)
    norm = None
    if isinstance(cache, str):
        folded = cache.strip().casefold()
        if folded in {"hit", "miss", "no_cache"}:
            norm = folded
    if norm == "hit":
        return 0
    return modeled


# --- R3 reuse identity -------------------------------------------------------


def test_equal_homepage_and_top_pages_reuse_once() -> None:
    transport = FakeTransport.for_case("healthy")
    src = _source(transport)
    with src._capture_collection_telemetry() as buf:
        ur = src.homepage_url_rating(HOST, on=DAY)
        pages = src.top_pages(HOST, on=DAY, limit=src._row_limits.top_pages)
    src._commit_collection_telemetry(buf)

    assert len(_top_pages_calls(transport)) == 1
    assert len(_top_pages_charges(src.ledger)) == 1
    assert src.paid_calls == 1
    assert ur.url_rating == 28.5
    assert ur.source == "top_pages"
    assert pages[0].url == "https://client.example/"
    assert pages[0].ur == 28.5


def test_unequal_limits_miss() -> None:
    transport = FakeTransport.for_case("healthy")
    src = _source(transport)
    with src._capture_collection_telemetry() as buf:
        src.homepage_url_rating(HOST, on=DAY)
        src.top_pages(HOST, on=DAY, limit=10)
    assert len(_top_pages_calls(transport)) == 2
    assert len(_top_pages_charges(buf)) == 2


def test_different_hosts_miss() -> None:
    transport = FakeTransport.for_case("healthy")
    src = _source(transport)
    with src._capture_collection_telemetry() as buf:
        src.homepage_url_rating(HOST, on=DAY)
        src.top_pages("other.example", on=DAY)
    assert len(_top_pages_calls(transport)) == 2
    assert len(_top_pages_charges(buf)) == 2


def test_unequal_requested_rows_miss_even_with_identical_params() -> None:
    five = {
        "pages": [{"url": f"https://client.example/{index}", "ur": 1} for index in range(5)]
    }
    one = {"pages": [{"url": "https://client.example/", "ur": 1}]}
    transport = SeqTransport([{"body": deepcopy(five)}, {"body": deepcopy(one)}])
    src = _source(transport)
    with src._capture_collection_telemetry():
        first = src._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=5)
        second = src._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=1)
    assert len(transport.calls) == 2
    assert len(first["pages"]) == 5
    assert len(second["pages"]) == 1


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda p: {**p, "date": (DAY + timedelta(days=1)).isoformat()}, id="date"),
        pytest.param(lambda p: {**p, "select": "url"}, id="select"),
        pytest.param(lambda p: {**p, "mode": "prefix"}, id="extra-option"),
    ],
)
def test_param_identity_misses_independently(mutate) -> None:
    transport = SeqTransport(
        [{"body": deepcopy(GOOD_BODY)}, {"body": deepcopy(GOOD_BODY)}]
    )
    src = _source(transport)
    first = dict(BASE_PARAMS)
    second = mutate(dict(BASE_PARAMS))
    with src._capture_collection_telemetry() as buf:
        src._request(TOP_PAGES_PATH, first, cost_key="top-pages", rows=25)
        src._request(TOP_PAGES_PATH, second, cost_key="top-pages", rows=25)
    assert len(transport.calls) == 2
    assert len(_top_pages_charges(buf)) == 2


def test_sequential_capture_scopes_do_not_reuse() -> None:
    transport = SeqTransport(
        [{"body": deepcopy(GOOD_BODY)}, {"body": deepcopy(GOOD_BODY)}]
    )
    src = _source(transport)
    with src._capture_collection_telemetry():
        src._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25)
    with src._capture_collection_telemetry():
        src._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25)
    assert len(transport.calls) == 2


def test_two_source_instances_do_not_bleed() -> None:
    transport_a = SeqTransport([{"body": deepcopy(GOOD_BODY)}])
    transport_b = SeqTransport(
        [{"body": deepcopy(GOOD_BODY)}, {"body": deepcopy(GOOD_BODY)}]
    )
    src_a = _source(transport_a)
    src_b = _source(transport_b)
    with src_a._capture_collection_telemetry():
        src_a._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25)
        # Foreign instance under A's ContextVar must not read A's snapshot.
        src_b._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25)
        with src_b._capture_collection_telemetry():
            src_b._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25)
        # Nested B scope must not corrupt A's restored cache.
        src_a._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25)
    assert len(transport_a.calls) == 1
    assert len(transport_b.calls) == 2


def test_nested_capture_isolates_and_restores_outer_cache() -> None:
    transport = SeqTransport(
        [
            {"body": deepcopy(GOOD_BODY)},
            {"body": deepcopy(GOOD_BODY)},
        ]
    )
    src = _source(transport)
    with src._capture_collection_telemetry():
        src._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25)
        with src._capture_collection_telemetry():
            # Inner starts empty and must miss even though outer already cached.
            src._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25)
            assert len(transport.calls) == 2
        before = len(transport.calls)
        src._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25)
        assert len(transport.calls) == before  # outer cache restored


def test_outside_capture_never_reuses() -> None:
    transport = SeqTransport(
        [{"body": deepcopy(GOOD_BODY)}, {"body": deepcopy(GOOD_BODY)}]
    )
    src = _source(transport)
    src._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25)
    src._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25)
    assert len(transport.calls) == 2
    assert src.paid_calls == 2


def test_parallel_threads_on_same_source_do_not_share_snapshots() -> None:
    transport = SeqTransport(
        [{"body": deepcopy(GOOD_BODY)}, {"body": deepcopy(GOOD_BODY)}]
    )
    src = _source(transport)
    barrier = Barrier(2)
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            with src._capture_collection_telemetry() as buf:
                barrier.wait(timeout=5)
                src._request(
                    TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25
                )
                barrier.wait(timeout=5)
                src._request(
                    TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25
                )
                assert len(_top_pages_charges(buf)) == 1
        except BaseException as exc:  # noqa: BLE001 - collect for main thread
            errors.append(exc)

    threads = [Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert errors == []
    # One miss per thread; each thread's second call is a local hit.
    assert len(transport.calls) == 2


def test_param_key_order_is_canonical() -> None:
    transport = SeqTransport([{"body": deepcopy(GOOD_BODY)}])
    src = _source(transport)
    first = {
        "target": HOST,
        "date": DAY.isoformat(),
        "limit": 25,
        "select": SELECT_TOP_PAGES,
    }
    second = {
        "select": SELECT_TOP_PAGES,
        "limit": 25,
        "date": DAY.isoformat(),
        "target": HOST,
    }
    with src._capture_collection_telemetry() as buf:
        src._request(TOP_PAGES_PATH, first, cost_key="top-pages", rows=25)
        src._request(TOP_PAGES_PATH, second, cost_key="top-pages", rows=25)
    assert len(transport.calls) == 1
    assert len(_top_pages_charges(buf)) == 1


# --- R4 reuse rejection ------------------------------------------------------


class _RawJsonResponse:
    """Transport response whose json() returns a non-dict body as-is."""

    def __init__(self, payload: Any) -> None:
        self.status_code = 200
        self.headers: dict[str, str] = {}
        self._payload = payload

    @property
    def retry_after(self) -> float | None:
        return None

    def json(self) -> Any:
        return self._payload


@pytest.mark.parametrize(
    ("body", "rows"),
    [
        pytest.param(
            {"error": "boom", "pages": [{"url": "https://x/", "ur": 1}]},
            25,
            id="error-str",
        ),
        pytest.param(
            {"error": None, "pages": [{"url": "https://x/", "ur": 1}]},
            25,
            id="error-null",
        ),
        pytest.param([{"url": "https://x/", "ur": 1}], 25, id="list-body"),
        pytest.param("not-json-object", 25, id="str-body"),
        pytest.param(
            {"pages": ({"url": "https://x/", "ur": 1},)}, 25, id="tuple-pages"
        ),
        pytest.param({"pages": None}, 25, id="none-pages"),
        pytest.param({"pages": ["not-a-dict"]}, 25, id="non-dict-row"),
        pytest.param(
            {
                "pages": [
                    {"url": f"https://client.example/{i}", "ur": 1} for i in range(3)
                ]
            },
            2,
            id="oversized",
        ),
    ],
)
def test_malformed_envelope_refuses_snapshot(body: Any, rows: int) -> None:
    if isinstance(body, str):
        responses = [_RawJsonResponse(body), _RawJsonResponse(body)]
    else:
        responses = [{"body": deepcopy(body)}, {"body": deepcopy(body)}]
    transport = SeqTransport(responses)
    src = _source(transport)
    params = {**BASE_PARAMS, "limit": rows}
    with src._capture_collection_telemetry():
        src._request(TOP_PAGES_PATH, params, cost_key="top-pages", rows=rows)
        src._request(TOP_PAGES_PATH, params, cost_key="top-pages", rows=rows)
    assert len(transport.calls) == 2


def test_unserialisable_params_skip_reuse_key() -> None:
    transport = SeqTransport(
        [{"body": deepcopy(GOOD_BODY)}, {"body": deepcopy(GOOD_BODY)}]
    )
    src = _source(transport)
    bad = {**BASE_PARAMS, "weird": object()}
    with src._capture_collection_telemetry():
        src._request(TOP_PAGES_PATH, bad, cost_key="top-pages", rows=25)
        src._request(TOP_PAGES_PATH, bad, cost_key="top-pages", rows=25)
    assert len(transport.calls) == 2


def test_nan_params_skip_reuse_key() -> None:
    transport = SeqTransport(
        [{"body": deepcopy(GOOD_BODY)}, {"body": deepcopy(GOOD_BODY)}]
    )
    src = _source(transport)
    bad = {**BASE_PARAMS, "score": float("nan")}
    with src._capture_collection_telemetry():
        src._request(TOP_PAGES_PATH, bad, cost_key="top-pages", rows=25)
        src._request(TOP_PAGES_PATH, bad, cost_key="top-pages", rows=25)
    assert len(transport.calls) == 2


def test_non_finite_page_field_refuses_snapshot() -> None:
    body = {"pages": [{"url": "https://client.example/", "ur": float("nan")}]}
    transport = SeqTransport([{"body": deepcopy(body)}, {"body": deepcopy(body)}])
    src = _source(transport)
    with src._capture_collection_telemetry():
        src._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25)
        src._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25)
    assert len(transport.calls) == 2


# --- R8 mutation / charge=False / retry / abort / deadline / dispatch --------


def test_mutated_returned_body_does_not_corrupt_reuse_snapshot() -> None:
    transport = SeqTransport([{"body": deepcopy(GOOD_BODY)}])
    src = _source(transport)
    with src._capture_collection_telemetry():
        first = src._request(
            TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25
        )
        first_pages = src.top_pages(HOST, on=DAY, limit=25)
        first["pages"].clear()
        first["injected"] = True
        # TopPage is frozen; holding the first parse must not alias the cache.
        second = src._request(
            TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25
        )
        second_pages = src.top_pages(HOST, on=DAY, limit=25)
    assert second == GOOD_BODY
    assert "injected" not in second
    assert second_pages == first_pages
    assert len(transport.calls) == 1


def test_charge_false_never_reads_or_writes_reuse() -> None:
    transport = SeqTransport(
        [
            {"body": deepcopy(GOOD_BODY)},
            {"body": deepcopy(GOOD_BODY)},
            {"body": deepcopy(GOOD_BODY)},
        ]
    )
    src = _source(transport)
    with src._capture_collection_telemetry() as buf:
        src._request(
            TOP_PAGES_PATH,
            BASE_PARAMS,
            cost_key="top-pages",
            rows=25,
            charge=False,
        )
        # Free call must not populate reuse; charged twin still wires.
        src._request(
            TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25, charge=True
        )
        # charge=False also skips the hit path even when a snapshot exists.
        src._request(
            TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25, charge=False
        )
        before_hit = len(transport.calls)
        src._request(
            TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25, charge=True
        )
        assert len(transport.calls) == before_hit
    assert len(transport.calls) == 3
    assert len(_top_pages_charges(buf)) == 1


def test_retry_success_then_local_hit() -> None:
    transport = SeqTransport(
        [
            {"status": 429, "headers": {"Retry-After": "0"}, "body": {"error": "rate"}},
            {"body": deepcopy(GOOD_BODY)},
        ]
    )
    src = _source(transport, retries=1)
    with src._capture_collection_telemetry() as buf:
        src._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25)
        after_first = len(transport.calls)
        assert after_first >= 2
        src._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25)
        assert len(transport.calls) == after_first
    assert len(_top_pages_charges(buf)) == 1


def test_abort_on_cache_hit_raises_without_returning_data() -> None:
    transport = SeqTransport([{"body": deepcopy(GOOD_BODY)}])
    src = _source(transport)
    abort = Event()
    with src._collection_abort_scope(abort), src._capture_collection_telemetry():
        first = src._request(
            TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25
        )
        abort.set()
        with pytest.raises(ConcurrentWorkCancelled):
            src._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25)
    assert first == GOOD_BODY
    assert len(transport.calls) == 1


def test_deadline_on_cache_hit_raises_without_returning_data() -> None:
    now = [0.0]
    transport = SeqTransport([{"body": deepcopy(GOOD_BODY)}])
    src = _source(transport, clock=lambda: now[0], report_budget=140.0)
    run = RunDeadline(duration=300.0, clock=lambda: now[0])
    with activate_run_deadline(run), src._capture_collection_telemetry():
        src._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25)
        now[0] = 140.0
        with pytest.raises(SourceTimeout):
            src._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25)
    assert len(transport.calls) == 1


def test_miss_path_uses_monkeypatched_decode_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []
    original = ahrefs_mod._as_json

    def decode(response: Any) -> Any:
        seen.append("decode")
        return original(response)

    def headers(raw: Any) -> dict[str, int | str]:
        seen.append("headers")
        return {"x-api-units-cost-total-actual": 7}

    def count(body: Any, cost_key: str) -> int:
        seen.append(("rows", cost_key))
        return 9

    transport = SeqTransport([{"body": deepcopy(GOOD_BODY)}])
    src = _source(transport)
    monkeypatch.setattr(ahrefs_mod, "_as_json", decode)
    monkeypatch.setattr(ahrefs_mod, "_parse_vendor_headers", headers)
    monkeypatch.setattr(ahrefs_mod, "_returned_row_count", count)
    with src._capture_collection_telemetry() as buf:
        src._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25)
    assert seen == ["decode", "headers", ("rows", "top-pages")]
    assert buf[0].returned_rows == 9
    assert buf[0].measured_units == 7


def test_reuse_hit_skips_consume_response_subclass_hook() -> None:
    class CountingSource(AhrefsSource):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.consume_calls = 0

        def _consume_response(self, *args: Any, **kwargs: Any) -> Any:
            self.consume_calls += 1
            return super()._consume_response(*args, **kwargs)

    transport = SeqTransport([{"body": deepcopy(GOOD_BODY)}])
    src = CountingSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=DAY,
    )
    with src._capture_collection_telemetry():
        src._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25)
        assert src.consume_calls == 1
        src._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25)
        assert src.consume_calls == 1
    assert len(transport.calls) == 1


# --- R6 accounting matrix ----------------------------------------------------


@pytest.mark.parametrize(
    "cache",
    ["hit", "miss", "no_cache", None, "HIT", " hit "],
)
@pytest.mark.parametrize(
    "actual",
    [17, 0, -1, True, "1.5", None],
)
def test_vendor_cache_and_actual_accounting_matrix(cache: Any, actual: Any) -> None:
    headers: dict[str, Any] = {
        "Authorization": f"Bearer {DUMMY_API_KEY}",
        "Set-Cookie": "session=not-for-ledger",
    }
    if cache is not None:
        headers["X-API-Cache"] = cache
    if actual is not None:
        headers["X-API-Units-Cost-Total-Actual"] = actual
    transport = SeqTransport([{"body": {"pages": []}, "headers": headers}])
    src = _source(transport)
    src._request(TOP_PAGES_PATH, BASE_PARAMS, cost_key="top-pages", rows=25)
    row = src.ledger[0]
    modeled = _modeled_for_rows(0)
    assert row.modeled_units == modeled
    assert row.measured_units == _expected_measured(
        cache=cache, actual=actual, modeled=modeled
    )
    header_map = dict(row.headers)
    assert "authorization" not in header_map
    assert "set-cookie" not in header_map
    assert DUMMY_API_KEY not in repr(row.to_dict())
    assert "not-for-ledger" not in repr(row.to_dict())
    # Actual usage wins over cache-hit zeroing; modeled stays separate.
    if cache is not None and cache.strip().casefold() == "hit" and actual == 17:
        assert row.measured_units == 17
        assert row.modeled_units == modeled


def test_collect_worker_reuses_one_top_pages_call_per_subject() -> None:
    transport = FakeTransport.for_case("healthy")
    src = _source(transport)
    result = collect(
        HOST,
        ["rival-a.example", "rival-b.example", "rival-c.example"],
        {
            "run_id": "wave11-reuse-collect",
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
        },
        source=src,
        ahrefs_date=DAY,
    )
    assert result.ok
    assert result.document is not None
    assert len(_top_pages_calls(transport)) == 4
    assert len(_top_pages_charges(src.ledger)) == 4
    client = result.document["client"]
    assert client["metrics"]["url_rating"]["value"] == 28.5
    assert client["top_pages"][0]["url"] == "https://client.example/"


def test_local_reuse_keeps_single_top_pages_ledger_row() -> None:
    transport = FakeTransport.for_case("healthy")
    src = _source(transport)
    with src._capture_collection_telemetry() as buf:
        first = src.top_pages(HOST, on=DAY)
        second = src.top_pages(HOST, on=DAY)
    src._commit_collection_telemetry(buf)
    assert first == second
    assert len(_top_pages_calls(transport)) == 1
    assert len(_top_pages_charges(src.ledger)) == 1
    assert src.paid_calls == 1
    assert src.measured_units == _top_pages_charges(src.ledger)[0].measured_units
