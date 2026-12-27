"""Exact-base volume oracles: evidence provenance, dialects and failure order."""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal, InvalidOperation

import pytest

from linkscope.tariffs.assembly import Geo, Vertical
from linkscope.tariffs.inputs import paces_map, subjects
from linkscope.tariffs.models import TariffSettings, TariffsInputError
from linkscope.tariffs.volume import compute_volume, volume_and_shares

NS = "referring_domains_non_spam"
GROWTH = "referring_domains_non_spam_growth_year"
ALL_GROWTH = "referring_domains_growth_year"
SETTINGS = {"geo": "tier1", "vertical": "standard"}


def _analysis(
    growths=(12, 24, 36), rds=(112, 124, 136), *, client_rd=100,
    all_growths=(120, -120, 0), dialect="inline",
):
    client = {"domain": "client.example", "metrics": {NS: client_rd, "referring_domains": 9000}}
    rows = [
        {"domain": f"comp{i}.example", "metrics": {
            NS: rd, GROWTH: growth, ALL_GROWTH: all_growths[i], "referring_domains": 9999,
        }}
        for i, (rd, growth) in enumerate(zip(rds, growths))
    ]
    if dialect == "inline":
        return {"client": client, "competitors": rows}
    metrics = {client["domain"]: client["metrics"], **{r["domain"]: r["metrics"] for r in rows}}
    if dialect == "flat":
        return {"client": client["domain"], "competitors": [r["domain"] for r in rows], "metrics": metrics}
    return {"client": client, "competitors": [{"domain": r["domain"]} for r in rows], "metrics": metrics}


def _share_cells(analysis):
    analysis["type_shares"] = {"without_spam": {"by_domain": {
        "comp0.example": {"articles": 100},
        "comp1.example": {"submits": 100},
        "comp2.example": {"crowd": 100},
    }}}
    return analysis


@pytest.mark.parametrize("dialect", ["inline", "flat", "mixed"])
@pytest.mark.parametrize("basis", ["auto", " ns ", "non-spam", NS])
def test_volume_literal_formula_and_serialized_key_order(dialect, basis):
    analysis = _analysis(dialect=dialect)
    original = deepcopy(analysis)
    volume, diagnostics, _shares = compute_volume(analysis, {**SETTINGS, "g_basis": basis})
    assert analysis == original
    expected = {
        "T_median": 2, "T_max": 3, "G": 24, "G_basis": NS,
        "N": 12, "N_requested": 12, "D": 5, "k": 0.625,
        "L": 8, "nature_cap_applied": False,
    }
    assert volume.as_dict() == expected
    assert list(volume.as_dict()) == list(expected)
    assert diagnostics == ()
    assert volume.client_rd == Decimal(100)
    assert volume.n_competitors == 3


def test_t_fallback_does_not_change_gap_or_share_selection_basis():
    analysis = _share_cells(_analysis(growths=(None, None, None)))
    before = deepcopy(analysis)
    volume, diagnostics, shares = compute_volume(analysis, SETTINGS)
    assert analysis == before
    assert (volume.T_median, volume.T_max, volume.G, volume.D, volume.L) == (
        Decimal(0), Decimal(10), Decimal(24), Decimal(12), Decimal("19.2"),
    )
    assert volume.G_basis == NS
    # Original-basis paces are all unavailable: every competitor supplies shares,
    # not just the positive all-donor-growth competitor selected by the T fallback.
    assert shares == {"crowd": Decimal(100) / 3, "article": Decimal(100) / 3, "submit": Decimal(100) / 3}
    assert list(shares) == ["crowd", "article", "submit"]
    assert [d.as_dict() for d in diagnostics] == [{
        "code": "NOT_AVAILABLE",
        "detail": "non-spam donor growth absent; T uses all-donor growth",
    }]


