"""Focused offline report repair regressions using explicitly synthetic evidence.

Run with unittest when the full pytest environment is unavailable. Narrative
schema/validation cases require the real jsonschema dependency; they never use
a substitute validator or represent an authored fixture as a completed LLM run.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import io
import json
import math
import runpy
import statistics
import tempfile
import unittest
from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree

from openpyxl import Workbook, load_workbook

from linkscope.forecast.engine import run_forecast
from linkscope.forecast.models import ForecastSettings
from linkscope.modules._client_numbers import (
    MISSING, comparison_display, display_counts, display_numbers,
)
from linkscope.modules.analysis import analyze
from linkscope.modules.tariffs import compute_tariffs
from linkscope.modules.texts import BASE_POTENTIAL_LABEL, collect_named_values, render_conclusion_blocks
from linkscope.plan.engine import build_plan
from linkscope.plan.support import _norm_url
from linkscope.reporting.comparison import GROWTH_MEDIAN_NOTE, render_analysis
from linkscope.reporting.contracts import (
    ANALYSIS_METRIC_ROWS, SCENARIO_IDS, SHEET_ANALYSIS, SHEET_CONCLUSIONS,
    SHEET_FORECAST, SHEET_FORECAST_LINKS, SHEET_NAMES, SHEET_STRATEGY, TARIFF_IDS, validate_plan,
)
from linkscope.reporting.errors import ReportError
from linkscope.reporting.delivery import render_forecast
from linkscope.reporting.warnings import sheet_warnings
from linkscope.reporting.styles import column_width, wrapped_height
from linkscope.reporting.workbook import build_workbook_with_diagnostics, validate_saved_report_workbook
from linkscope.tariffs.submit_cap import build_capped_option


ROOT = Path(__file__).resolve().parents[1]
STAMP = "2026-10-06T12:00:00+00:00"
RUN_ID = "synthetic-report-repair"
HOME = "https://client.example/"
JSONSCHEMA_AVAILABLE = importlib.util.find_spec("jsonschema") is not None


def _settings():
    return {
        "geography": {"price_geo": "tier1", "country_code": "US", "language_code": "en"},
        "vertical": "standard", "currency": "USD", "max_pages_in_plan": 5,
        "priority_pages": [HOME + "registration"],
        # Explicit synthetic operator targets, not inferred client agreement.
        "tariff_targets": {"starter": 5000, "standard": 10000, "growth": 20000, "scale": 40000},
    }


def _raw(growth=(40, 80, 120)):
    def subject(domain, rd, backlinks, traffic, annual):
        metrics = {
            "backlinks": backlinks, "backlinks_year_ago": backlinks - annual * 3,
            "referring_domains": rd, "referring_domains_year_ago": rd - annual,
            "url_rating": 23.456, "domain_rating": 45.678,
            "url_traffic": traffic, "keywords": 201,
        }
        for key, value in (("referring_domains_non_spam", rd - 10),
                           ("referring_domains_non_spam_year_ago", rd - annual - 10)):
            metrics[key] = {"available": True, "value": value,
                            "basis": "exact_population", "source": "synthetic population"}
        return {
            "domain": domain, "metrics": metrics, "domain_age_years": 5,
            "indexed_pages": 200, "dofollow_nofollow": "80/20",
            "donors": [{"donor_domain": "sample.example", "domain_rating": 35}],
        }
    client = subject("client.example", 100, 500, 1234.499, 20)
    client["top_pages"] = [{"url": HOME}]
    client["organic_keywords"] = [
        {"keyword": keyword, "best_position_url": HOME + page,
         "best_position": position, "volume": volume}
        for page in ("registration", "tax", "licence", "banking")
        for keyword, position, volume in (
            (f"open {page} account", 5, 800),
            (f"{page} requirements", 13, 400),
            (f"{page} checklist", 19, 120),
            (f"{page} support", 2, 50),
        )
    ]
    return {
        "run_id": RUN_ID, "settings": _settings(), "client": client,
        "competitors": [subject(f"peer-{n}.example", rd, rd * 5, traffic, annual)
                        for n, (rd, traffic, annual) in enumerate(
                            zip((300, 500, 700), (4000.111, 8000.222, 14000.333), growth))],
    }


def _classified(raw, *, accepted):
    categories = ("submits",) * (5 if accepted else 1)
    categories += ("articles",) * (1 if accepted else 5)
    categories += ("crowd", "regional_directory", "pbn", "other")
    return {"donors": [
        {"subject_domain": subject["domain"], "donor_domain": f"donor-{n}.example",
         "primary_category": category, "is_spam": False, "placement": "inner"}
        for subject in [raw["client"], *raw["competitors"]]
        for n, category in enumerate(categories)
    ]}


def _checks(raw):
    urls = {HOME} | {row["best_position_url"] for row in raw["client"]["organic_keywords"]}
    return [{"url": url, "response_code": 200, "indexable": True, "has_redirect": False,
             "checked_at": STAMP} for url in sorted(urls)]


def _documents(*, accepted=True):
    raw = _raw()
    analysis = analyze(raw, _classified(raw, accepted=accepted), run_id=RUN_ID, produced_at=STAMP).schema
    tariffs = compute_tariffs(analysis, _settings(), run_id=RUN_ID,
                              produced_at=datetime(2026, 10, 6, 12, tzinfo=timezone.utc)).document
    plan = build_plan(raw, tariffs, analysis=analysis, page_checks=_checks(raw), produced_at=STAMP)
    result = run_forecast(analysis, tariffs, ForecastSettings(produced_at=STAMP))
    if result.document is None:
        raise AssertionError(result.error)
    return analysis, tariffs, result.document, plan


def _number(metric):
    return metric.get("value") if isinstance(metric, dict) else metric


def _series(forecast):
    return {(name, scenario): block[scenario]["monthly_organic_traffic"]
            for name, block in {"baseline": forecast["baseline"], **forecast["by_tariff"]}.items()
            for scenario in SCENARIO_IDS}


class CountedCopyRepairTests(unittest.TestCase):
    def test_direct_rounding_avoids_double_rounding_and_retains_small_signs(self):
        observations = {
            "below": "1234.499", "half": "1234.5", "negative": "-1234.499",
            "negative_half": "-1234.5", "small": "0.004", "small_negative": "-0.004",
            "zero": 0, "tiny": "1E-60", "tiny_negative": "-1E-60",
        }
        before = deepcopy(observations)
        self.assertEqual(display_counts(observations), {
            "below": "1234", "half": "1235", "negative": "-1234", "negative_half": "-1235",
            "small": "0,004", "small_negative": "-0,004", "zero": "0",
            "tiny": "1E-60", "tiny_negative": "-1E-60",
        })
        self.assertEqual(observations, before)

    def test_missing_nonfinite_and_unavailable_do_not_become_zero(self):
        observations = {"missing": None, "unavailable": {"available": False, "value": 100},
                        "nan": math.nan, "infinite": math.inf, "boolean": True}
        self.assertEqual(set(display_counts(observations).values()), {MISSING})

    def test_counted_traffic_and_donors_use_raw_values_without_rounding_other_units(self):
        analysis, tariffs, forecast, plan = _documents()
        for key in ("url_traffic", "referring_domains"):
            analysis["client"]["metrics"][key] = {"available": True, "value": 1234.499}
            analysis["averages"][key] = {"available": True, "value": 2468.501}
            analysis["gaps"][key] = {"available": True, "value": -0.004}
        tariffs["tariffs"]["standard"]["total"] = 1234.499
        forecast["potential_ratio"] = 1.234567
        before = deepcopy((analysis, tariffs, forecast, plan))
        values = collect_named_values(analysis, tariffs, forecast, plan)
        for name in ("client_traffic", "client_rd"):
            self.assertEqual(values[name], "1234")
        for name in ("avg_traffic", "avg_rd"):
            self.assertEqual(values[name], "2469")
        for name in ("traffic_gap", "donors_gap"):
            self.assertEqual(values[name], "-0,004")
        self.assertEqual(values["budget_standard"], "1234,499")
        self.assertEqual(values["potential_ratio"], "1,23")
        self.assertEqual(comparison_display(analysis, "url_rating")["client"], "23,46")
        self.assertEqual(display_numbers({"percentage": .12345})["percentage"], "0,12")
        self.assertEqual((analysis, tariffs, forecast, plan), before)

    def test_base_potential_copy_does_not_claim_the_displayed_maximum(self):
        analysis, tariffs, forecast, plan = _documents()
        blocks = render_conclusion_blocks(analysis, tariffs, forecast, plan=plan, settings=_settings())
        self.assertIn(BASE_POTENTIAL_LABEL, blocks["risk"])
        self.assertNotIn("максимум", blocks["risk"].lower())
        self.assertNotIn("предел", blocks["risk"].lower())
        self.assertNotIn("потолок", blocks["risk"].lower())
        base_ratio = forecast["achievable_organic_traffic"] / forecast["current_organic_traffic"]
        self.assertEqual(forecast["potential_ratio"], base_ratio)
        self.assertGreater(max(max(values) for values in _series(forecast).values()) /
                           forecast["current_organic_traffic"], base_ratio)

    def test_configurable_warning_does_not_assert_potential_is_above_current_traffic(self):
        analysis = {"forecast_inputs": {
            "client_organic_traffic": 1000, "average_competitor_organic_traffic": 1,
            "client_donors": 100, "average_competitor_donors": 100,
            "age_difference_years": 0, "assortment_ratio": 1,
        }}
        tariffs = {"volume": {"k": .625}, "tariffs": {key: {"L": 0} for key in TARIFF_IDS}}
        result = run_forecast(analysis, tariffs, ForecastSettings(
            potential_threshold=.5, overshoot_multiplier=.6, produced_at=STAMP))
        self.assertIsNotNone(result.document)
        forecast = result.document
        self.assertEqual(forecast["potential_ratio"], .6)
        self.assertTrue(forecast["display_policy"]["high_potential"])
        workbook = Workbook()
        forecast_sheet = render_forecast(workbook, forecast)
        warning_sheet = sheet_warnings(workbook, forecast["diagnostics"])
        for sheet in (forecast_sheet, warning_sheet):
            text = " ".join(str(cell.value) for row in sheet for cell in row if cell.value)
            self.assertIn("порог", text.lower())
            self.assertNotIn("значительно выше текущего", text)
            self.assertNotIn("высокий расчётный потенциал относительно текущего", text)


class GrowthCopyRepairTests(unittest.TestCase):
    def test_positive_negative_and_mixed_observations_keep_signed_mean_and_median(self):
        for growth in ((40, 80, 120), (-40, -80, -120), (-100, 20, 30)):
            with self.subTest(growth=growth):
                raw = _raw(growth)
                analysis = analyze(raw, _classified(raw, accepted=True), produced_at=STAMP).schema
                before = deepcopy(analysis)
                sheet = render_analysis(Workbook(), analysis)
                for key in ("links_growth_year", "referring_domains_growth_year", "dynamics_f"):
                    row = 2 + next(i for i, (_, name, _) in enumerate(ANALYSIS_METRIC_ROWS) if name == key)
                    client = _number(analysis["client"]["metrics"][key])
                    observations = [_number(peer["metrics"][key]) for peer in analysis["competitors"]]
                    median = statistics.median(observations)
                    mean = sum(observations) / len(observations)
                    self.assertEqual([sheet.cell(row, col).value for col in (3, 4, 5)], observations)
                    self.assertEqual(sheet.cell(row, 6).value, median)
                    self.assertAlmostEqual(sheet.cell(row, 7).value, median - client)
                    self.assertAlmostEqual(sheet.cell(row, 8).value, mean)
                    self.assertAlmostEqual(sheet.cell(row, 9).value, mean - client)
                text = " ".join(str(cell.value) for row in sheet for cell in row if cell.value is not None)
                self.assertIn(GROWTH_MEDIAN_NOTE, text)
                self.assertIn("медиана", GROWTH_MEDIAN_NOTE.lower())
                self.assertIn("среднее арифметическое", GROWTH_MEDIAN_NOTE.lower())
                for unsupported in ("резкое падение", "стали отрицательными", "одного конкурента"):
                    self.assertNotIn(unsupported, GROWTH_MEDIAN_NOTE.lower())
                self.assertEqual(analysis, before)


class DownstreamRecomputationTests(unittest.TestCase):
    def test_accepted_classification_drives_existing_tariff_plan_and_forecast_apis(self):
        provisional = _documents(accepted=False)
        accepted = _documents(accepted=True)
        self.assertNotEqual(provisional[0]["type_shares"], accepted[0]["type_shares"])
        self.assertNotEqual(provisional[1]["type_proportions"], accepted[1]["type_proportions"])
        self.assertNotEqual(provisional[1]["tariffs"], accepted[1]["tariffs"])
        self.assertNotEqual(provisional[3]["first_month"], accepted[3]["first_month"])
        self.assertEqual(provisional[2]["baseline"], accepted[2]["baseline"])
        self.assertNotEqual(provisional[2]["by_tariff"], accepted[2]["by_tariff"])
        for analysis, tariffs, forecast, plan in (provisional, accepted):
            shares = analysis["type_shares"]["without_spam"]["competitor_average"]
            for key, weight in tariffs["type_proportions"].items():
                if key in shares:
                    self.assertAlmostEqual(float(weight), float(shares[key]["share"]))
            prices = tariffs["price_list"]["unit_prices"]
            self.assertIsNone(prices["pbn"])
            for tariff_id in TARIFF_IDS:
                block = tariffs["tariffs"][tariff_id]
                totals = Counter()
                for row in plan["first_month"][tariff_id]["rows"]:
                    totals[row["link_type"]] += row["quantity"]
                self.assertEqual(dict(totals), {k: q for k, q in block["quantities"].items() if q})
                self.assertEqual(block["quantities"]["pbn"], 0)
                exact = sum((Decimal(str(prices[k])) * q for k, q in block["quantities"].items() if q), Decimal(0))
                self.assertEqual(Decimal(str(block["total"])), exact)
                self.assertEqual(block["L"], sum(block["quantities"].values()))
            self.assertEqual(len(_series(forecast)), 20)
            self.assertTrue(all(len(values) == 13 and all(math.isfinite(v) for v in values)
                                for values in _series(forecast).values()))

    def test_cap200_reallocation_is_separate_and_preserves_every_monetary_residual(self):
        analysis, tariffs, forecast, plan = _documents()
        before = deepcopy((analysis, tariffs, forecast, plan))
        binding = []
        for tariff_id in TARIFF_IDS:
            option = build_capped_option(tariffs, tariff_id)
            variant = option["variant"]
            self.assertLessEqual(variant["quantities"]["submits"], 200)
            self.assertEqual(variant["quantities"]["pbn"], 0)
            self.assertNotIn("pbn", variant["receivers"])
            def d(value):
                return Decimal(str(value))
            self.assertEqual(d(variant["total"]) + d(variant["unspent_to_target"]), d(option["target_amount"]))
            if option["cap_binding"]:
                binding.append(tariff_id)
                self.assertEqual(d(variant["redistributed_amount"]) + d(variant["remainder_amount"]),
                                 d(option["target_amount"]) - d(option["capped"]["total"]))
                self.assertGreater(variant["redistributed_amount"], 0)
                self.assertNotEqual(variant["quantities"], tariffs["tariffs"][tariff_id]["quantities"])
        self.assertTrue(binding, "Synthetic targets must exercise a binding submit cap")
        self.assertEqual((analysis, tariffs, forecast, plan), before)
        raw = _raw()
        self.assertEqual(build_plan(raw, tariffs, analysis=analysis, page_checks=_checks(raw), produced_at=STAMP), plan)
        self.assertEqual(run_forecast(analysis, tariffs, ForecastSettings(produced_at=STAMP)).document, forecast)

    def test_versioned_month_one_membership_refuses_missing_or_unallocated_pages(self):
        _, tariffs, _, plan = _documents()
        validate_plan(plan, tariffs)
        listed = {_norm_url(p["url"]) for p in plan["strategy"]["months"][0]["pages"]}
        allocated = {_norm_url(r["url"]) for block in plan["first_month"].values() for r in block["rows"]}
        self.assertEqual(listed, allocated)
        for mutation in ("omit", "invent", "reorder_months"):
            candidate = deepcopy(plan)
            if mutation == "omit":
                url = candidate["strategy"]["months"][0]["pages"][0]["url"]
                candidate["strategy"]["months"][0]["pages"] = [
                    p for p in candidate["strategy"]["months"][0]["pages"] if p["url"] != url]
            elif mutation == "invent":
                candidate["strategy"]["months"][0]["pages"][0]["url"] = HOME + "not-allocated"
            else:
                candidate["strategy"]["months"].reverse()
            with self.subTest(mutation=mutation), self.assertRaises(ReportError):
                validate_plan(candidate, tariffs)
        legacy = deepcopy(plan)
        legacy["schema_version"] = "1.0.0"
        legacy["strategy"]["months"][0]["pages"] = []
        validate_plan(legacy, tariffs)
        for version in ("1.1.0", "9.0.0", None):
            unknown = deepcopy(plan)
            unknown["schema_version"] = version
            with self.subTest(version=version), self.assertRaises(ReportError):
                validate_plan(unknown, tariffs)

    def test_nine_sheet_workbook_roundtrip_retains_current_values_and_all_series(self):
        analysis, tariffs, forecast, plan = _documents()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic-report.xlsx"
            build_workbook_with_diagnostics(analysis, tariffs, forecast, plan, path,
                                            diagnostics=forecast["diagnostics"])
            validate_saved_report_workbook(path)
            workbook = load_workbook(path)
        self.assertEqual(workbook.sheetnames, list(SHEET_NAMES))
        self.assertTrue(all(ws.sheet_state == "visible" for ws in workbook))
        self.assertTrue(workbook[SHEET_ANALYSIS]._charts)
        strategy_sheet = workbook[SHEET_STRATEGY]
        for row in range(5, strategy_sheet.max_row + 1):
            query_text = strategy_sheet.cell(row, 3).value
            if query_text:
                self.assertGreaterEqual(strategy_sheet.row_dimensions[row].height,
                                        wrapped_height(query_text, column_width(strategy_sheet, 3), minimum=34))
        strings = " ".join(str(cell.value) for ws in workbook for row in ws for cell in row
                           if isinstance(cell.value, str))
        self.assertIn(GROWTH_MEDIAN_NOTE, strings)
        self.assertIn(BASE_POTENTIAL_LABEL, strings)
        self.assertNotIn("оформить open", strings)
        self.assertNotIn("резкое падение", strings)
        self.assertTrue(all(cell.data_type != "f" for ws in workbook for row in ws for cell in row))
        for name, sheet_name in (("baseline", SHEET_FORECAST), ("tariffs", SHEET_FORECAST_LINKS)):
            cells = [cell for row in workbook[sheet_name] for cell in row]
            values = [cell.value for cell in cells if isinstance(cell.value, (int, float))]
            selected = {key: series for key, series in _series(forecast).items()
                        if (key[0] == "baseline") == (name == "baseline")}
            for series in selected.values():
                for value in series:
                    self.assertTrue(any(math.isclose(value, displayed, rel_tol=1e-14, abs_tol=1e-10)
                                        for displayed in values))
            self.assertTrue(any(cell.number_format != "General" for cell in cells if isinstance(cell.value, float)))
        stream = io.BytesIO()
        workbook.save(stream)
        stream.seek(0)
        again = load_workbook(stream)
        self.assertEqual(again.sheetnames, list(SHEET_NAMES))
        self.assertEqual(again[SHEET_CONCLUSIONS]["B3"].value, workbook[SHEET_CONCLUSIONS]["B3"].value)


class NarrativeRepairContractTests(unittest.TestCase):
    def test_shipped_fallback_schema_and_closed_fact_contract_are_synchronized(self):
        constants = runpy.run_path(str(ROOT / "linkscope/narrative/constants.py"))
        for rule in ("COUNTED_DISPLAY_RULE", "BASE_POTENTIAL_RULE"):
            self.assertIn(constants[rule], " ".join(constants["FALLBACK_PROMPT_XML"].split()))
        for version in ("PROMPT_VERSION", "EVIDENCE_SCHEMA_VERSION", "RESPONSE_SCHEMA_VERSION"):
            self.assertEqual(constants[version], "3.1.0")
        for filename in ("narrative-evidence.schema.json", "narrative-response.schema.json"):
            schema = json.loads((ROOT / "design/schemas" / filename).read_text())
            self.assertEqual(schema["properties"]["schema_version"]["const"], "3.1.0")
        ElementTree.fromstring(constants["FALLBACK_PROMPT_XML"])
        tree = ast.parse((ROOT / "linkscope/narrative/evidence.py").read_text())
        facts = next(node.value for node in tree.body if isinstance(node, ast.AnnAssign)
                     and isinstance(node.target, ast.Name) and node.target.id == "FROZEN_FACTS")
        self.assertEqual(len(facts.elts), 20)

    @unittest.skipUnless(JSONSCHEMA_AVAILABLE, "jsonschema is not installed; real narrative validator required")
    def test_evidence_retains_exact_source_and_clause_uses_counted_display(self):
        from linkscope.narrative.evidence import build_evidence_packet, facts_by_id
        documents = _documents()
        packet = build_evidence_packet(*documents, run_id=RUN_ID)
        facts = facts_by_id(packet)
        self.assertEqual(facts["client_traffic"]["value"], 1234.499)
        self.assertEqual(facts["client_traffic"]["display"], "1234")
        self.assertIn("1234", facts["client_traffic"]["clause"])
        self.assertNotIn("1234,499", facts["client_traffic"]["clause"])
        self.assertIn(BASE_POTENTIAL_LABEL, facts["potential_ratio"]["clause"])

    @unittest.skipUnless(JSONSCHEMA_AVAILABLE, "jsonschema is not installed; real narrative validator required")
    def test_validated_host_fixture_keeps_editorial_text_and_refuses_reformatted_numbers(self):
        from linkscope.narrative.constants import PROMPT_VERSION, RESPONSE_SCHEMA_VERSION
        from linkscope.narrative.errors import NarrativeValidationError
        from linkscope.narrative.evidence import build_evidence_packet
        from linkscope.narrative.io import canonical_json_bytes
        from linkscope.narrative.validate import validate_narrative_response
        packet = build_evidence_packet(*_documents(), run_id=RUN_ID)
        identity = {"run_id": RUN_ID, "evidence_sha256": hashlib.sha256(canonical_json_bytes(packet)).hexdigest()}
        editorial = "Сравните состав размещений по тарифам и обсудите варианты с командой клиента."
        response = {
            **identity, "schema_version": RESPONSE_SCHEMA_VERSION, "prompt_version": PROMPT_VERSION,
            "blocks": {
                "resume": {"text": "Сравнение описывает положение сайта внутри выбранной выборки. {client_traffic} {avg_traffic}",
                           "fact_ids": ["client_traffic", "avg_traffic"]},
                "budget": {"text": "{currency}", "fact_ids": ["currency"]},
                "gap": {"text": "{donors_gap} {traffic_gap}", "fact_ids": ["donors_gap", "traffic_gap"]},
                "risk": {"text": "{potential_ratio}", "fact_ids": ["potential_ratio"]},
                "recommendations": {"text": editorial, "fact_ids": []},
            },
        }
        validated = validate_narrative_response(response, packet, identity=identity)
        self.assertEqual(validated["blocks"]["recommendations"], editorial)
        for suffix in (" Трафик равен 1234,50.", " Трафик равен 1234."):
            changed = deepcopy(response)
            changed["blocks"]["resume"]["text"] += suffix
            with self.subTest(suffix=suffix), self.assertRaises(NarrativeValidationError):
                validate_narrative_response(changed, packet, identity=identity)
        changed = deepcopy(response)
        changed["schema_version"] = "3.0.0"
        with self.assertRaises(NarrativeValidationError):
            validate_narrative_response(changed, packet, identity=identity)

    @unittest.skipUnless(JSONSCHEMA_AVAILABLE, "jsonschema is not installed; real narrative protocol required")
    def test_recomputed_classification_consequences_make_old_handoff_stale_without_resetting_clock(self):
        from linkscope.narrative.errors import StaleNarrativeError
        from linkscope.narrative.protocol import prepare_handoff
        with tempfile.TemporaryDirectory() as directory:
            outdir, handoff = Path(directory) / "stages", Path(directory) / "handoff"
            outdir.mkdir()
            def write_stages(documents):
                for name, document in zip(("analysis", "tariffs", "forecast", "plan"), documents):
                    (outdir / f"{name}.json").write_text(json.dumps(document))
            write_stages(_documents(accepted=False))
            prepare_handoff(outdir, handoff, run_id=RUN_ID, provider="host",
                            run_started_unix=1000.0, clock=lambda: 1001.0)
            identity_before = (handoff / "identity.json").read_bytes()
            start_before = (outdir / "run-start.json").read_bytes()
            write_stages(_documents(accepted=True))
            with self.assertRaises(StaleNarrativeError):
                prepare_handoff(outdir, handoff, run_id=RUN_ID, provider="host",
                                run_started_unix=1200.0, clock=lambda: 1201.0)
            self.assertEqual((handoff / "identity.json").read_bytes(), identity_before)
            self.assertEqual((outdir / "run-start.json").read_bytes(), start_before)


if __name__ == "__main__":
    unittest.main()
