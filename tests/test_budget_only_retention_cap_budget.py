"""E02 Option A money/provenance regressions. All authored checks are UNEXECUTED here."""

from __future__ import annotations

import json
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator, FormatChecker

from linkscope.acceptance.automatic import automatic_checks
from linkscope.modules.tariffs import CurrencyMismatchError, compute_tariffs, min_only_analysis
from linkscope.pipeline.io import _tariffs_complete
from linkscope.pipeline.settings import parse_pipeline_settings
from linkscope.pipeline.stages import PipelineError
from linkscope.pipeline.tariff_delivery import (
    client_tariff_delivery_ready,
    operator_target_mapping_ready,
    target_input_sha256,
    tariff_document_is_valid,
)
from linkscope.tariffs.models import TariffsInputError

ROOT = Path(__file__).resolve().parents[1]
KEYS = ("starter", "standard", "growth", "scale")
SETTINGS = {"geo": "tier1", "vertical": "standard", "shares": {"submit": 1}}
UNRESOLVED: list[str] = []


def _analysis() -> dict[str, Any]:
    # Real is produced, not injected: G=-1000, T=200, nonbinding cap=600,
    # L=200/0.625=320; default tier1 submit price is 5, so Scale=1600.
    return min_only_analysis(client_rd=4000, competitor_rd=3000, growth=2400)


def _amounts(document: dict[str, Any]) -> tuple[Decimal, ...]:
    return tuple(Decimal(str(document["tariffs"][key]["target_amount"])) for key in KEYS)


@pytest.mark.parametrize(
    "budget, expected, expected_totals",
    [
        (500, (500, "736.8062997280773", "1085.7670466379627", 1600), (500, 735, 1085, 1600)),
        (650, (650, "877.6382955329128", "1184.9984273629482", 1600), (650, 875, 1180, 1600)),
        (1600, (1600, 1600, 1600, 1600), (1600, 1600, 1600, 1600)),
    ],
)
def test_public_budget_only_uses_independent_real_and_inclusive_boundaries(
    budget: int, expected: tuple[int | str, ...],
    expected_totals: tuple[int | str, ...],
) -> None:
    baseline = compute_tariffs(_analysis(), SETTINGS)
    result = compute_tariffs(_analysis(), {**SETTINGS, "client_budget": budget})
    assert baseline.D == result.D == Decimal("200")
    assert baseline.L == result.L == Decimal("320")
    assert baseline.targets.real == result.targets.real == Decimal("1600")
    assert result.volume.nature_cap_applied is False
    assert _amounts(result.document) == tuple(Decimal(value) for value in expected)
    assert tuple(Decimal(str(result.document["tariffs"][key]["total"])) for key in KEYS) == tuple(Decimal(value) for value in expected_totals)
    assert result.document["settings"]["client_budget"] == {
        "amount": budget, "currency": "USD", "period": "month",
    }
    for block in result.document["tariffs"].values():
        assert Decimal(str(block["total"])) <= Decimal(str(block["target_amount"]))
        assert block["L"] == sum(block["quantities"].values())
        assert Decimal(str(block["D_monthly"])) == Decimal(block["L"]) * result.k


@pytest.mark.parametrize("budget", ["650.00", "650.000", "650,00", Decimal("650.00")])
def test_existing_money_spellings_are_not_reinterpreted(budget: Any) -> None:
    cfg = parse_pipeline_settings({**SETTINGS, "client_budget": budget})
    assert cfg.client_budget == Decimal("650")
    assert _amounts(compute_tariffs(_analysis(), cfg.tariff_mapping()).document) == (
        Decimal("650"), Decimal("877.6382955329128"), Decimal("1184.9984273629482"), Decimal("1600"),
    )


def test_below_floor_is_early_but_above_real_belongs_to_producer() -> None:
    with pytest.raises(PipelineError, match="below geo floor 500"):
        parse_pipeline_settings({**SETTINGS, "client_budget": "499.99"})
    with pytest.raises(TariffsInputError, match="below geo floor 500") as below:
        compute_tariffs(_analysis(), {**SETTINGS, "client_budget": "499.99"})
    assert below.value.code == "FAILED"
    cfg = parse_pipeline_settings({**SETTINGS, "client_budget": "1600.01"})
    assert cfg.client_budget == Decimal("1600.01")  # No analysis exists at settings admission.
    with pytest.raises(TariffsInputError, match="above computed benchmark 1600") as above:
        compute_tariffs(_analysis(), cfg.tariff_mapping())
    assert above.value.code == "FAILED"


def test_budget_cannot_restore_uncapped_retention_real() -> None:
    analysis = min_only_analysis(client_rd=1000, competitor_rd=900, growth=2400)
    control = compute_tariffs(analysis, SETTINGS)
    assert control.D == Decimal("150")
    assert control.targets.real == Decimal("1200")
    result = compute_tariffs(analysis, {**SETTINGS, "client_budget": 1200})
    assert _amounts(result.document) == (Decimal("1200"),) * 4
    assert result.volume.nature_cap_applied is True
    assert "RETENTION_CAP_APPLIED" in {item.code for item in result.diagnostics}
    assert "HORIZON_UNREACHABLE" not in {item.code for item in result.diagnostics}
    cfg = parse_pipeline_settings({**SETTINGS, "client_budget": 1250})
    with pytest.raises(TariffsInputError, match="above computed benchmark 1200"):
        compute_tariffs(analysis, cfg.tariff_mapping())


