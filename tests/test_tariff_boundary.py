from __future__ import annotations

import inspect
import json
from decimal import Decimal
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker

from linkscope.modules.tariffs import (
    CurrencyMismatchError,
    Geo,
    TariffSettings,
    TariffsInputError,
    Vertical,
    compute_tariffs,
    min_only_analysis,
)
from linkscope.pipeline.io import matches_stage_identity
from linkscope.pipeline.manifest import build_run_manifest
from linkscope.pipeline import delivery
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.settings import PipelineSettings, parse_pipeline_settings
from linkscope.pipeline.stages import PipelineError
from linkscope.pipeline.status import ResultStatus
from linkscope.pipeline.tariff_delivery import (
    client_tariff_delivery_ready,
    load_tariff_delivery_readiness,
    operator_target_mapping_ready,
    target_input_sha256,
)
from linkscope.sources.fixture import FixtureSource
from linkscope.tariffs.support import MAX_SAFE_MONEY

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "design" / "schemas" / "tariffs.schema.json"
CLIENT = "client.example"
COMPETITORS = ["rival-a.example", "rival-b.example", "rival-c.example"]
EXACT = {"starter": 500, "standard": 550, "growth": 600, "scale": 638.5}


def _launch(**overrides: object) -> dict[str, object]:
    settings: dict[str, object] = {
        "geo": "tier1",
        "vertical": "standard",
        "currency": "USD",
        "country_code": "US",
        "backlink_sample_limit": 100,
        "top_pages_limit": 25,
        "organic_keywords_limit": 25,
    }
    settings.update(overrides)
    return settings


def test_public_compute_tariffs_signature_is_stable() -> None:
    assert tuple(inspect.signature(compute_tariffs).parameters) == (
        "analysis",
        "settings",
        "run_id",
        "produced_at",
        "k",
        "shares",
        # Additive keyword-only switch (owner decision 2026-10-16); default True.
        "article_query_available",
    )


@pytest.mark.parametrize(
    "targets",
    [
        {"minimum": 500, "basic": 550, "maximum": 600},
        {"minimum": 500, "basic": 550, "maximum": 600, "real": 650},
        {"starter": 500, "standard": 550, "growth": 600, "scale": 650, "x": 1},
        {"starter": 500, "standard": 499, "growth": 600, "scale": 650},
        {"starter": True, "standard": 550, "growth": 600, "scale": 650},
        {"starter": 500, "standard": 550, "growth": 600, "scale": float("inf")},
    ],
)
def test_exact_targets_are_all_or_nothing_strict_and_monotone(targets: object) -> None:
    with pytest.raises(TariffsInputError):
        compute_tariffs(
            min_only_analysis(),
            {"geo": "tier1", "vertical": "standard", "tariff_targets": targets},
        )
    with pytest.raises(PipelineError):
        parse_pipeline_settings(_launch(tariff_targets=targets))


@pytest.mark.parametrize("amount", [True, 0, -1, float("inf"), float("nan"), ""])
def test_invalid_budget_is_typed_for_mapping_and_dataclass(amount: object) -> None:
    with pytest.raises(TariffsInputError):
        compute_tariffs(
            min_only_analysis(),
            {"geo": "tier1", "vertical": "standard", "client_budget": amount},
        )
    with pytest.raises(TariffsInputError):
        compute_tariffs(
            min_only_analysis(),
            TariffSettings(
                geo=Geo.TIER1,
                vertical=Vertical.STANDARD,
                client_budget=amount,  # type: ignore[arg-type]
            ),
        )


