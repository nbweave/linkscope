# -*- coding: utf-8 -*-
"""Property laws for the deterministic core: analysis, tariffs, forecast, anchors.

Laws, not line coverage. Fixtures only. A live key or socket is a finding.
"""

from __future__ import annotations

import math
import os
from decimal import Decimal
from typing import Any, Mapping

import pytest
from hypothesis import HealthCheck, assume, example, given, settings
from hypothesis import strategies as st

from linkscope.modules.analysis import (
    AVERAGED_SCHEMA,
    SCHEMA_CATEGORIES,
    ZeroCompetitorMeanError,
    analyze,
)
from linkscope.modules.forecast import (
    HORIZON,
    SCENARIO_IDS,
    TARIFF_IDS as FORECAST_TARIFF_IDS,
    ForecastSettings,
    run_forecast,
)
from linkscope.modules.plan import ANCHOR_CLASSES, normalise_anchor_mix
from linkscope.modules.tariffs import compute_tariffs, min_only_analysis
from linkscope.pipeline.status import DiagnosticCode
from linkscope.tariffs.assembly import (
    TARIFF_MONOTONICITY_BROKEN,
    TARIFF_ORDER,
    Geo,
    Vertical,
    assemble_basket,
    assemble_tariffs,
)
from linkscope.tariffs.prices import MIN_BUDGET, TYPE_KEYS
from tests.offline_ahrefs import SocketBlockedError, block_sockets

FIXED_AT = "2026-08-17T00:00:00+00:00"
PROP = settings(
    max_examples=40,
    deadline=None,
    suppress_health_check=(HealthCheck.too_slow, HealthCheck.filter_too_much),
)
SHARE_TOL = Decimal("1e-12")
MONEY_ZERO = Decimal("0")


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


def _dec(value: object) -> Decimal:
    return Decimal(str(value))


def _sum_shares(shares: Mapping[str, Decimal]) -> Decimal:
    return sum((shares[key] for key in shares), MONEY_ZERO)


def _rebuild_total(quantities: Mapping[str, int], prices: Mapping[str, Decimal]) -> Decimal:
    return sum(
        (Decimal(int(quantities[key])) * prices[key] for key in quantities if key in prices),
        MONEY_ZERO,
    )


def _forecast_doc(
    bag: Mapping[str, Any],
    tariffs: Mapping[str, Any] | None = None,
    **settings_kw: Any,
) -> Any:
    settings_kw.setdefault("produced_at", FIXED_AT)
    settings_kw.setdefault("run_id", "prop")
    return run_forecast(
        {"forecast_inputs": dict(bag), "run_id": "prop"},
        tariffs,
        ForecastSettings(**settings_kw),
    )


def _series(document: Mapping[str, Any], tariff: str | None, scenario: str) -> list[float]:
    block = document["baseline"] if tariff is None else document["by_tariff"][tariff]
    return list(block[scenario]["monthly_organic_traffic"])


def _zero_tariffs() -> dict[str, Any]:
    return {
        "volume": {"k": 0.625, "D": 0.0, "L": 0.0, "N": 12, "G": 0.0},
        "tariffs": {
            "starter": {"D_monthly": 0.0, "L": 0.0},
            "standard": {"D_monthly": 0.0, "L": 0.0},
            "growth": {"D_monthly": 0.0, "L": 0.0},
            "scale": {"D_monthly": 0.0, "L": 0.0},
        },
    }


def _volume_tariffs(growths: Mapping[str, float], *, k: float = 0.625) -> dict[str, Any]:
    return {
        "volume": {"k": k, "T_median": 0.0},
        "tariffs": {
            name: {"D_monthly": float(growths[name])} for name in FORECAST_TARIFF_IDS
        },
    }


def _raw_from_rows(client: Mapping[str, Any], competitors: list[dict[str, Any]]) -> dict[str, Any]:
    client_domain = str(client["domain"])
    domains: dict[str, Any] = {
        client_domain: {key: value for key, value in client.items() if key != "domain"}
    }
    names: list[str] = []
    for row in competitors:
        domain = str(row["domain"])
        names.append(domain)
        domains[domain] = {key: value for key, value in row.items() if key != "domain"}
    return {
        "run_id": "prop",
        "client": {"domain": client_domain},
        "competitors": names,
        "domains": domains,
    }