@pytest.mark.parametrize(
    "amount",
    [None, True, False, 0, -1, "", "garbage", "NaN", "Infinity", "-Infinity",
     float("nan"), float("inf"), "650.001", "1e999999999"],
)
def test_budget_only_invalid_amounts_keep_shared_typed_contract(amount: Any) -> None:
    settings = {
        **SETTINGS, "client_budget": {"amount": amount, "currency": "USD", "period": "month"},
    }
    with pytest.raises(PipelineError):
        parse_pipeline_settings(settings)
    with pytest.raises(TariffsInputError) as caught:
        compute_tariffs(_analysis(), settings)
    assert caught.value.code == "FAILED"


@pytest.mark.parametrize(
    "budget",
    [{}, [], {"amount": 650}, {"amount": 650, "currency": "USD", "period": "year"},
     {"amount": 650, "currency": None, "period": "month"},
     {"amount": 650, "currency": "", "period": "month"},
     {"amount": 650, "currency": "USD", "period": "month", "extra": 1}],
)
def test_budget_only_malformed_envelopes_are_not_absence(budget: Any) -> None:
    with pytest.raises(PipelineError):
        parse_pipeline_settings({**SETTINGS, "client_budget": budget})
    with pytest.raises(TariffsInputError):
        compute_tariffs(_analysis(), {**SETTINGS, "client_budget": budget})


@pytest.mark.parametrize(
    "geo, currency, floor",
    [("tier1", "USD", 500), ("tier2", "EUR", 400), ("emerging", "USD", 250)],
)
def test_budget_only_currency_and_available_geo_floor(geo: str, currency: str, floor: int) -> None:
    settings = {
        "geo": geo, "vertical": "standard",
        "client_budget": {"amount": floor, "currency": currency, "period": "month"},
    }
    cfg = parse_pipeline_settings(settings)
    result = compute_tariffs(min_only_analysis(), cfg.tariff_mapping())
    assert _amounts(result.document) == (Decimal(floor),) * 4
    assert result.document["price_list"]["currency"] == currency
    bad = {**settings, "client_budget": {"amount": floor - 1, "currency": currency, "period": "month"}}
    with pytest.raises(PipelineError, match="below geo floor"):
        parse_pipeline_settings(bad)
    wrong = "EUR" if currency == "USD" else "USD"
    mismatch = {**settings, "client_budget": {"amount": floor, "currency": wrong, "period": "month"}}
    with pytest.raises(PipelineError, match="no FX conversion"):
        parse_pipeline_settings(mismatch)
    with pytest.raises(CurrencyMismatchError):
        compute_tariffs(min_only_analysis(), mismatch)


def test_absent_budget_and_explicit_targets_preserve_values_and_hashes() -> None:
    baseline = compute_tariffs(_analysis(), SETTINGS)
    absent = compute_tariffs(_analysis(), {**SETTINGS, "client_budget": None})
    assert _amounts(baseline.document) == _amounts(absent.document) == (
        Decimal("500"), Decimal("736.8062997280773"), Decimal("1085.7670466379627"), Decimal("1600"),
    )
    assert baseline.document["target_mapping"] == absent.document["target_mapping"]
    exact = {"starter": 650, "standard": 875, "growth": 1180, "scale": 1600}
    with_budget = compute_tariffs(_analysis(), {**SETTINGS, "client_budget": 650, "tariff_targets": exact})
    without_budget = compute_tariffs(_analysis(), {**SETTINGS, "tariff_targets": exact})
    assert _amounts(with_budget.document) == _amounts(without_budget.document) == tuple(Decimal(exact[key]) for key in KEYS)
    assert with_budget.document["target_mapping"] == without_budget.document["target_mapping"]
    assert with_budget.document["target_mapping"]["target_input_sha256"] == target_input_sha256(exact)
    assert operator_target_mapping_ready(with_budget.document, exact) is True
    assert client_tariff_delivery_ready(with_budget.document, exact) is True
    for changed in ({**exact, "minimum": 651}, {**exact, "basic": 649}):
        with pytest.raises(TariffsInputError):
            compute_tariffs(_analysis(), {**SETTINGS, "client_budget": 650, "tariff_targets": changed})
    assert exact == {"starter": 650, "standard": 875, "growth": 1180, "scale": 1600}


def test_budget_document_is_schema_valid_but_acceptance_and_delivery_remain_held(tmp_path: Path) -> None:
    document = compute_tariffs(_analysis(), {**SETTINGS, "client_budget": 650}).document
    schema = json.loads((ROOT / "design/schemas/tariffs.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(document)
    assert document["target_mapping"] == {
        "mode": "competitor_proposal", "complete": False, "target_input_sha256": None,
        "delivery_authority": False, "unresolved_decisions": UNRESOLVED,
    }
    assert tariff_document_is_valid(document) is True
    assert _tariffs_complete(document) is False
    assert operator_target_mapping_ready(document, None) is False
    assert client_tariff_delivery_ready(document, None) is False
    (tmp_path / "tariffs.json").write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    checks = {item["id"]: item for item in automatic_checks(tmp_path, {"tariffs": document})}
    assert checks["stage:tariffs:valid"]["status"] == "FAIL"
    assert checks["stage:tariffs:valid"]["blocking"] is True
    assert checks["delivery:tariff-target-mapping"]["status"] == "UNAPPROVED"
    assert checks["delivery:tariff-authority"]["status"] == "UNAPPROVED"
    for field in ("complete", "delivery_authority"):
        forged = deepcopy(document)
        forged["target_mapping"][field] = True
        assert list(Draft202012Validator(schema).iter_errors(forged))
        assert tariff_document_is_valid(forged) is False
        assert _tariffs_complete(forged) is False
        assert client_tariff_delivery_ready(forged, None) is False
