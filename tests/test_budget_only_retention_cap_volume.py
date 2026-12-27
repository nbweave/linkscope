"""E03A retention cap regressions. Authored for offline execution; UNEXECUTED here."""

from __future__ import annotations

import json
from copy import deepcopy
from decimal import Decimal
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker

from linkscope.modules.tariffs import compute_tariffs, min_only_analysis
from linkscope.pipeline.diagnostics import Diagnostic as RunDiagnostic
from linkscope.pipeline.diagnostics import map_status
from linkscope.pipeline.status import DiagnosticCode, ResultStatus
from linkscope.pipeline.tariff_delivery import client_tariff_delivery_ready
from linkscope.reporting.warnings import UNKNOWN_DESCRIPTION, is_russian_presentation, russian_description
from linkscope.tariffs.document import result_status
from linkscope.tariffs.models import Diagnostic, TariffsInputError
from linkscope.tariffs.volume import target_donors

ROOT = Path(__file__).resolve().parents[1]
RETENTION = "RETENTION_CAP_APPLIED"
HORIZON = "HORIZON_UNREACHABLE"
SETTINGS = {"geo": "tier1", "vertical": "standard"}


@pytest.mark.parametrize("gap", ["-5", "0"])
@pytest.mark.parametrize(
    "rd, pace, expected, binding",
    [
        ("50", "100", "7.5", True),
        ("1000", "200", "150", True),
        ("5000", "100", "100", False),
        ("1000", "150", "150", False),
        ("50", "0", "0", False),
        ("50", "-10", "0", False),
    ],
)
def test_retention_helper_caps_only_a_binding_positive_demand(
    gap: str, rd: str, pace: str, expected: str, binding: bool,
) -> None:
    d, n, applied, unreachable, horizon, diagnostics = target_donors(
        g=Decimal(gap), t_med=Decimal(pace), t_max=Decimal(pace),
        n_requested=18, client_rd=Decimal(rd), cap_rate=Decimal("0.15"),
    )
    assert (d, n, applied, unreachable, horizon) == (
        Decimal(expected), 18, binding, False, None,
    )
    assert [item.code for item in diagnostics] == ([RETENTION] if binding else [])
    if binding:
        assert diagnostics[0].as_dict() == {
            "code": RETENTION,
            "detail": (
                f"retention demand {pace} reduced to nature cap "
                f"{Decimal('0.15') * Decimal(rd)}; G={gap} <= 0"
            ),
        }