def test_budget_currency_period_and_minimum_anchor_round_trip() -> None:
    settings = {
        "geo": "tier1",
        "vertical": "standard",
        "client_budget": {"amount": 500, "currency": "USD", "period": "month"},
        "tariff_targets": EXACT,
    }
    result = compute_tariffs(min_only_analysis(), settings)
    assert result.targets.minimal == Decimal("500")
    assert result.document["settings"]["client_budget"] == {
        "amount": 500,
        "currency": "USD",
        "period": "month",
    }
    assert result.document["target_mapping"] == {
        "mode": "operator_exact",
        "complete": True,
        "target_input_sha256": target_input_sha256(EXACT),
        "delivery_authority": True,
        "unresolved_decisions": [],
    }
    assert {
        key: block["target_amount"]
        for key, block in result.document["tariffs"].items()
    } == EXACT
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(
        result.document
    )
    missing_provenance = dict(result.document)
    missing_provenance.pop("target_mapping")
    errors = list(
        Draft202012Validator(
            schema, format_checker=FormatChecker()
        ).iter_errors(missing_provenance)
    )
    assert any("target_mapping" in error.message for error in errors)
    empty_quantities = json.loads(json.dumps(result.document))
    for block in empty_quantities["tariffs"].values():
        block["quantities"] = {}
    assert not matches_stage_identity(empty_quantities, "tariffs")
    for path, bad in (
        (("volume", "D"), float("nan")),
        (("price_list", "unit_prices", "crowd"), float("inf")),
    ):
        nonfinite = json.loads(json.dumps(result.document))
        cursor = nonfinite
        for key in path[:-1]:
            cursor = cursor[key]
        cursor[path[-1]] = bad
        assert not matches_stage_identity(nonfinite, "tariffs")
        assert not operator_target_mapping_ready(nonfinite, EXACT)
    for invalid_ids in (
        ["OPEN-1"],
        ["DECISION-99"],
        ["B-40"],
    ):
        tampered = json.loads(json.dumps(result.document))
        tampered["target_mapping"]["unresolved_decisions"] = invalid_ids
        assert not matches_stage_identity(tampered, "tariffs")
        assert not operator_target_mapping_ready(tampered, EXACT)


def test_budget_only_proposal_and_exact_conflicts_never_clamp() -> None:
    result = compute_tariffs(
        min_only_analysis(),
        {"geo": "tier1", "vertical": "standard", "client_budget": 500},
    )
    assert result.targets.minimal == result.targets.real == Decimal("500")
    assert result.document["target_mapping"]["mode"] == "competitor_proposal"
    assert result.document["target_mapping"]["complete"] is False
    assert result.document["target_mapping"]["target_input_sha256"] is None

    with pytest.raises(TariffsInputError, match="must equal"):
        compute_tariffs(
            min_only_analysis(),
            {
                "geo": "tier1",
                "vertical": "standard",
                "client_budget": 500,
                "tariff_targets": {
                    "starter": 501, "standard": 550, "growth": 600, "scale": 650,
                },
            },
        )
    with pytest.raises(TariffsInputError, match="below geo floor"):
        compute_tariffs(
            min_only_analysis(),
            {
                "geo": "tier1",
                "vertical": "standard",
                "client_budget": 100,
                "tariff_targets": {
                    "starter": 100, "standard": 200, "growth": 300, "scale": 400,
                },
            },
        )
    with pytest.raises(TariffsInputError, match="above computed benchmark"):
        compute_tariffs(
            min_only_analysis(),
            {
                "geo": "tier1",
                "vertical": "standard",
                "client_budget": 600,
                "tariff_targets": {
                    "starter": 600, "standard": 700, "growth": 800, "scale": 900,
                },
            },
        )


def test_period_and_currency_fail_typed_in_both_settings_forms() -> None:
    with pytest.raises(TariffsInputError, match="period"):
        compute_tariffs(
            min_only_analysis(),
            {
                "geo": "tier1",
                "vertical": "standard",
                "client_budget": {"amount": 500, "currency": "USD", "period": "year"},
                "tariff_targets": EXACT,
            },
        )
    with pytest.raises(TariffsInputError, match="period"):
        compute_tariffs(
            min_only_analysis(),
            TariffSettings(
                geo=Geo.TIER1,
                vertical=Vertical.STANDARD,
                client_budget=Decimal("500"),
                client_budget_currency="USD",
                client_budget_period="year",
                tariff_targets=EXACT,
            ),
        )
    with pytest.raises(CurrencyMismatchError):
        compute_tariffs(
            min_only_analysis(),
            {
                "geo": "tier1",
                "vertical": "standard",
                "client_budget": {"amount": 500, "currency": "EUR", "period": "month"},
                "tariff_targets": EXACT,
            },
        )