def _metric_row(
    *,
    domain: str,
    rd: int,
    rd_year: int,
    traffic: int,
    backlinks: int,
    backlinks_year: int,
    rd_ns: int | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "domain": domain,
        "backlinks": backlinks,
        "backlinks_year_ago": backlinks_year,
        "referring_domains": rd,
        "referring_domains_year_ago": rd_year,
        "referring_domains_non_spam": rd if rd_ns is None else rd_ns,
        "url_rating": 10,
        "domain_rating": 20,
        "url_traffic": traffic,
        "keywords": 30,
        "dofollow_share": 0.6,
        "nofollow_share": 0.4,
    }
    if extra:
        row.update(extra)
    return row


def _keep_full(result: Any) -> None:
    assume(result.document is not None)
    assume(result.forecast_mode == "full")
    assume(result.error is None)


st_geo = st.sampled_from(list(Geo))
st_vertical = st.sampled_from(list(Vertical))
st_mode = st.sampled_from(("max", "if"))
st_n = st.sampled_from((3, 4, 5, 6))


@st.composite
def st_share_weights(draw: st.DrawFn) -> dict[str, Decimal]:
    weights = [draw(st.integers(min_value=0, max_value=80)) for _ in TYPE_KEYS]
    if sum(weights) == 0:
        weights[0] = 1
    return {key: Decimal(weight) for key, weight in zip(TYPE_KEYS, weights)}


@st.composite
def st_target_money(draw: st.DrawFn, geo: Geo) -> Decimal:
    floor = MIN_BUDGET[geo.value]
    steps = draw(st.integers(min_value=0, max_value=40))
    return floor + floor * Decimal(steps) / Decimal(5)


@st.composite
def st_ordered_targets(draw: st.DrawFn, geo: Geo) -> dict[str, Decimal]:
    floor = MIN_BUDGET[geo.value]
    cursor = floor
    out: dict[str, Decimal] = {}
    for name in TARIFF_ORDER:
        bump = draw(st.integers(min_value=0, max_value=12))
        cursor = cursor + floor * Decimal(bump) / Decimal(4)
        out[name] = cursor
    return out


@st.composite
def st_near_bag(draw: st.DrawFn) -> dict[str, float]:
    current = draw(st.floats(min_value=3000.0, max_value=14000.0, allow_nan=False, allow_infinity=False))
    mean = draw(
        st.floats(
            min_value=max(500.0, current * 0.6),
            max_value=current * 2.2,
            allow_nan=False,
            allow_infinity=False,
        )
    )
    assume(mean > 0)
    donors_mean = draw(st.floats(min_value=80.0, max_value=900.0, allow_nan=False, allow_infinity=False))
    donors_client = draw(
        st.floats(
            min_value=20.0,
            max_value=donors_mean * 1.8,
            allow_nan=False,
            allow_infinity=False,
        )
    )
    assume(donors_mean > 0)
    assume(donors_client >= 0)
    age = draw(st.floats(min_value=0.0, max_value=6.0, allow_nan=False, allow_infinity=False))
    assortment = draw(st.floats(min_value=0.35, max_value=1.8, allow_nan=False, allow_infinity=False))
    return {
        "client_organic_traffic": float(current),
        "average_competitor_organic_traffic": float(mean),
        "age_difference_years": float(age),
        "assortment_ratio": float(assortment),
        "client_donors": float(donors_client),
        "average_competitor_donors": float(donors_mean),
        "link_mass_ratio": float(donors_client) / float(donors_mean),
    }


@st.composite
def st_growth_pair(draw: st.DrawFn) -> tuple[float, float]:
    left = draw(st.floats(min_value=0.0, max_value=90.0, allow_nan=False, allow_infinity=False))
    right = draw(st.floats(min_value=0.0, max_value=90.0, allow_nan=False, allow_infinity=False))
    small, large = sorted((float(left), float(right)))
    assume(large > small)
    return small, large


@st.composite
def st_anchor_bands(draw: st.DrawFn) -> dict[str, tuple[Decimal, Decimal]]:
    bands: dict[str, tuple[Decimal, Decimal]] = {}
    for key in ANCHOR_CLASSES:
        lo = Decimal(draw(st.integers(min_value=0, max_value=90)))
        width = Decimal(draw(st.integers(min_value=0, max_value=25)))
        hi = lo + width
        if hi > Decimal("100"):
            hi = Decimal("100")
        assume(lo <= hi)
        bands[key] = (lo, hi)
    return bands


@st.composite
def st_complete_type_counts(draw: st.DrawFn) -> dict[str, int]:
    counts = {key: draw(st.integers(min_value=0, max_value=40)) for key in SCHEMA_CATEGORIES}
    if sum(counts.values()) == 0:
        counts["crowd"] = 1
    counts["spam"] = draw(st.integers(min_value=0, max_value=15))
    return counts