def test_one_zero_pace_prevents_fallback_and_missing_rows_do_not_become_zeroes():
    analysis = _analysis(growths=(0, None, None), all_growths=("bad", "bad", "bad"))
    volume, diagnostics, _shares = compute_volume(analysis, SETTINGS)
    assert (volume.T_median, volume.T_max, volume.D, volume.L) == (0, 0, 2, Decimal("3.2"))
    assert [d.as_dict() for d in diagnostics] == [{
        "code": "API_PARTIAL_DATA", "detail": "donor growth missing for 2 competitor(s)",
    }]


def test_diagnostic_order_is_cohort_then_fallback_then_growth_then_rd():
    analysis = _analysis(growths=(None, None), rds=(112, None), all_growths=(12, None))
    volume, diagnostics, _shares = compute_volume(analysis, SETTINGS)
    assert (volume.T_median, volume.T_max, volume.G, volume.D) == (1, 1, 12, 2)
    assert [d.as_dict() for d in diagnostics] == [
        {"code": "API_PARTIAL_DATA", "detail": "competitors=2; INSUFFICIENT_COMPETITORS is a pipeline code, not a tariff diagnostic"},
        {"code": "NOT_AVAILABLE", "detail": "non-spam donor growth absent; T uses all-donor growth"},
        {"code": "API_PARTIAL_DATA", "detail": "donor growth missing for 1 competitor(s)"},
        {"code": "API_PARTIAL_DATA", "detail": "referring_domains_non_spam missing for 1 competitor(s)"},
    ]


def test_duplicate_domains_keep_row_statistics_and_last_pace_for_shares():
    analysis = _share_cells(_analysis(growths=(-12, 24, 0)))
    analysis["competitors"][1]["domain"] = "comp0.example"
    analysis["competitors"][1]["anomalous"] = True
    volume, _diagnostics, shares = compute_volume(analysis, SETTINGS)
    assert (volume.T_median, volume.T_max, volume.G, volume.D, volume.n_competitors) == (0, 2, 24, 4, 3)
    assert shares == {"article": Decimal(100)}
    paces = paces_map(subjects(analysis), NS)
    assert paces == {"comp0.example": Decimal(2), "comp2.example": Decimal(0)}
    assert list(paces) == ["comp0.example", "comp2.example"]


def test_last_missing_duplicate_pace_replaces_an_earlier_available_pace():
    analysis = _share_cells(_analysis(growths=(12, None, 0)))
    analysis["competitors"][1]["domain"] = "comp0.example"
    volume, diagnostics, shares = compute_volume(analysis, SETTINGS)
    assert (volume.T_median, volume.T_max) == (Decimal("0.5"), Decimal(1))
    assert shares == {"crowd": Decimal(100)}
    assert paces_map(subjects(analysis), NS) == {"comp0.example": None, "comp2.example": Decimal(0)}
    assert diagnostics[0].detail == "donor growth missing for 1 competitor(s)"


@pytest.mark.parametrize("key", [GROWTH, "referring_domains_growth_non_spam", "donors_growth_non_spam"])
@pytest.mark.parametrize("cell", [12, "12,0", {"available": True, "value": "12.0"}, {"value": {"value": 12}}])
def test_supported_growth_keys_and_envelopes_have_identical_public_numbers(key, cell):
    analysis = _analysis(growths=(None, None, None))
    for row in analysis["competitors"]:
        row["metrics"].pop(GROWTH)
        row["metrics"][key] = deepcopy(cell)
    volume, diagnostics, _shares = compute_volume(analysis, SETTINGS)
    assert (volume.T_median, volume.T_max, volume.G, volume.D) == (1, 1, 24, 3)
    assert diagnostics == ()


def test_growth_key_precedence_skips_unavailable_but_not_malformed_values():
    analysis = _analysis()
    metrics = analysis["competitors"][0]["metrics"]
    metrics[GROWTH] = {"available": False, "value": "bad"}
    metrics["referring_domains_growth_non_spam"] = 12
    metrics["donors_growth_non_spam"] = "bad"
    assert compute_volume(analysis, SETTINGS)[0].T_max == 3
    metrics[GROWTH] = "bad"
    with pytest.raises(InvalidOperation) as caught:
        compute_volume(analysis, SETTINGS)
    assert str(caught.value) == "[<class 'decimal.ConversionSyntax'>]"