def test_targets_live_only_in_tariff_mapping_and_manifest_tariff_descriptor() -> None:
    cfg = parse_pipeline_settings(_launch(tariff_targets=EXACT))
    assert "tariff_targets" not in cfg.collect_mapping()
    assert cfg.tariff_mapping()["tariff_targets"] == EXACT
    manifest = build_run_manifest(
        domain=CLIENT,
        competitors=COMPETITORS,
        source=FixtureSource(),
        settings=cfg,
        page_checks=None,
        reference_mode=False,
        run_id="tariff-boundary",
    )
    settings_descriptor = manifest["input"]["settings"]
    assert "tariff_targets" not in settings_descriptor["collect"]
    assert settings_descriptor["tariff"]["tariff_targets"] == {
        key: str(value) for key, value in cfg.tariff_targets.items()
    }


def test_target_change_changes_manifest_identity() -> None:
    first = parse_pipeline_settings(_launch(tariff_targets=EXACT))
    changed = parse_pipeline_settings(
        _launch(tariff_targets={**EXACT, "standard": 551})
    )
    common = dict(
        domain=CLIENT,
        competitors=COMPETITORS,
        source=FixtureSource(),
        page_checks=None,
        reference_mode=False,
        run_id="tariff-boundary",
    )
    assert build_run_manifest(settings=first, **common)["fingerprint"] != build_run_manifest(
        settings=changed, **common
    )["fingerprint"]


def test_below_floor_budget_only_pipeline_fails_before_downstream_artifacts(tmp_path: Path) -> None:
    class BombSource:
        calls = 0

        def domain_rating(self, *_args: object, **_kwargs: object) -> object:
            self.calls += 1
            raise AssertionError("source called before SA-06 preflight")

    source = BombSource()
    result = run_pipeline(
        CLIENT,
        COMPETITORS,
        _launch(client_budget={"amount": 499.99, "currency": "USD", "period": "month"}),
        outdir=tmp_path,
        source=source,
    )
    assert result.status is ResultStatus.FAILED
    assert source.calls == 0
    assert "below geo floor" in str(result.error)
    assert not (tmp_path / "raw.json").exists()
    assert not (tmp_path / "tariffs.json").exists()
    assert not (tmp_path / "forecast.json").exists()
    assert not (tmp_path / "plan.json").exists()
    assert not (tmp_path / "report.xlsx").exists()


@pytest.mark.parametrize(
    "overrides, message",
    [
        (
            {
                "client_budget": {
                    "amount": 500,
                    "currency": "EUR",
                    "period": "month",
                },
                "tariff_targets": EXACT,
            },
            "currency",
        ),
        (
            {
                "client_budget": {
                    "amount": 500,
                    "currency": "USD",
                    "period": "month",
                },
                "tariff_targets": {**EXACT, "starter": 501},
            },
            "must equal",
        ),
    ],
)
def test_known_invalid_budget_inputs_fail_before_injected_source(
    tmp_path: Path, overrides: dict[str, object], message: str
) -> None:
    class BombSource:
        calls = 0

        def domain_rating(self, *_args: object, **_kwargs: object) -> object:
            self.calls += 1
            raise AssertionError("source called before SA-06 preflight")

    source = BombSource()
    result = run_pipeline(
        CLIENT,
        COMPETITORS,
        _launch(**overrides),
        outdir=tmp_path,
        source=source,
    )
    assert result.status is ResultStatus.FAILED
    assert message in str(result.error)
    assert source.calls == 0
    assert not (tmp_path / "raw.json").exists()