@st.composite
def st_subject_row(draw: st.DrawFn, domain: str, *, allow_zero_rd: bool = True) -> dict[str, Any]:
    low = 0 if allow_zero_rd else 1
    rd = draw(st.integers(min_value=low, max_value=4000))
    growth = draw(st.integers(min_value=-400, max_value=800))
    rd_year = rd - growth
    traffic = draw(st.integers(min_value=1, max_value=8000))
    backlinks = draw(st.integers(min_value=0, max_value=20000))
    bl_growth = draw(st.integers(min_value=-800, max_value=2000))
    return _metric_row(
        domain=domain,
        rd=rd,
        rd_year=rd_year,
        traffic=traffic,
        backlinks=backlinks,
        backlinks_year=backlinks - bl_growth,
        rd_ns=rd,
    )


@st.composite
def st_analysis_case(draw: st.DrawFn) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    n = draw(st_n)
    client = draw(st_subject_row("client.test", allow_zero_rd=True))
    competitors = [
        draw(st_subject_row(f"comp{index}.test", allow_zero_rd=True)) for index in range(n)
    ]
    if all(int(row["url_traffic"]) == 0 for row in competitors):
        competitors[0]["url_traffic"] = 1
    if all(int(row["referring_domains"]) == 0 for row in competitors):
        competitors[0]["referring_domains"] = 1
        competitors[0]["referring_domains_year_ago"] = 1
        competitors[0]["referring_domains_non_spam"] = 1
    return n, client, competitors


# ---------------------------------------------------------------------------
# 1. Tariff total = sum(qty * price).
# ---------------------------------------------------------------------------


@given(geo=st_geo, vertical=st_vertical, shares=st_share_weights(), steps=st.integers(0, 40))
@PROP
def test_law1_tariff_total_equals_sum_qty_price(
    geo: Geo,
    vertical: Vertical,
    shares: dict[str, Decimal],
    steps: int,
) -> None:
    target = MIN_BUDGET[geo.value] + MIN_BUDGET[geo.value] * Decimal(steps) / Decimal(5)
    basket = assemble_basket(target, geo, vertical, shares)
    rebuilt = _rebuild_total(basket.quantities, basket.prices)
    assert rebuilt == basket.total
    for key, qty in basket.quantities.items():
        assert qty >= 0
        if key in basket.prices:
            line = Decimal(qty) * basket.prices[key]
            assert line >= MONEY_ZERO

    analysis = min_only_analysis(n_competitors=3)
    result = compute_tariffs(
        analysis,
        {"geo": geo.value, "vertical": vertical.value},
        run_id="prop",
    )
    for block in result.document["tariffs"].values():
        prices = block["unit_prices"]
        rebuilt_doc = MONEY_ZERO
        for kind, qty in block["quantities"].items():
            price = prices.get(kind)
            if price is None:
                continue
            rebuilt_doc += Decimal(int(qty)) * _dec(price)
        assert rebuilt_doc == _dec(block["total"])


# ---------------------------------------------------------------------------
# 2. A mix claiming 100% matches its declared rounding tolerance.
# ---------------------------------------------------------------------------


