# -*- coding: utf-8 -*-
"""CODE-001: equivalent price geo spellings must not diverge at launch.

These tests state the invariant across built-in markets (tier1, tier2, emerging).
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from linkscope.constants import PRICE_GEO_CANON, canon_price_geo
from linkscope.pipeline.settings import (
    PipelineSettings,
    _validate_tariff_launch,
    default_currency,
)
from linkscope.pipeline.stages import PipelineError
from linkscope.tariffs.assembly import Geo, parse_geo
from linkscope.tariffs.constants import GEO_TO_PRICE_GEO, PRICE_GEO_TO_GEO
from linkscope.tariffs.prices import CURRENCY, GEO_ALIASES, MIN_BUDGET
from linkscope.tariffs.settings import parse_settings
from linkscope.tariffs.support import geo_from_mapping
from tests.offline_ahrefs import block_sockets

ALIASES = sorted(PRICE_GEO_CANON)
PRICE_GEOS = sorted(set(PRICE_GEO_CANON.values()))

DERIVE = object()


def _settings(
    geo: str, budget: Decimal | None, budget_currency: object = DERIVE
) -> PipelineSettings:
    targets = None
    if budget is not None:
        targets = {
            "starter": budget,
            "standard": budget + Decimal("1"),
            "growth": budget + Decimal("2"),
            "scale": budget + Decimal("1"),
        }
    settings = PipelineSettings(
        geo=geo, vertical="standard", client_budget=budget, tariff_targets=targets
    )
    if budget is not None:
        settings.client_budget_currency = (
            default_currency(geo)
            if budget_currency is DERIVE
            else budget_currency  # type: ignore[assignment]
        )
    return settings


def _verdict(geo: str, budget: Decimal | None) -> str:
    try:
        _validate_tariff_launch(_settings(geo, budget))
    except PipelineError as exc:
        return f"rejected: {exc}"
    return "accepted"


def _tariff_geo(alias: str) -> str:
    return PRICE_GEO_TO_GEO[canon_price_geo(alias)]


def _floor(alias: str) -> Decimal:
    return MIN_BUDGET[_tariff_geo(alias)]


def _spellings_by_price_geo() -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    for alias, price_geo in PRICE_GEO_CANON.items():
        groups.setdefault(price_geo, []).append(alias)
    return groups


# --- the launch gate ------------------------------------------------------


@pytest.mark.parametrize("price_geo", PRICE_GEOS)
def test_full_launch_matrix_agrees_across_spellings(price_geo: str) -> None:
    """One price_geo, one currency, one verdict, in every launch cell."""
    spellings = _spellings_by_price_geo()[price_geo]
    floor = MIN_BUDGET[PRICE_GEO_TO_GEO[price_geo]]
    budgets = [None, floor - Decimal("1"), floor, floor + Decimal("1")]

    assert len({default_currency(geo) for geo in spellings}) == 1

    for launch_currency in (None, "USD", "EUR"):
        for budget in budgets:
            for budget_currency in (DERIVE, None, "USD", "EUR"):
                if budget is None and budget_currency is not DERIVE:
                    continue
                verdicts = set()
                for geo in spellings:
                    settings = _settings(geo, budget, budget_currency)
                    settings.currency = launch_currency
                    try:
                        _validate_tariff_launch(settings)
                        verdicts.add("accepted")
                    except PipelineError as exc:
                        verdicts.add(f"rejected: {exc}")
                assert len(verdicts) == 1, (
                    price_geo, launch_currency, budget, budget_currency, verdicts
                )


@pytest.mark.parametrize("alias", ALIASES)
def test_no_spelling_bypasses_its_budget_floor(alias: str) -> None:
    floor = _floor(alias)
    assert _verdict(alias, floor - Decimal("1")).startswith(
        "rejected: client budget "
    )
    assert _verdict(alias, floor) == "accepted"
    assert _verdict(alias, Decimal("1")) != "accepted"


@pytest.mark.parametrize("alias", ALIASES)
def test_currency_follows_the_price_canon(alias: str) -> None:
    """Includes collect_mapping: raw.json currency is not exempt."""
    expected = CURRENCY[_tariff_geo(alias)]
    assert default_currency(alias) == expected
    assert _settings(alias, None).collect_mapping()["currency"] == expected


@pytest.mark.parametrize("alias", ALIASES)
def test_unset_budget_currency_is_rejected(alias: str) -> None:
    settings = _settings(alias, _floor(alias), None)
    with pytest.raises(PipelineError, match="no FX conversion"):
        _validate_tariff_launch(settings)


# --- the mapping dialects -------------------------------------------------


@pytest.mark.parametrize("price_geo", PRICE_GEOS)
def test_the_three_mapping_dialects_agree(price_geo: str) -> None:
    """Top-level geo, top-level price_geo and nested geography.price_geo."""
    expected = PRICE_GEO_TO_GEO[price_geo]
    dialects = (
        {"geo": price_geo},
        {"price_geo": price_geo},
        {"geography": {"price_geo": price_geo}},
    )
    assert {geo_from_mapping(d) for d in dialects} == {expected}
    assert {parse_geo(geo_from_mapping(d)) for d in dialects} == {Geo(expected)}


@pytest.mark.parametrize("alias", ALIASES)
def test_tariff_mapping_reaches_the_tariff_stage(alias: str) -> None:
    """Every spelling must survive PipelineSettings -> compute_tariffs."""
    settings = _settings(alias, None)
    assert parse_settings(settings.tariff_mapping()).geo is Geo(_tariff_geo(alias))


@pytest.mark.parametrize("alias", ALIASES)
def test_serialized_geography_stays_canonical(alias: str) -> None:
    """The dialect fix must not leak back into collect_mapping output."""
    price_geo = canon_price_geo(alias)
    collect = _settings(alias, None).collect_mapping()
    assert collect["geo"] == price_geo
    assert collect["geography"]["price_geo"] == price_geo
    assert _settings(alias, None).tariff_mapping()["geo"] == price_geo


def test_unmapped_spellings_pass_through_geo_from_mapping() -> None:
    """Normalization must not swallow what parse_geo is meant to judge."""
    assert geo_from_mapping({"geo": "atlantis"}) == "atlantis"
    assert geo_from_mapping({}) is None
    with pytest.raises(ValueError, match="unknown geo"):
        parse_geo("atlantis")


# --- what must not move ---------------------------------------------------


def test_direct_tariff_facade_vocabulary_is_not_widened() -> None:
    """parse_geo sits upstream of assemble_tariffs; its input is a contract."""
    expected = frozenset({"tier1", "tier2", "emerging"})
    assert set(GEO_ALIASES) == expected
    for rejected in ("atlantis", "unknown_region"):
        with pytest.raises(ValueError, match="unknown geo"):
            parse_geo(rejected)
    for kept in sorted(expected):
        assert isinstance(parse_geo(kept), Geo)


@pytest.mark.parametrize("alias", ALIASES)
def test_price_canon_and_tariff_tables_stay_consistent(alias: str) -> None:
    assert GEO_TO_PRICE_GEO[_tariff_geo(alias)] == canon_price_geo(alias)


def test_unknown_geo_keeps_its_base_error_precedence() -> None:
    """An unknown spelling must not gain a new launch-error contract."""
    assert _verdict("atlantis", Decimal("500")) == "accepted"
    assert _verdict("atlantis", None) == "accepted"
    assert default_currency("atlantis") == "USD"
    with block_sockets():
        with pytest.raises(ValueError, match="unknown price_geo"):
            _settings("atlantis", Decimal("500")).collect_mapping()


@pytest.mark.parametrize(
    "geo, currency",
    [
        ("", "USD"),
        ("   ", "USD"),
        (None, "USD"),
        (b"tier2", "USD"),
        (0, "USD"),
        (" TIER1 ", "USD"),
        ("TIER2", "EUR"),
        ("  emerging  ", "USD"),
    ],
)
def test_degenerate_and_mixed_case_geo_values(geo: object, currency: str) -> None:
    """Case and padding follow the canon; junk falls back to USD."""
    assert default_currency(geo) == currency  # type: ignore[arg-type]


def test_admission_opens_no_socket() -> None:
    with block_sockets():
        for alias in ALIASES:
            _verdict(alias, Decimal("1"))
            _verdict(alias, None)