@pytest.mark.parametrize(
    "budget, expected",
    [
        ({"amount": None, "currency": "USD", "period": "month"}, "amount"),
        ({"amount": 500, "currency": "", "period": "month"}, "currency"),
    ],
)
def test_null_or_blank_budget_fields_are_not_treated_as_absent(
    budget: dict[str, object], expected: str
) -> None:
    with pytest.raises(PipelineError, match=expected):
        parse_pipeline_settings(_launch(client_budget=budget, tariff_targets=EXACT))
    with pytest.raises(TariffsInputError):
        compute_tariffs(
            min_only_analysis(),
            {
                "geo": "tier1",
                "vertical": "standard",
                "client_budget": budget,
                "tariff_targets": EXACT,
            },
        )


def test_excess_money_precision_fails_typed_before_source(tmp_path: Path) -> None:
    budget = Decimal("500.123456789123456789")
    targets = {
        "starter": budget, "standard": Decimal("550"), "growth": Decimal("600"), "scale": Decimal("638.5"),
    }
    settings = _launch(
        client_budget={
            "amount": str(budget),
            "currency": "USD",
            "period": "month",
        },
        tariff_targets=targets,
    )
    with pytest.raises(PipelineError, match="at most 2 decimal places"):
        parse_pipeline_settings(settings)
    with pytest.raises(TariffsInputError, match="at most 2 decimal places"):
        compute_tariffs(
            min_only_analysis(client_rd=1000, competitor_rd=3000, growth=240),
            settings,
        )

    class BombSource:
        calls = 0

        def domain_rating(self, *_args: object, **_kwargs: object) -> object:
            self.calls += 1
            raise AssertionError("source called before money precision gate")

    source = BombSource()
    result = run_pipeline(
        CLIENT,
        COMPETITORS,
        settings,
        outdir=tmp_path,
        source=source,
    )
    assert result.status is ResultStatus.FAILED
    assert source.calls == 0
    assert not (tmp_path / "raw.json").exists()


def test_huge_exponent_money_fails_typed_before_source(tmp_path: Path) -> None:
    huge = "1e999999999"
    settings = _launch(
        client_budget={"amount": huge, "currency": "USD", "period": "month"},
        tariff_targets={
            "starter": huge, "standard": huge, "growth": huge, "scale": huge,
        },
    )
    with pytest.raises(PipelineError, match="supported monetary range"):
        parse_pipeline_settings(settings)
    with pytest.raises(TariffsInputError, match="supported monetary range"):
        compute_tariffs(min_only_analysis(), settings)
    with pytest.raises(TariffsInputError, match="supported monetary range"):
        compute_tariffs(
            min_only_analysis(),
            TariffSettings(
                geo=Geo.TIER1,
                vertical=Vertical.STANDARD,
                client_budget=Decimal(huge),
                client_budget_currency="USD",
                tariff_targets={key: Decimal(huge) for key in EXACT},
            ),
        )

    class BombSource:
        calls = 0

        def domain_rating(self, *_args: object, **_kwargs: object) -> object:
            self.calls += 1
            raise AssertionError("source called before huge-money gate")

    source = BombSource()
    result = run_pipeline(
        CLIENT,
        COMPETITORS,
        settings,
        outdir=tmp_path,
        source=source,
    )
    assert result.status is ResultStatus.FAILED
    assert "supported monetary range" in str(result.error)
    assert source.calls == 0
    assert not (tmp_path / "raw.json").exists()


def test_max_safe_money_round_trips_through_produced_target_amounts() -> None:
    targets = {key: MAX_SAFE_MONEY for key in EXACT}
    result = compute_tariffs(
        min_only_analysis(),
        {"geo": "tier1", "vertical": "standard", "tariff_targets": targets},
    )
    assert operator_target_mapping_ready(result.document, targets) is True
    assert {
        Decimal(str(block["target_amount"]))
        for block in result.document["tariffs"].values()
    } == {MAX_SAFE_MONEY}