@given(geo=st_geo, vertical=st_vertical, shares=st_share_weights(), steps=st.integers(0, 30))
@PROP
def test_law2_mix_shares_sum_to_one_within_rounding(
    geo: Geo,
    vertical: Vertical,
    shares: dict[str, Decimal],
    steps: int,
) -> None:
    target = MIN_BUDGET[geo.value] + MIN_BUDGET[geo.value] * Decimal(steps) / Decimal(5)
    basket = assemble_basket(target, geo, vertical, shares)
    assert abs(_sum_shares(basket.target_shares) - Decimal("1")) <= SHARE_TOL
    if basket.shares_used:
        assert abs(_sum_shares(basket.shares_used) - Decimal("1")) <= SHARE_TOL

    n = 3
    type_maps = []
    client_counts = {
        "crowd": 4,
        "articles": 6,
        "submits": 2,
        "pbn": 0,
        "web3": 1,
        "regional_directory": 1,
        "other": 1,
        "spam": 3,
    }
    type_maps.append(("client.test", client_counts))
    competitors = []
    for index in range(n):
        counts = {
            "crowd": 2 + index,
            "articles": 3,
            "submits": 1,
            "pbn": 0,
            "web3": 0,
            "regional_directory": 1,
            "other": 0,
            "spam": 1,
        }
        type_maps.append((f"comp{index}.test", counts))
        ns = sum(counts[key] for key in SCHEMA_CATEGORIES)
        competitors.append(
            _metric_row(
                domain=f"comp{index}.test",
                rd=ns + counts["spam"],
                rd_year=ns,
                traffic=20 + index,
                backlinks=40,
                backlinks_year=30,
                rd_ns=ns,
            )
        )
    client_ns = sum(client_counts[key] for key in SCHEMA_CATEGORIES)
    raw = _raw_from_rows(
        _metric_row(
            domain="client.test",
            rd=client_ns + client_counts["spam"],
            rd_year=client_ns,
            traffic=10,
            backlinks=20,
            backlinks_year=15,
            rd_ns=client_ns,
        ),
        competitors,
    )
    classified = {"type_counts": {domain: counts for domain, counts in type_maps}}
    analysis = analyze(raw, classified)
    without = analysis.schema["type_shares"]["without_spam"]
    client_sum = sum(without["client"]["categories"][key]["share"] for key in SCHEMA_CATEGORIES)
    assert client_sum == pytest.approx(1.0, abs=1e-9)
    for subject in without["competitors"]:
        share_sum = sum(subject["categories"][key]["share"] for key in SCHEMA_CATEGORIES)
        assert share_sum == pytest.approx(1.0, abs=1e-9)
    avg_sum = sum(without["competitor_average"][key]["share"] for key in SCHEMA_CATEGORIES)
    assert avg_sum == pytest.approx(1.0, abs=1e-9)
    # D3: the showcase basis partitions the complete unique sample by primary
    # category, so the seven categories sum to one on their own. Spam is an
    # independent overlay measured against the same denominator and is never
    # added to that sum.
    with_spam = analysis.schema["type_shares"]["with_spam"]["client"]
    with_sum = sum(with_spam["categories"][key]["share"] for key in SCHEMA_CATEGORIES)
    assert with_sum == pytest.approx(1.0, abs=1e-9)
    assert 0.0 <= with_spam["spam"]["share"] <= 1.0


@given(counts_list=st.lists(st_complete_type_counts(), min_size=3, max_size=6))
@PROP
def test_law2_generated_type_shares_sum_to_one(
    counts_list: list[dict[str, int]],
) -> None:
    n = len(counts_list)
    competitors = []
    type_counts: dict[str, dict[str, int]] = {}
    for index, counts in enumerate(counts_list):
        ns = sum(int(counts[key]) for key in SCHEMA_CATEGORIES)
        spam = int(counts.get("spam") or 0)
        domain = f"comp{index}.test"
        type_counts[domain] = dict(counts)
        competitors.append(
            _metric_row(
                domain=domain,
                rd=ns + spam,
                rd_year=max(ns - 1, 0),
                traffic=15 + index,
                backlinks=30,
                backlinks_year=20,
                rd_ns=ns,
            )
        )
    client_counts = {
        "crowd": 1,
        "articles": 1,
        "submits": 1,
        "pbn": 0,
        "web3": 0,
        "regional_directory": 0,
        "other": 0,
        "spam": 1,
    }
    type_counts["client.test"] = client_counts
    client_ns = sum(client_counts[key] for key in SCHEMA_CATEGORIES)
    raw = _raw_from_rows(
        _metric_row(
            domain="client.test",
            rd=client_ns + client_counts["spam"],
            rd_year=client_ns,
            traffic=8,
            backlinks=12,
            backlinks_year=10,
            rd_ns=client_ns,
        ),
        competitors,
    )
    analysis = analyze(raw, {"type_counts": type_counts})
    without = analysis.schema["type_shares"]["without_spam"]
    for subject in (without["client"], *without["competitors"]):
        share_sum = sum(subject["categories"][key]["share"] for key in SCHEMA_CATEGORIES)
        assert share_sum == pytest.approx(1.0, abs=1e-9)
    avg_sum = sum(without["competitor_average"][key]["share"] for key in SCHEMA_CATEGORIES)
    assert avg_sum == pytest.approx(1.0, abs=1e-9)
    assert analysis.schema["competitor_count"] == n


# ---------------------------------------------------------------------------
# 3. Quantity and donor-growth monotonicity.
# ---------------------------------------------------------------------------


