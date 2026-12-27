"""Owner-authorized forecast visibility; runnable without a full test toolchain.

Run with ``python -m unittest tests.test_forecast_visibility_repair -v``.
Pytest discovers the same cases. Schema/readiness cases require jsonschema and
report explicit skips when it is absent; arithmetic and workbook checks still run.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import unittest
from copy import deepcopy
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

from linkscope.forecast.constants import HORIZON, SCENARIO_IDS, SCENARIO_WEIGHTS, TARIFF_IDS
from linkscope.forecast.engine import _evaluate_potential, run_forecast
from linkscope.forecast.diagnostics import document_scenario_order_diagnostics
from linkscope.forecast.models import ForecastSettings
from linkscope.forecast.policy import (
    document_display_policy_is_intact,
    document_uses_pipeline_curve_defaults,
)
from linkscope.pipeline.status import DiagnosticCode, ResultStatus
from linkscope.reporting.delivery import _potential_only_text, render_forecast, render_forecast_links
from linkscope.reporting.errors import ReportError

try:
    from linkscope.pipeline.forecast_delivery import (
        client_forecast_delivery_ready,
        forecast_document_is_valid,
    )
except ModuleNotFoundError as exc:
    if exc.name != "jsonschema":
        raise
    client_forecast_delivery_ready = None
    forecast_document_is_valid = None


SCHEMA_AVAILABLE = forecast_document_is_valid is not None


def _analysis(**changes):
    return {
        "run_id": "visibility",
        "forecast_inputs": {
            "client_organic_traffic": 1000.0,
            "average_competitor_organic_traffic": 20000.0,
            "age_difference_years": 0.0,
            "assortment_ratio": 1.0,
            "client_donors": 100.0,
            "average_competitor_donors": 100.0,
            **changes,
        },
    }


def _tariffs():
    return {
        "volume": {"k": 0.62},
        "tariffs": {
            "starter": {"L": 10.0}, "standard": {"L": 25.0},
            "growth": {"L": 50.0}, "scale": {"L": 40.0},
        },
    }


def _run(analysis=None, tariffs=None, **settings):
    return run_forecast(
        _analysis() if analysis is None else analysis,
        _tariffs() if tariffs is None else tariffs,
        ForecastSettings(produced_at="2026-10-06T00:00:00+00:00", **settings),
    )


def _blocks(document):
    return {"baseline": document["baseline"], **document["by_tariff"]}


def _monthly(document):
    return {
        (name, scenario): block[scenario]["monthly_organic_traffic"]
        for name, block in _blocks(document).items()
        for scenario in SCENARIO_IDS
    }


def _legacy_potential(document, version="2.0.0"):
    legacy = deepcopy(document)
    legacy["schema_version"] = version
    legacy.pop("display_policy")
    legacy["model"].pop("pessimistic_shift")
    legacy["model"].pop("very_pessimistic_shift")
    legacy["forecast_mode"] = "potential_only"
    legacy["withheld_reason"] = "Legacy engineering threshold withheld monthly arrays."
    legacy["diagnostics"] = [{"code": "FORECAST_POTENTIAL_ONLY"}]
    for block in _blocks(legacy).values():
        for scenario in block.values():
            scenario.pop("monthly_organic_traffic")
    return legacy


class ForecastVisibilityRepairTests(unittest.TestCase):
    def test_high_potential_keeps_all_twenty_thirteen_value_series(self):
        result = _run()
        document = result.document
        assert document is not None
        assert result.status is ResultStatus.SUCCESS_WITH_WARNINGS
        assert result.forecast_mode == document["forecast_mode"] == "full"
        assert document["schema_version"] == "3.0.0"
        assert document["withheld_reason"] is None
        assert {key: value for key, value in document["display_policy"].items()
                if key != "intermediate_achievable_traffic"} == {
            "id": "finite_monthly_series_v1",
            "potential_threshold": 3.0,
            "high_potential": True,
        }
        assert "FORECAST_HIGH_POTENTIAL" in result.diagnostic_codes()
        assert "FORECAST_POTENTIAL_ONLY" not in result.diagnostic_codes()
        assert document["scenario_weights"] == SCENARIO_WEIGHTS == {
            "very_pessimistic": 0.05, "pessimistic": 0.20,
            "realistic": 0.55, "optimistic": 0.20,
        }
        monthly = _monthly(document)
        assert len(monthly) == 20
        for values in monthly.values():
            assert len(values) == HORIZON == 13
            assert values[0] == 1000.0
            assert all(math.isfinite(value) and value >= 0 for value in values)

    def test_threshold_changes_warning_only_not_any_model_number(self):
        warning = _run(potential_threshold=3.0).document
        no_warning = _run(potential_threshold=100.0).document
        assert warning is not None and no_warning is not None
        assert warning["display_policy"]["high_potential"] is True
        assert no_warning["display_policy"]["high_potential"] is False
        assert _monthly(warning) == _monthly(no_warning)
        for key in ("model", "potential_ratio", "achievable_organic_traffic", "baseline", "by_tariff"):
            assert warning[key] == no_warning[key]

    def test_warning_threshold_remains_strict(self):
        for maximum, expected in (
            (math.nextafter(300.0, -math.inf), False),
            (300.0, False),
            (math.nextafter(300.0, math.inf), True),
        ):
            with self.subTest(maximum=maximum):
                ratio, high, diagnostic = _evaluate_potential(100.0, 250.0, maximum, 3.0)
                assert ratio == 2.5
                assert high is expected
                assert (diagnostic is not None) is expected
                if diagnostic is not None:
                    assert diagnostic.code is DiagnosticCode.FORECAST_HIGH_POTENTIAL
                    assert "3 превышает порог 3" not in diagnostic.detail
                    assert "не выводится" not in diagnostic.detail

    def test_numeric_reference_digests_are_unchanged(self):
        # Captured from exact branch base 22008bd4e916 before source edits,
        # with threshold=100 solely to expose the old producer's arrays.
        # This projection contains all numbers, model coefficients and series;
        # only version/display-policy/diagnostic metadata is excluded.
        cases = (
            (8000.0, 16000.0, "5257581a1dae3487be67f88efd658d3e26cdffbf87a0a84ecdb47536e5630524"),
            (1000.0, 20000.0, "936e4869f54da584c1b862c08b853f6077554514a773ddebff8889897894b610"),
        )
        for current, mean, expected in cases:
            with self.subTest(current=current, mean=mean):
                document = _run(_analysis(
                    client_organic_traffic=current,
                    average_competitor_organic_traffic=mean,
                    client_donors=500.0,
                    average_competitor_donors=500.0,
                )).document
                assert document is not None
                data = {key: document[key] for key in (
                    "current_organic_traffic", "achievable_organic_traffic", "potential_ratio",
                    "model", "scenario_weights", "baseline", "by_tariff",
                )}
                # These v3 audit fields persist already-configured shifts;
                # neither was present in the base document's model snapshot.
                data["model"] = {key: value for key, value in data["model"].items()
                                 if key not in {"pessimistic_shift", "very_pessimistic_shift"}}
                encoded = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
                assert hashlib.sha256(encoded).hexdigest() == expected

    def test_actual_tariff_l_and_d_association_matches_independent_recurrence(self):
        document = _run().document
        assert document is not None
        base = (0, 0, .003, .007, .02, .04, .12, .18, .27, .18, .12, .03, .03)
        curves = {
            "very_pessimistic": (0, 0, 0) + base[:-3],
            "pessimistic": (0, 0) + base[:-2],
            "realistic": base,
            "optimistic": tuple(value * 1.5 for value in base),
        }
        links = {"baseline": 0.0, "starter": 10.0, "standard": 25.0, "growth": 50.0, "scale": 40.0}
        for name, count in links.items():
            for scenario, coefficients in curves.items():
                expected = [1000.0]
                for month in range(1, 13):
                    donors = 100.0 + month * count * 0.62
                    potential = (
                        20000.0 * (0.7 / math.log(2.0)) * (math.log(3.0) * 0.9)
                        * (math.log(donors / 100.0 + 2.0) * 0.9)
                    )
                    achievable = potential if 1000.0 < potential else 1300.0
                    expected.append(
                        achievable * coefficients[month] + expected[-1]
                        - 1000.0 * coefficients[month]
                    )
                for actual, target in zip(_monthly(document)[name, scenario], expected):
                    assert math.isclose(actual, target, rel_tol=1e-14)
        direct_d = {"tariffs": {
            name: {"D_monthly": count * .62}
            for name, count in links.items() if name != "baseline"
        }}
        other = _run(tariffs=direct_d).document
        assert other is not None
        assert _monthly(document) == _monthly(other)

    def test_base_potential_ratio_is_not_a_displayed_scenario_maximum(self):
        document = _run().document
        assert document is not None
        base_ratio = document["achievable_organic_traffic"] / document["current_organic_traffic"]
        assert document["potential_ratio"] == base_ratio
        maximum = max(max(values) for values in _monthly(document).values())
        assert maximum / document["current_organic_traffic"] > base_ratio

    def test_complete_intermediate_trace_binds_later_warning_trigger(self):
        tariffs = {"volume": {"k": .625}, "tariffs": {
            name: {"L": 10000.0} for name in TARIFF_IDS
        }}
        document = _run(_analysis(
            average_competitor_organic_traffic=2000.0,
            client_donors=1.0,
            average_competitor_donors=1000.0,
        ), tariffs).document
        assert document is not None
        assert document["potential_ratio"] < 3
        trace = document["display_policy"]["intermediate_achievable_traffic"]
        assert set(trace) == {"baseline", *TARIFF_IDS}
        assert all(len(row) == 13 for row in trace.values())
        assert max(max(row) for row in trace.values()) / 1000 > 3
        assert document_display_policy_is_intact(document)

        corrupted = deepcopy(document)
        corrupted["display_policy"]["high_potential"] = False
        corrupted["diagnostics"] = [item for item in corrupted["diagnostics"]
                                    if item["code"] != "FORECAST_HIGH_POTENTIAL"]
        assert not document_display_policy_is_intact(corrupted)
        with self.assertRaises(ReportError):
            render_forecast(Workbook(), corrupted)

    def test_policy_rejects_false_positive_and_incomplete_trace(self):
        document = _run(potential_threshold=100).document
        assert document is not None
        assert document_display_policy_is_intact(document)
        for corruption in ("false_positive", "missing_block", "missing_month", "base", "interior", "final"):
            with self.subTest(corruption=corruption):
                changed = deepcopy(document)
                policy = changed["display_policy"]
                trace = policy["intermediate_achievable_traffic"]
                if corruption == "false_positive":
                    policy["high_potential"] = True
                    changed["diagnostics"].append({"code": "FORECAST_HIGH_POTENTIAL"})
                elif corruption == "missing_block":
                    trace.pop("growth")
                elif corruption == "missing_month":
                    trace["growth"].pop()
                elif corruption == "base":
                    trace["growth"][0] += 1
                elif corruption == "interior":
                    trace["growth"][6] += 1
                else:
                    trace["growth"][-1] += 1
                assert not document_display_policy_is_intact(changed)

    def test_v3_flat_scenario_order_is_durable_and_reconstructed(self):
        result = _run(_analysis(average_competitor_organic_traffic=1.0), {},
                      overshoot_multiplier=1.0)
        document = result.document
        assert document is not None
        assert document_display_policy_is_intact(document)
        assert all(values == [1000.0] * 13 for values in _monthly(document).values())
        engine = [item.as_dict() for item in result.diagnostics
                  if item.code is DiagnosticCode.FORECAST_SCENARIO_ORDER_BROKEN]
        assert len(engine) == 10
        assert [item for item in document["diagnostics"]
                if item["code"] == "FORECAST_SCENARIO_ORDER_BROKEN"] == engine
        assert [item.as_dict() for item in document_scenario_order_diagnostics(document)] == engine
        stripped = deepcopy(document)
        stripped["diagnostics"] = []
        assert [item.as_dict() for item in document_scenario_order_diagnostics(stripped)] == engine

    def test_visible_inversion_survives_tampered_curve_start_metadata(self):
        document = _run(potential_threshold=100).document
        assert document is not None
        block = document["by_tariff"]["scale"]
        block["pessimistic"]["monthly_organic_traffic"][12] = (
            block["realistic"]["monthly_organic_traffic"][12] + 1
        )
        document["diagnostics"] = []
        assert document_scenario_order_diagnostics(document)
        assert not document_display_policy_is_intact(document)
        document["model"]["s_curve"] = [0] * 13
        assert not document_display_policy_is_intact(document)
        assert any(
            item.code is DiagnosticCode.FORECAST_SCENARIO_ORDER_BROKEN
            and "scale: pessimistic >= realistic" in item.detail
            for item in document_scenario_order_diagnostics(document)
        )

    def test_flat_metadata_cannot_inherit_pipeline_default_provenance(self):
        document = _run(_analysis(average_competitor_organic_traffic=1.0), {},
                        overshoot_multiplier=1.0).document
        assert document is not None
        assert document_uses_pipeline_curve_defaults(document)
        document["model"]["pessimistic_shift"] = 13
        document["model"]["very_pessimistic_shift"] = 13
        document["diagnostics"] = []
        # Flat values alone cannot distinguish these shifts. They remain a
        # coherent pure-API artifact, but have no current pipeline provenance.
        assert document_display_policy_is_intact(document)
        assert not document_uses_pipeline_curve_defaults(document)

    def test_genuine_custom_shifts_remain_valid_and_renderable(self):
        for pessimistic, very_pessimistic in ((1, 2), (13, 13)):
            with self.subTest(shifts=(pessimistic, very_pessimistic)):
                document = _run(pessimistic_shift=pessimistic,
                                very_pessimistic_shift=very_pessimistic).document
                assert document is not None
                assert document_display_policy_is_intact(document)
                assert not document_uses_pipeline_curve_defaults(document)
                assert len(_monthly(document)) == 20
                render_forecast(Workbook(), document)

    def test_nonfinite_consumed_inputs_fail_without_artifact(self):
        for field in (
            "client_organic_traffic", "average_competitor_organic_traffic",
            "client_donors", "average_competitor_donors", "age_difference_years", "assortment_ratio",
        ):
            for value in (math.nan, math.inf, -math.inf):
                with self.subTest(field=field, value=value):
                    result = _run(_analysis(**{field: value}))
                    assert result.status is ResultStatus.FAILED
                    assert result.document is None
                    assert result.forecast_mode is None
                    assert result.error

    def test_finite_inputs_that_overflow_calculated_traffic_fail(self):
        result = _run(_analysis(
            client_organic_traffic=1e300,
            average_competitor_organic_traffic=1e308,
            client_donors=1e308,
            average_competitor_donors=1.0,
        ))
        assert result.status is ResultStatus.FAILED
        assert result.document is None

    def test_overflowing_donor_denominator_does_not_become_zero_ratio(self):
        tariffs = _tariffs()
        tariffs["volume"]["T_median"] = 1e308
        result = _run(tariffs=tariffs, growing_denominator=True)
        assert result.status is ResultStatus.FAILED
        assert result.document is None

    def test_missing_negative_and_nonpositive_denominator_controls_still_fail(self):
        for changes in (
            {"client_organic_traffic": None}, {"client_organic_traffic": -1.0},
            {"average_competitor_organic_traffic": 0.0},
            {"average_competitor_donors": 0.0},
        ):
            with self.subTest(changes=changes):
                result = _run(_analysis(**changes))
                assert result.status is ResultStatus.FAILED
                assert result.document is None

    def test_undefined_ratio_does_not_remove_finite_absolute_series(self):
        for current in (0.0, math.nextafter(0.0, 1.0)):
            with self.subTest(current=current):
                document = _run(_analysis(client_organic_traffic=current)).document
                assert document is not None
                assert document["potential_ratio"] is None
                assert document["forecast_mode"] == "full"
                assert document["display_policy"]["high_potential"] is (current > 0)
                assert len(_monthly(document)) == 20
                assert all(math.isfinite(v) for series in _monthly(document).values() for v in series)
                assert all(series[0] == current for series in _monthly(document).values())
                assert json.loads(json.dumps(document, allow_nan=False)) == document

    def test_legacy_potential_only_is_readable_without_reconstructing_arrays(self):
        document = _run().document
        assert document is not None
        for version in ("1.0.0", "2.0.0"):
            with self.subTest(version=version):
                legacy = _legacy_potential(document, version)
                workbook = Workbook()
                for render in (render_forecast, render_forecast_links):
                    sheet = render(workbook, legacy)
                    text = " ".join(str(c.value) for row in sheet for c in row if c.value is not None)
                    assert "не выводятся" in text
                    assert not any(c.value == "0 (текущее)" for row in sheet for c in row)

    def test_legacy_prose_rounds_traffic_and_names_initial_potential(self):
        from linkscope.modules.texts import BASE_POTENTIAL_LABEL
        raw = {"current_organic_traffic": 979.4, "achievable_organic_traffic": 2192.499,
               "potential_ratio": 2.238602}
        before = deepcopy(raw)
        text = _potential_only_text(raw)
        assert raw == before
        assert "Текущий трафик: 979 переходов" in text
        assert "Исходный расчётный трафик по модели: 2192 переходов" in text
        assert f"{BASE_POTENTIAL_LABEL}: 2,24." in text
        assert "максим" not in text.lower()
        assert "979,4" not in text and "2192,5" not in text
        assert "Относительный рост от нулевого" in _potential_only_text({
            "current_organic_traffic": 0, "potential_ratio": None,
        })
        missing = _potential_only_text({"potential_ratio": None})
        assert f"{BASE_POTENTIAL_LABEL} недоступно" in missing
        assert "Текущий трафик:" not in missing
        small = _potential_only_text({"current_organic_traffic": -.004, "potential_ratio": None})
        assert "Текущий трафик: -0,004" in small

    @unittest.skipUnless(SCHEMA_AVAILABLE, "jsonschema is not installed")
    def test_new_and_legacy_schema_success_controls(self):
        document = _run().document
        assert forecast_document_is_valid(document)
        for version in ("1.0.0", "2.0.0"):
            assert forecast_document_is_valid(_legacy_potential(document, version))
        for current in (0.0, math.nextafter(0.0, 1.0)):
            assert forecast_document_is_valid(_run(_analysis(client_organic_traffic=current)).document)
        for shifts in ((1, 2), (13, 13)):
            assert forecast_document_is_valid(_run(
                pessimistic_shift=shifts[0], very_pessimistic_shift=shifts[1]).document)

    @unittest.skipUnless(SCHEMA_AVAILABLE, "jsonschema is not installed")
    def test_new_contract_rejects_incomplete_or_incoherent_forecasts(self):
        for corruption in (
            "missing_policy", "new_potential_only", "missing_series", "nonfinite",
            "negative", "warning_missing", "wrong_month_zero", "wrong_ratio",
        ):
            with self.subTest(corruption=corruption):
                document = deepcopy(_run().document)
                assert document is not None
                if corruption == "missing_policy":
                    document.pop("display_policy")
                elif corruption == "new_potential_only":
                    document = _legacy_potential(document)
                    document["schema_version"] = "3.0.0"
                elif corruption == "missing_series":
                    document["by_tariff"]["scale"]["optimistic"].pop("monthly_organic_traffic")
                elif corruption in {"nonfinite", "negative", "wrong_month_zero"}:
                    index = 0 if corruption == "wrong_month_zero" else 12
                    value = math.inf if corruption == "nonfinite" else -1.0
                    if corruption == "wrong_month_zero":
                        value = 1001.0
                    document["by_tariff"]["scale"]["optimistic"]["monthly_organic_traffic"][index] = value
                elif corruption == "wrong_ratio":
                    document["potential_ratio"] += 1.0
                else:
                    document["diagnostics"] = []
                assert not forecast_document_is_valid(document)

    @unittest.skipUnless(SCHEMA_AVAILABLE, "jsonschema is not installed")
    def test_high_warning_does_not_relax_provenance_or_order_readiness(self):
        # Isolate this predicate's forecast logic. The manifest identity/hash
        # implementation retains its independent SA-07 regression suite.
        manifest = {"input": {"settings": {"forecast": {"achievable_mode": "if"}}}}
        document = _run(tariffs={}).document
        assert document is not None
        target = "linkscope.pipeline.forecast_delivery._stored_manifest_identity_intact"
        with patch(target, return_value=True):
            assert client_forecast_delivery_ready(document, manifest)
            assert not client_forecast_delivery_ready(_legacy_potential(document), manifest)
            alternative = deepcopy(manifest)
            alternative["input"]["settings"]["forecast"]["achievable_mode"] = "max"
            assert not client_forecast_delivery_ready(document, alternative)
            broken = deepcopy(document)
            block = broken["by_tariff"]["scale"]
            block["pessimistic"]["monthly_organic_traffic"][12] = (
                block["realistic"]["monthly_organic_traffic"][12] + 1.0
            )
            assert not forecast_document_is_valid(broken)
            assert not client_forecast_delivery_ready(broken, manifest)
            broken["model"]["s_curve"] = [0] * 13
            broken["diagnostics"] = []
            assert not forecast_document_is_valid(broken)
            assert not client_forecast_delivery_ready(broken, manifest)
            flat = _run(_analysis(average_competitor_organic_traffic=1.0), {},
                        overshoot_multiplier=1.0).document
            assert forecast_document_is_valid(flat)
            assert not client_forecast_delivery_ready(flat, manifest)
            flat["diagnostics"] = []
            assert forecast_document_is_valid(flat)
            assert not client_forecast_delivery_ready(flat, manifest)
            flat["model"]["pessimistic_shift"] = 13
            flat["model"]["very_pessimistic_shift"] = 13
            assert forecast_document_is_valid(flat)
            assert not client_forecast_delivery_ready(flat, manifest)
        with patch(target, return_value=False):
            assert not client_forecast_delivery_ready(document, manifest)

    def test_render_and_roundtrip_keep_every_number_and_warning(self):
        document = _run().document
        assert document is not None
        workbook = Workbook()
        workbook.remove(workbook.active)
        baseline = render_forecast(workbook, document)
        tariffs = render_forecast_links(workbook, document)
        for sheet, expected_names in ((baseline, ["baseline"]), (tariffs, list(TARIFF_IDS))):
            starts = [
                row for row in range(1, sheet.max_row + 1)
                if sheet.cell(row, 1).value == "0 (текущее)"
            ]
            assert len(starts) == len(expected_names)
            for start, name in zip(starts, expected_names):
                for col, scenario in enumerate(SCENARIO_IDS, start=2):
                    actual = [sheet.cell(start + month, col).value for month in range(13)]
                    assert actual == _monthly(document)[name, scenario]
                    assert [sheet.cell(start + month, col).number_format for month in range(13)] == [
                        "#,##0"
                    ] * 13
            text = " ".join(str(c.value) for row in sheet for c in row if c.value is not None)
            assert "потенциал" in text.lower()
            assert "помесячные сценарии" in text.lower()
            assert "не выводятся" not in text
        stream = io.BytesIO()
        workbook.save(stream)
        stream.seek(0)
        loaded = load_workbook(stream)
        assert loaded.sheetnames == workbook.sheetnames
        assert all(sheet.sheet_state == "visible" for sheet in loaded)
        for before, after in zip(workbook, loaded):
            for row in before:
                for cell in row:
                    actual = after[cell.coordinate].value
                    if isinstance(cell.value, float):
                        assert math.isclose(actual, cell.value, rel_tol=1e-14)
                    else:
                        assert actual == cell.value
                    assert after[cell.coordinate].number_format == cell.number_format
        assert json.loads(json.dumps(document, allow_nan=False)) == document

    def test_renderer_refuses_missing_or_invalid_series(self):
        for corruption in ("missing", None, True, math.inf, -1.0, "x"):
            with self.subTest(corruption=corruption):
                document = deepcopy(_run().document)
                scenario = document["baseline"]["optimistic"]
                if corruption == "missing":
                    scenario.pop("monthly_organic_traffic")
                else:
                    scenario["monthly_organic_traffic"][12] = corruption
                with self.assertRaises(ReportError):
                    render_forecast(Workbook(), document)


if __name__ == "__main__":
    unittest.main()