@pytest.mark.parametrize("reserved", ["tariff_targets", "geo", "client_budget", "competitors"])
def test_pipeline_extra_cannot_override_or_leak_reserved_settings(
    tmp_path: Path, reserved: str
) -> None:
    injected = {reserved: EXACT if reserved == "tariff_targets" else "override"}
    settings = PipelineSettings(
        geo="tier1",
        vertical="standard",
        currency="USD",
        country_code="US",
        backlink_sample_limit=100,
        top_pages_limit=25,
        organic_keywords_limit=25,
        tariff_targets=EXACT,
        extra=injected,
    )
    with pytest.raises(PipelineError, match="extra cannot override reserved"):
        parse_pipeline_settings(settings)
    with pytest.raises(PipelineError, match="extra cannot override reserved"):
        settings.collect_mapping()

    class BombSource:
        calls = 0

        def domain_rating(self, *_args: object, **_kwargs: object) -> object:
            self.calls += 1
            raise AssertionError("source called before reserved-extra gate")

    source = BombSource()
    result = run_pipeline(
        CLIENT,
        COMPETITORS,
        settings,
        outdir=tmp_path,
        source=source,
    )
    assert result.status is ResultStatus.FAILED
    assert source.calls == 0
    assert not (tmp_path / "raw.json").exists()


def test_durable_tariff_gate_survives_global_p0_toggle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = run_pipeline(
        CLIENT,
        COMPETITORS,
        _launch(tariff_targets=EXACT),
        outdir=tmp_path,
        source=FixtureSource(),
    )
    assert result.provisional_report_path is not None
    tariffs = json.loads((tmp_path / "tariffs.json").read_text(encoding="utf-8"))
    assert operator_target_mapping_ready(tariffs, EXACT) is True
    assert client_tariff_delivery_ready(tariffs, EXACT) is True
    assert load_tariff_delivery_readiness(result.provisional_report_path) is True

    monkeypatch.setattr(delivery, "load_page_check_readiness", lambda _path: True)
    disposition = delivery.evaluate_artifact_disposition(
        status=ResultStatus.SUCCESS,
        requested_level="offline_handoff",
        source_provenance="named",
        workbook_path=result.provisional_report_path,
        workbook_available=True,
    )
    assert disposition.report_path is None
    assert disposition.withheld_reasons == ("SOURCE_ALIGNMENT_INCOMPLETE",)


def test_relabelled_proposal_cannot_resume_against_no_target_manifest(
    tmp_path: Path,
) -> None:
    settings = _launch()
    first = run_pipeline(
        CLIENT,
        COMPETITORS,
        settings,
        outdir=tmp_path,
        source=FixtureSource(),
        stop_after="tariffs",
    )
    assert first.status is not ResultStatus.FAILED
    path = tmp_path / "tariffs.json"
    proposal = json.loads(path.read_text(encoding="utf-8"))
    assert proposal["target_mapping"]["mode"] == "competitor_proposal"
    proposal["target_mapping"] = {
        "mode": "operator_exact",
        "complete": True,
        "target_input_sha256": "0" * 64,
        "delivery_authority": True,
        "unresolved_decisions": [],
    }
    path.write_text(json.dumps(proposal, ensure_ascii=False), encoding="utf-8")
    assert matches_stage_identity(proposal, "tariffs") is True

    second = run_pipeline(
        CLIENT,
        COMPETITORS,
        settings,
        outdir=tmp_path,
        source=FixtureSource(),
        stop_after="tariffs",
    )
    assert "tariffs" in second.ran
    rebuilt = json.loads(path.read_text(encoding="utf-8"))
    assert rebuilt["target_mapping"]["mode"] == "competitor_proposal"
    assert rebuilt["target_mapping"]["complete"] is False


def test_pipeline_exact_targets_do_not_leak_into_raw_and_remain_withheld(tmp_path: Path) -> None:
    result = run_pipeline(
        CLIENT,
        COMPETITORS,
        _launch(
            client_budget={"amount": 500, "currency": "USD", "period": "month"},
            tariff_targets=EXACT,
        ),
        outdir=tmp_path,
        source=FixtureSource(),
    )
    assert result.status is not ResultStatus.FAILED
    raw = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    tariffs = json.loads((tmp_path / "tariffs.json").read_text(encoding="utf-8"))
    assert "tariff_targets" not in raw["settings"]
    assert raw["settings"]["client_budget"] == {
        "amount": 500.0,
        "currency": "USD",
        "period": "month",
    }
    assert matches_stage_identity(tariffs, "tariffs")
    assert tariffs["target_mapping"]["delivery_authority"] is True
    assert result.provisional_report_path is not None
    assert result.report_path is None