@given(geo=st_geo, vertical=st_vertical, shares=st_share_weights(), bumps=st.lists(st.integers(0, 10), min_size=4, max_size=4))
@PROP
def test_law3_monotonicity_qty_and_donor_increment(
    geo: Geo,
    vertical: Vertical,
    shares: dict[str, Decimal],
    bumps: list[int],
) -> None:
    floor = MIN_BUDGET[geo.value]
    cursor = floor
    targets: dict[str, Decimal] = {}
    for name, bump in zip(TARIFF_ORDER, bumps):
        cursor = cursor + floor * Decimal(bump) / Decimal(5)
        targets[name] = cursor
    assembled = assemble_tariffs(
        targets,
        geo,
        vertical,
        shares,
        monotonicity=True,
    )
    if TARIFF_MONOTONICITY_BROKEN not in assembled.warnings and assembled.monotonicity_holds:
        items = [assembled.tariffs[name] for name in TARIFF_ORDER if name in assembled.tariffs]
        for prev, nxt in zip(items, items[1:]):
            assert nxt.n_links >= prev.n_links
            assert nxt.total >= prev.total
            keys = set(prev.quantities) | set(nxt.quantities)
            for key in keys:
                assert nxt.qty(key) >= prev.qty(key)

    n = 4
    rds = [800, 1200, 1600, 2000][:n]
    growths = [48, 96, 144, 192][:n]
    analysis = min_only_analysis(
        n_competitors=n,
        client_rd=400,
        competitor_rd=rds[0],
        growth=growths[0],
    )
    for index, (rd, growth) in enumerate(zip(rds, growths)):
        domain = f"comp{index}.example"
        analysis["metrics"][domain]["referring_domains"] = rd
        analysis["metrics"][domain]["referring_domains_non_spam"] = rd
        analysis["metrics"][domain]["referring_domains_growth"] = growth
        analysis["metrics"][domain]["referring_domains_growth_non_spam"] = growth
    computed = compute_tariffs(
        analysis,
        {
            "geo": geo.value,
            "vertical": vertical.value,
            "monotonicity": True,
            "horizon_months": 12,
        },
        run_id="prop",
    )
    codes = {item.code for item in computed.diagnostics}
    if DiagnosticCode.TARIFF_MONOTONICITY_BROKEN.value not in codes:
        order = ("starter", "standard", "growth", "scale")
        blocks = [computed.document["tariffs"][name] for name in order]
        for prev, nxt in zip(blocks, blocks[1:]):
            for kind, qty in prev["quantities"].items():
                assert int(nxt["quantities"][kind]) >= int(qty)
            assert _dec(nxt["D_monthly"]) >= _dec(prev["D_monthly"])
            assert int(nxt["L"]) >= int(prev["L"])


# ---------------------------------------------------------------------------
# 4. Larger purchases do not lower the year-end forecast in full mode.
# Max-mode control: inherited IF is discontinuous when a rising ceiling
# crosses current, so this invariant must not constrain the IF default.
# ---------------------------------------------------------------------------


@example(
    bag={
        "client_organic_traffic": 10000.0,
        "average_competitor_organic_traffic": 8000.0,
        "age_difference_years": 0.0,
        "assortment_ratio": 1.0,
        "client_donors": 500.0,
        "average_competitor_donors": 500.0,
        "link_mass_ratio": 1.0,
    },
    pair=(0.0, 80.0),
)
@example(
    bag={
        "client_organic_traffic": 8000.0,
        "average_competitor_organic_traffic": 16000.0,
        "age_difference_years": 0.0,
        "assortment_ratio": 1.0,
        "client_donors": 500.0,
        "average_competitor_donors": 500.0,
        "link_mass_ratio": 1.0,
    },
    pair=(5.0, 40.0),
)
@given(bag=st_near_bag(), pair=st_growth_pair())
@PROP
def test_law4_larger_purchase_does_not_reduce_year_end_in_max_mode(
    bag: dict[str, float],
    pair: tuple[float, float],
) -> None:
    small, large = pair
    left = _forecast_doc(
        bag,
        _volume_tariffs({name: small for name in FORECAST_TARIFF_IDS}),
        achievable_mode="max",
    )
    right = _forecast_doc(
        bag,
        _volume_tariffs({name: large for name in FORECAST_TARIFF_IDS}),
        achievable_mode="max",
    )
    _keep_full(left)
    _keep_full(right)
    for scenario in SCENARIO_IDS:
        year_small = _series(left.document, "growth", scenario)[-1]
        year_large = _series(right.document, "growth", scenario)[-1]
        assert year_large + 1e-9 >= year_small


# ---------------------------------------------------------------------------
# 5. Zero purchase equals baseline in both achievable modes.
# ---------------------------------------------------------------------------