@pytest.mark.parametrize(
    "rd, rival_rd, annual_growth, expected, binding",
    [
        (50, 45, 1200, "7.5", True),
        (50, 50, 1200, "7.5", True),
        (1000, 900, 2400, "150", True),
        (1000, 1000, 2400, "150", True),
        (5000, 4900, 1200, "100", False),
        (5000, 5000, 1200, "100", False),
        (1000, 900, 1800, "150", False),
        (1000, 1000, 1800, "150", False),
        (50, 45, -120, "0", False),
        (50, 50, 0, "0", False),
    ],
)
def test_public_compute_tariffs_retention_cap_before_k(
    rd: int, rival_rd: int, annual_growth: int, expected: str, binding: bool,
) -> None:
    analysis = min_only_analysis(
        client_rd=rd, competitor_rd=rival_rd, growth=annual_growth,
    )
    result = compute_tariffs(analysis, SETTINGS)
    codes = {item.code for item in result.diagnostics}
    assert result.volume.G == Decimal(rival_rd - rd)
    assert result.D == Decimal(expected)
    assert result.L == result.D / result.k
    assert result.volume.nature_cap_applied is binding
    assert (RETENTION in codes) is binding
    assert HORIZON not in codes
    assert result.volume.horizon_unreachable is False
    assert result.volume.actual_horizon is None
    assert result.volume.N == result.volume.N_requested == 12
    assert result.document["volume"]["nature_cap_applied"] is binding
    assert any(item["code"] == RETENTION for item in result.document["diagnostics"]) is binding
    schema = json.loads((ROOT / "design/schemas/tariffs.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(result.document)


def test_all_donor_growth_fallback_keeps_nonspam_gap_and_cap_basis() -> None:
    analysis = min_only_analysis(client_rd=400, competitor_rd=350, growth=1800)
    analysis["metrics"]["client.example"]["referring_domains"] = 4000
    for domain in analysis["competitors"]:
        analysis["metrics"][domain]["referring_domains"] = 5000
        analysis["metrics"][domain]["referring_domains_growth_non_spam"] = None
    result = compute_tariffs(analysis, SETTINGS)
    assert result.volume.G_basis == "referring_domains_non_spam"
    assert result.volume.G == Decimal("-50")
    assert result.volume.client_rd == Decimal("400")
    assert result.volume.T_median == Decimal("150")
    assert result.D == Decimal("60")
    assert result.volume.nature_cap_applied is True
    assert {RETENTION, "NOT_AVAILABLE"}.issubset({item.code for item in result.diagnostics})
    assert HORIZON not in {item.code for item in result.diagnostics}
    assert result.volume.horizon_unreachable is False
    assert result.volume.actual_horizon is None


@pytest.mark.parametrize("gap", ["-5", "0", "200"])
def test_zero_client_rd_helper_skips_cap_unchanged(gap: str) -> None:
    d, n, applied, unreachable, horizon, diagnostics = target_donors(
        g=Decimal(gap), t_med=Decimal("100"), t_max=Decimal("200"),
        n_requested=12, client_rd=Decimal("0"), cap_rate=Decimal("0.15"),
    )
    assert (d, n, applied, unreachable, horizon) == (Decimal("0"), 12, False, False, None)
    assert [item.code for item in diagnostics] == ["BUDGET_BELOW_MINIMUM"]


def test_zero_client_rd_public_path_remains_geo_floor() -> None:
    result = compute_tariffs(
        min_only_analysis(client_rd=0, competitor_rd=200, growth=1200), SETTINGS,
    )
    assert result.D == result.L == Decimal("0")
    assert result.targets.real == Decimal("500")
    assert result.volume.nature_cap_applied is False
    assert not {RETENTION, HORIZON} & {item.code for item in result.diagnostics}


@pytest.mark.parametrize(
    "rd, rival_rd, annual_growth, expected_d, expected_n, expected_horizon, capped",
    [
        (50, 65, 1200, "7.5", 12, None, True),
        (400, 1100, 48, "60", 13, "12.5", True),
        (5000, 5120, 120, "20", 12, None, False),
    ],
)
def test_positive_gap_helper_and_public_horizon_behavior_unchanged(
    rd: int, rival_rd: int, annual_growth: int, expected_d: str,
    expected_n: int, expected_horizon: str | None, capped: bool,
) -> None:
    actual_horizon = None if expected_horizon is None else Decimal(expected_horizon)
    helper = target_donors(
        g=Decimal(rival_rd - rd), t_med=Decimal(annual_growth) / 12,
        t_max=Decimal(annual_growth) / 12, n_requested=12,
        client_rd=Decimal(rd), cap_rate=Decimal("0.15"),
    )
    assert helper[:5] == (Decimal(expected_d), expected_n, capped, capped, actual_horizon)
    result = compute_tariffs(
        min_only_analysis(client_rd=rd, competitor_rd=rival_rd, growth=annual_growth), SETTINGS,
    )
    assert result.D == Decimal(expected_d)
    assert result.volume.N == expected_n
    assert result.volume.N_requested == 12
    assert result.volume.nature_cap_applied is capped
    assert result.volume.horizon_unreachable is capped
    assert result.volume.actual_horizon == actual_horizon
    assert RETENTION not in {item.code for item in result.diagnostics}
    assert (HORIZON in {item.code for item in result.diagnostics}) is capped


def test_floor_and_realized_basket_are_not_relabelled_as_scalar_cap_proof() -> None:
    # Without the retention cap, this demand costs 800, above the 500 floor.
    result = compute_tariffs(
        min_only_analysis(client_rd=50, competitor_rd=45, growth=2400),
        {**SETTINGS, "shares": {"submit": 1}},
    )
    assert result.volume.T_median == Decimal("200")
    assert result.D == Decimal("7.5")
    assert result.L == Decimal("12")
    assert result.targets.real == Decimal("500")
    assert {RETENTION, "BUDGET_BELOW_MINIMUM"}.issubset(
        {item.code for item in result.diagnostics}
    )
    for block in result.document["tariffs"].values():
        links = sum(block["quantities"].values())
        assert block["L"] == links == 100
        assert Decimal(str(block["D_monthly"])) == Decimal(links) * result.k == Decimal("62.5")
        assert Decimal(str(block["D_monthly"])) > result.D
    assert client_tariff_delivery_ready(result.document, None) is False


def test_capped_real_preserves_d54_refusal_and_exact_target_precedence() -> None:
    analysis = min_only_analysis(client_rd=1000, competitor_rd=900, growth=2400)
    settings = {**SETTINGS, "shares": {"submit": 1}}
    proposal = compute_tariffs(analysis, settings)
    assert proposal.D == Decimal("150")
    assert proposal.targets.real == Decimal("1200")
    targets = {"starter": 1250, "standard": 1300, "growth": 1350, "scale": 1400}
    with pytest.raises(TariffsInputError, match="above computed benchmark 1200") as caught:
        compute_tariffs(analysis, {**settings, "client_budget": 1250, "tariff_targets": targets})
    assert caught.value.code == "FAILED"
    assert targets == {"starter": 1250, "standard": 1300, "growth": 1350, "scale": 1400}
    exact = {**targets, "starter": 1200}
    result = compute_tariffs(analysis, {**settings, "client_budget": 1200, "tariff_targets": exact})
    assert {key: value["target_amount"] for key, value in result.document["tariffs"].items()} == exact
    assert result.document["target_mapping"]["mode"] == "operator_exact"
    assert client_tariff_delivery_ready(result.document, exact) is True


def test_retention_diagnostic_registration_display_status_and_schema_compatibility() -> None:
    code = DiagnosticCode(RETENTION)
    item = RunDiagnostic.construct(code)
    assert item.message
    assert map_status([code]) is ResultStatus.SUCCESS_WITH_WARNINGS
    assert map_status([code], report_built=False) is ResultStatus.FAILED
    assert result_status([Diagnostic(code=RETENTION)], True) is ResultStatus.SUCCESS_WITH_WARNINGS
    assert result_status([Diagnostic(code=HORIZON)], True) is ResultStatus.REQUIRES_REVIEW
    text = russian_description(code, "retention demand 100 reduced to nature cap 7.50; G=-5 <= 0")
    assert text != UNKNOWN_DESCRIPTION
    assert is_russian_presentation(text)
    assert "удержания" in text and "текущему числу доноров клиента" in text
    assert "горизонт" not in text.lower()
    with pytest.raises(ValueError):
        RunDiagnostic.construct("UNKNOWN_RETENTION_CODE")
    assert russian_description("UNKNOWN_RETENTION_CODE", "unknown detail") == UNKNOWN_DESCRIPTION
    result = compute_tariffs(min_only_analysis(client_rd=50, competitor_rd=45, growth=1200), SETTINGS)
    schema = json.loads((ROOT / "design/schemas/tariffs.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(result.document)
    old_schema = deepcopy(schema)
    old_schema["$defs"]["diagnostic"]["properties"]["code"]["enum"].remove(RETENTION)
    assert list(Draft202012Validator(old_schema).iter_errors(result.document))
    # Tariffs 1.2.0 (2026-10-16) only adds the optional purchase_adjustments.
    assert result.document["schema_version"] == "1.2.0"
    assert result.document["target_mapping"]["delivery_authority"] is False


@pytest.mark.parametrize("gap", ["-100", "0", "100"])
def test_negative_client_rd_is_refused_instead_of_producing_negative_d(gap: str) -> None:
    with pytest.raises(TariffsInputError, match="negative") as caught:
        target_donors(
            g=Decimal(gap), t_med=Decimal("100"), t_max=Decimal("100"),
            n_requested=12, client_rd=Decimal("-100"), cap_rate=Decimal("0.15"),
        )
    assert caught.value.code == "FAILED"
    with pytest.raises(TariffsInputError, match="negative") as public:
        compute_tariffs(
            min_only_analysis(client_rd=-100, competitor_rd=-200, growth=1200), SETTINGS,
        )
    assert public.value.code == "FAILED"
    tiny = target_donors(
        g=Decimal("-5"), t_med=Decimal("100"), t_max=Decimal("100"),
        n_requested=12, client_rd=Decimal("0.01"), cap_rate=Decimal("0.15"),
    )
    assert tiny[:5] == (Decimal("0.0015"), 12, True, False, None)
    assert [item.code for item in tiny[5]] == [RETENTION]