def test_malformed_cached_target_mapping_is_recomputed_not_resumed(tmp_path: Path) -> None:
    settings = _launch(tariff_targets=EXACT)
    first = run_pipeline(
        CLIENT,
        COMPETITORS,
        settings,
        outdir=tmp_path,
        source=FixtureSource(),
        stop_after="tariffs",
    )
    assert first.status is not ResultStatus.FAILED
    payload = json.loads((tmp_path / "tariffs.json").read_text(encoding="utf-8"))
    payload.pop("target_mapping")
    (tmp_path / "tariffs.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )

    second = run_pipeline(
        CLIENT,
        COMPETITORS,
        settings,
        outdir=tmp_path,
        source=FixtureSource(),
        stop_after="tariffs",
    )
    assert second.status is not ResultStatus.FAILED
    assert "tariffs" in second.ran
    rebuilt = json.loads((tmp_path / "tariffs.json").read_text(encoding="utf-8"))
    assert rebuilt["target_mapping"]["mode"] == "operator_exact"


def test_decreasing_exact_targets_fail_even_when_monotonicity_is_off() -> None:
    with pytest.raises(TariffsInputError, match="non-decreasing"):
        compute_tariffs(
            min_only_analysis(),
            {
                "geo": "tier1",
                "vertical": "standard",
                "monotonicity": False,
                "tariff_targets": {
                    "starter": 500, "standard": 700, "growth": 600, "scale": 800,
                },
            },
        )


@pytest.mark.parametrize(
    "mapping",
    [
        None,
        {},
        {"mode": "competitor_proposal", "complete": False, "delivery_authority": False, "unresolved_decisions": ["OPEN-1"]},
        {"mode": "operator_exact", "complete": True, "delivery_authority": True, "unresolved_decisions": ["OPEN-2"]},
        {"mode": "operator_exact", "complete": True, "delivery_authority": False, "unresolved_decisions": []},
    ],
)
def test_legacy_or_malformed_tariffs_cannot_resume(mapping: object) -> None:
    payload: dict[str, object] = {
        "schema_version": "1.1.0",
        "tariffs": {
            key: {"quantities": {}}
            for key in ("starter", "standard", "growth", "scale")
        },
    }
    if mapping is not None:
        payload["target_mapping"] = mapping
    assert not matches_stage_identity(payload, "tariffs")


def test_skeletal_tariffs_with_truthy_provenance_cannot_resume() -> None:
    payload = {
        "schema_version": "1.1.0",
        "run_id": "skeletal",
        "produced_at": "2026-08-24T00:00:00Z",
        "settings": {"currency": "USD"},
        "volume": {"D": 1, "k": 0.625, "L": 2, "N": 12, "G": 3},
        "price_list": {"currency": "USD"},
        "target_mapping": {
            "mode": "operator_exact",
            "complete": True,
            "target_input_sha256": "0" * 64,
            "delivery_authority": True,
            "unresolved_decisions": [],
        },
        "tariffs": {
            key: {"target_amount": amount, "quantities": {}}
            for key, amount in zip(
                ("starter", "standard", "growth", "scale"),
                (500, 600, 700, 800),
                strict=True,
            )
        },
    }
    assert not matches_stage_identity(payload, "tariffs")


def test_public_settings_positional_order_is_preserved() -> None:
    settings = TariffSettings(
        Geo.TIER1,
        Vertical.STANDARD,
        Decimal("0.625"),
        None,
        True,
        None,
        None,
        "USD",
    )
    assert settings.currency == "USD"
    assert settings.client_budget_period == "month"
    result = compute_tariffs(min_only_analysis(), settings)
    assert result.document["settings"]["currency"] == "USD"