@given(bag=st_near_bag(), mode=st_mode)
@PROP
def test_law5_zero_purchase_equals_baseline(bag: dict[str, float], mode: str) -> None:
    result = _forecast_doc(bag, _zero_tariffs(), achievable_mode=mode)
    _keep_full(result)
    document = result.document
    for tariff_id in FORECAST_TARIFF_IDS:
        for scenario in SCENARIO_IDS:
            assert _series(document, tariff_id, scenario) == pytest.approx(
                _series(document, None, scenario)
            )


# ---------------------------------------------------------------------------
# 6. Scenario order
# ---------------------------------------------------------------------------
# The control check verifies order on the control set (test_forecast.py
# test_scenarios_ordered_very_pessimistic_to_optimistic). That test is green.
# Generated inputs with a rising ceiling are not the control set: the 8.2
# shift can put pessimistic above realistic. Documented below, not xfail.


def _law6_rising_ceiling_case() -> tuple[dict[str, float], dict[str, Any]]:
    bag = {
        "client_organic_traffic": 3000.0,
        "average_competitor_organic_traffic": 1800.0,
        "age_difference_years": 0.0,
        "assortment_ratio": 1.0,
        "client_donors": 20.0,
        "average_competitor_donors": 80.0,
        "link_mass_ratio": 0.25,
    }
    tariffs = _volume_tariffs(
        {
            "starter": 74.0 * 0.25, "standard": 74.0 * 0.5, "growth": 74.0, "scale": 74.0 * 0.8,
        }
    )
    return bag, tariffs


def test_law6_generated_rising_ceiling_can_invert() -> None:
    """Known conflict with acceptance 15.2, pending V-42; do not clamp."""
    bag, tariffs = _law6_rising_ceiling_case()
    result = _forecast_doc(bag, tariffs, achievable_mode="max")
    assert result.document is not None
    assert result.forecast_mode == "full"
    pess = _series(result.document, "growth", "pessimistic")
    real = _series(result.document, "growth", "realistic")
    assert pess[12] > real[12]


def test_law6_rising_ceiling_inversion_emits_warning() -> None:
    bag, tariffs = _law6_rising_ceiling_case()
    result = _forecast_doc(bag, tariffs, achievable_mode="max")
    warnings = [
        item
        for item in result.diagnostics
        if item.code is DiagnosticCode.FORECAST_SCENARIO_ORDER_BROKEN
    ]
    assert len(warnings) == 1
    assert "growth: pessimistic >= realistic" in warnings[0].detail
    assert "first violation month 12" in warnings[0].detail


def test_law6_ordered_forecast_does_not_emit_order_warning() -> None:
    bag, _tariffs = _law6_rising_ceiling_case()
    result = _forecast_doc(bag, _zero_tariffs(), achievable_mode="max")
    assert result.document is not None
    assert result.forecast_mode == "full"
    assert (
        DiagnosticCode.FORECAST_SCENARIO_ORDER_BROKEN.value
        not in result.diagnostic_codes()
    )


@given(bag=st_near_bag(), mode=st_mode)
@PROP
def test_law6_scenarios_ordered_when_purchase_is_zero(
    bag: dict[str, float],
    mode: str,
) -> None:
    """Same scope as 15.2: zero purchase, ceiling does not rise with k-shift."""
    result = _forecast_doc(bag, _zero_tariffs(), achievable_mode=mode)
    _keep_full(result)
    order = ("very_pessimistic", "pessimistic", "realistic", "optimistic")
    for tariff_id in (None, *FORECAST_TARIFF_IDS):
        rows = [_series(result.document, tariff_id, name) for name in order]
        assert all(len(row) == HORIZON for row in rows)
        for month in range(HORIZON):
            column = [row[month] for row in rows]
            assert column[0] <= column[1] + 1e-9
            assert column[1] <= column[2] + 1e-9
            assert column[2] <= column[3] + 1e-9


# ---------------------------------------------------------------------------
# 7. No negative traffic cells.
# ---------------------------------------------------------------------------


@given(bag=st_near_bag(), growth=st.floats(0.0, 80.0, allow_nan=False, allow_infinity=False), mode=st_mode)
@PROP
def test_law7_no_negative_traffic_cells(
    bag: dict[str, float],
    growth: float,
    mode: str,
) -> None:
    result = _forecast_doc(
        bag,
        _volume_tariffs({name: growth for name in FORECAST_TARIFF_IDS}),
        achievable_mode=mode,
    )
    _keep_full(result)
    for tariff_id in (None, *FORECAST_TARIFF_IDS):
        block = (
            result.document["baseline"]
            if tariff_id is None
            else result.document["by_tariff"][tariff_id]
        )
        for scenario in SCENARIO_IDS:
            series = block[scenario]["monthly_organic_traffic"]
            assert series is not None
            assert len(series) == HORIZON
            for value in series:
                assert value is not None
                assert math.isfinite(value)
                assert value >= 0.0