@pytest.mark.parametrize("case", ["no_growth_before_zero_mean", "no_growth_before_shares", "basis_before_growth", "basis_forbids_all", "settings_before_subjects"])
def test_volume_failure_precedence_is_not_weakened_to_fallback(case):
    analysis = _analysis(growths=(None, None, None), rds=(0, 0, 0), all_growths=(None, None, None))
    settings = dict(SETTINGS)
    expected = "no competitor donor-growth values; cannot compute T"
    code = "API_PARTIAL_DATA"
    if case == "no_growth_before_shares":
        settings["shares"] = {"articles": "bad"}
    elif case == "basis_before_growth":
        analysis["client"]["metrics"][NS] = None
        analysis["competitors"][0]["metrics"][GROWTH] = "bad"
        expected = "non-spam G is unavailable; all-referring-domains fallback is disabled"
    elif case == "basis_forbids_all":
        settings["g_basis"] = "all"
        expected = "G must use non-spam referring domains"
        code = "FAILED"
    elif case == "settings_before_subjects":
        analysis = {}
        settings["k"] = 0
        expected = "k must be in (0, 1], got 0"
        code = "FAILED"
    with pytest.raises(TariffsInputError) as caught:
        compute_volume(analysis, settings)
    assert type(caught.value) is TariffsInputError
    assert str(caught.value) == expected
    assert caught.value.code == code


def test_zero_mean_rd_is_strict_even_when_growth_and_shares_exist():
    with pytest.raises(TariffsInputError) as caught:
        compute_volume(_analysis(rds=(0, 0, 0)), SETTINGS)
    assert str(caught.value) == "competitor average referring domains is 0; comparison is meaningless"
    assert caught.value.code == "FAILED"


@pytest.mark.parametrize("rate,cap,unreachable", [("0.05", False, False), ("0.0499", True, True), ("0.03", True, True)])
def test_cap_inclusive_boundary_and_impossible_horizon_are_unchanged(rate, cap, unreachable):
    volume, diagnostics, _shares = compute_volume(_analysis(), {**SETTINGS, "nature_cap_rate": rate})
    assert volume.nature_cap_applied is cap
    assert volume.horizon_unreachable is unreachable
    assert volume.D == min(Decimal(5), Decimal(rate) * 100)
    assert bool(diagnostics) is cap
    if rate == "0.03":
        assert volume.actual_horizon is None
        assert volume.N == 12
    elif rate == "0.0499":
        assert volume.actual_horizon == Decimal(24) / Decimal("1.99")
        assert volume.N == 13


@pytest.mark.parametrize("client_rd,growths,g,d", [(124, (12, 24, 36), 0, 2), (200, (-12, -24, -36), -76, 0), (0, (12, 24, 36), 124, 0)])
def test_retention_and_zero_client_paths_preserve_their_formulas(client_rd, growths, g, d):
    volume, diagnostics, _shares = compute_volume(_analysis(growths=growths, client_rd=client_rd), SETTINGS)
    assert (volume.G, volume.D) == (g, d)
    assert volume.nature_cap_applied is False
    assert bool(diagnostics) is (client_rd == 0)
    if client_rd == 0:
        assert diagnostics[0].code == "BUDGET_BELOW_MINIMUM"


@pytest.mark.parametrize("k", [Decimal(0), Decimal(-1)])
def test_internal_orchestration_keeps_its_existing_nonpositive_k_guard(k):
    settings = TariffSettings(geo=Geo.TIER1, vertical=Vertical.STANDARD, k=k)
    volume, _diagnostics, _shares = volume_and_shares(_analysis(), settings)
    assert volume.D == 5
    assert volume.L == 0