# ---------------------------------------------------------------------------
# 8. Anchor mix totals 100 and stays in band, or emits ANCHOR_MIX_ADJUSTED.
# ---------------------------------------------------------------------------


@given(bands=st_anchor_bands())
@PROP
def test_law8_anchor_mix_sums_to_100_and_stays_in_band_or_adjusted(
    bands: dict[str, tuple[Decimal, Decimal]],
) -> None:
    mix = normalise_anchor_mix(bands)
    assert sum(mix.percent.values()) == Decimal("100")
    in_band = all(
        bands[key][0] <= mix.percent[key] <= bands[key][1] for key in ANCHOR_CLASSES
    )
    if not in_band:
        assert mix.adjusted is True
    default = normalise_anchor_mix()
    assert sum(default.percent.values()) == Decimal("100")
    if not default.adjusted:
        for key, (lo, hi) in (
            ("unanchored", (Decimal("75"), Decimal("80"))),
            ("brand", (Decimal("0"), Decimal("0"))),
            ("exact", (Decimal("20"), Decimal("25"))),
            ("partial", (Decimal("0"), Decimal("0"))),
        ):
            assert lo <= default.percent[key] <= hi


# ---------------------------------------------------------------------------
# 9. Gap = competitor mean minus client.
# ---------------------------------------------------------------------------


@given(case=st_analysis_case())
@PROP
def test_law9_gap_is_average_minus_client(
    case: tuple[int, dict[str, Any], list[dict[str, Any]]],
) -> None:
    n, client, competitors = case
    raw = _raw_from_rows(client, competitors)
    try:
        result = analyze(raw, {})
    except ZeroCompetitorMeanError:
        assume(False)
        return
    assert result.schema["competitor_count"] == n
    client_metrics = result.schema["client"]["metrics"]
    averages = result.schema["averages"]
    gaps = result.schema["gaps"]
    assert "dofollow_nofollow" not in averages
    assert "dofollow_nofollow" not in gaps
    for key in AVERAGED_SCHEMA:
        avg = averages[key]
        ours = client_metrics[key]
        gap = gaps[key]
        if avg.get("available") and ours.get("available"):
            assert gap.get("available") is True
            assert gap["value"] == pytest.approx(float(avg["value"]) - float(ours["value"]))
        else:
            assert gap.get("available") is False
            assert gap["value"] is None


# ---------------------------------------------------------------------------
# 10. Dynamics F = donor growth / RD when RD>0; never 0/0.
# ---------------------------------------------------------------------------


@given(case=st_analysis_case())
@PROP
def test_law10_dynamics_f_is_growth_over_rd(
    case: tuple[int, dict[str, Any], list[dict[str, Any]]],
) -> None:
    n, client, competitors = case
    raw = _raw_from_rows(client, competitors)
    try:
        result = analyze(raw, {})
    except ZeroCompetitorMeanError:
        assume(False)
        return
    subjects = [result.schema["client"], *result.schema["competitors"]]
    rows = [client, *competitors]
    for subject, row in zip(subjects, rows):
        rd = int(row["referring_domains"])
        growth = int(row["referring_domains"]) - int(row["referring_domains_year_ago"])
        cell = subject["metrics"]["dynamics_f"]
        growth_cell = subject["metrics"]["referring_domains_growth_year"]
        if rd == 0:
            assert cell["available"] is False
            assert cell["value"] is None
            reason = str(cell.get("absence_reason") or "")
            assert "zero" in reason
            continue
        assert growth_cell.get("available") is True
        assert growth_cell["value"] == pytest.approx(float(growth))
        assert cell.get("available") is True
        assert cell["value"] is not None
        assert math.isfinite(cell["value"])
        assert cell["value"] == pytest.approx(float(growth) / float(rd))
        assert not math.isnan(cell["value"])


# ---------------------------------------------------------------------------
# 11. N is not hard-coded to 3: list lengths 3, 4, 5, and 6 all work.
# ---------------------------------------------------------------------------


@given(
    n=st_n,
    traffics=st.lists(st.integers(20, 400), min_size=6, max_size=6),
    rds=st.lists(st.integers(50, 800), min_size=6, max_size=6),
    growths=st.lists(st.integers(12, 240), min_size=6, max_size=6),
)
@PROP
def test_law11_n_is_not_assumed_three(
    n: int,
    traffics: list[int],
    rds: list[int],
    growths: list[int],
) -> None:
    used_traffic = traffics[:n]
    used_rd = rds[:n]
    used_growth = growths[:n]
    if n > 3:
        assume(sum(used_traffic) / n != sum(used_traffic[:3]) / 3)
        assume(sum(used_rd) / n != sum(used_rd[:3]) / 3)
    competitors = [
        _metric_row(
            domain=f"comp{index}.test",
            rd=used_rd[index],
            rd_year=used_rd[index] - used_growth[index],
            traffic=used_traffic[index],
            backlinks=used_rd[index] * 3,
            backlinks_year=used_rd[index] * 2,
            rd_ns=used_rd[index],
        )
        for index in range(n)
    ]
    client = _metric_row(
        domain="client.test",
        rd=40,
        rd_year=30,
        traffic=10,
        backlinks=80,
        backlinks_year=60,
        rd_ns=40,
    )
    raw = _raw_from_rows(client, competitors)
    try:
        analysis = analyze(raw, {})
    except ZeroCompetitorMeanError:
        assume(False)
        return
    assert analysis.schema["competitor_count"] == n
    assert len(analysis.schema["competitors"]) == n
    mean_traffic = sum(used_traffic) / n
    mean_rd = sum(used_rd) / n
    assert analysis.schema["averages"]["url_traffic"]["value"] == pytest.approx(mean_traffic)
    assert analysis.schema["averages"]["referring_domains"]["value"] == pytest.approx(mean_rd)
    if n > 3:
        assert analysis.schema["averages"]["url_traffic"]["value"] != pytest.approx(
            sum(used_traffic[:3]) / 3
        )
        assert analysis.schema["averages"]["referring_domains"]["value"] != pytest.approx(
            sum(used_rd[:3]) / 3
        )

    fixture_analysis = {
        "client": "client.test",
        "competitors": [f"comp{index}.test" for index in range(n)],
        "competitor_count": n,
        "metrics": {
            "client.test": {
                "referring_domains": 40,
                "referring_domains_non_spam": 40,
                "referring_domains_growth": 10,
                "referring_domains_growth_non_spam": 10,
            }
        },
    }
    for index in range(n):
        domain = f"comp{index}.test"
        fixture_analysis["metrics"][domain] = {
            "referring_domains": used_rd[index],
            "referring_domains_non_spam": used_rd[index],
            "referring_domains_growth": used_growth[index],
            "referring_domains_growth_non_spam": used_growth[index],
        }
    tariffs = compute_tariffs(
        fixture_analysis,
        {"geo": "tier1", "vertical": "standard", "horizon_months": 12},
        run_id="prop",
    )
    assert tariffs.volume.n_competitors == n
    expected_g = Decimal(sum(used_rd)) / Decimal(n) - Decimal(40)
    assert tariffs.volume.G == expected_g

    forecast = run_forecast(
        analysis.schema,
        {
            "volume": {"k": 0.625, "T_median": 0.0},
            "tariffs": {
                "starter": {"D_monthly": 0.0},
                "standard": {"D_monthly": 0.0},
                "growth": {"D_monthly": 0.0},
                "scale": {"D_monthly": 0.0},
            },
        },
        ForecastSettings(produced_at=FIXED_AT, run_id="prop"),
    )
    assert forecast.document is not None
    assert forecast.document["current_organic_traffic"] == pytest.approx(10.0)
    mean_from_schema = analysis.schema["averages"]["url_traffic"]["value"]
    assert mean_from_schema == pytest.approx(mean_traffic)
    if n > 3:
        three_only = analyze(
            _raw_from_rows(client, competitors[:3]),
            {},
        )
        assert three_only.schema["averages"]["url_traffic"]["value"] != pytest.approx(
            mean_traffic
        )
        forecast_three = run_forecast(
            three_only.schema,
            _zero_tariffs(),
            ForecastSettings(produced_at=FIXED_AT, run_id="prop3"),
        )
        if (
            forecast.document is not None
            and forecast_three.document is not None
            and forecast.forecast_mode == forecast_three.forecast_mode == "full"
        ):
            assert forecast.document["achievable_organic_traffic"] != pytest.approx(
                forecast_three.document["achievable_organic_traffic"]
            )


def test_offline_harness_does_not_need_a_key() -> None:
    assert os.environ.get("AHREFS_API_KEY") is None
    with pytest.raises(SocketBlockedError):
        import socket

        socket.create_connection(("203.0.113.1", 443), timeout=0.1)
