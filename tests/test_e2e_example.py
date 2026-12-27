# -*- coding: utf-8 -*-
"""End-to-end client-gaming.example run against the manual analysis.

Assert only values derived from input or a TZ formula. Do not compare
UNRESOLVED.md cells with algorithm output.
"""

from __future__ import annotations

import json
import math
import os
from decimal import Decimal
from pathlib import Path

import pytest

from linkscope.modules.analysis import (
    WORKBOOK_DROPPED_COMPETITORS,
    analyze,
    workbook_average,
)
from linkscope.modules.forecast import (
    DEFAULT_POTENTIAL_THRESHOLD,
    ForecastSettings,
    k_links,
    run_forecast,
)
from linkscope.modules.tariffs import DEFAULT_K, NATURE_CAP_RATE, compute_tariffs
from linkscope.pipeline.io import write_json_atomic
from linkscope.pipeline.manifest import build_run_manifest
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.settings import parse_pipeline_settings
from linkscope.pipeline.status import DiagnosticCode, ResultStatus
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import block_sockets

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "manual_example"
CLIENT = "client-gaming.example"


def _load(name: str) -> dict:
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


def _raw() -> dict:
    return _load("raw.json")


def _book() -> dict:
    return _load("analysis.json")


def _human_tariffs() -> dict:
    return _load("tariffs.json")


def _expected() -> dict:
    return _load("expected.json")


def _analyze_with_types():
    return analyze(_raw(), {"type_counts": _book()["type_counts"]}, run_id="e2e")


def _schema_metrics(result, domain: str) -> dict:
    if domain == result.schema["client"]["domain"]:
        return result.schema["client"]["metrics"]
    for row in result.schema["competitors"]:
        if row["domain"] == domain:
            return row["metrics"]
    raise KeyError(domain)


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


def test_pipeline_n7_does_not_write_workbook(tmp_path: Path) -> None:
    assert os.environ.get("AHREFS_API_KEY") is None
    raw = _raw()
    competitors = list(raw["competitors"])
    assert len(competitors) == 7
    settings = {
        "geo": "tier1",
        "vertical": "high_competition",
        "currency": "USD",
        "monotonicity": True,
    }
    source = FixtureSource.from_manual_example()
    write_json_atomic(tmp_path / "raw.json", raw)
    write_json_atomic(tmp_path / "classified.json", {"donors": [], "diagnostics": []})
    write_json_atomic(tmp_path / "analysis.json", _book())
    write_json_atomic(
        tmp_path / "run-manifest.json",
        build_run_manifest(
            domain=CLIENT,
            competitors=competitors,
            source=source,
            settings=parse_pipeline_settings(settings),
            page_checks=None,
            reference_mode=True,
            run_id="e2e-pipeline",
        ),
    )
    result = run_pipeline(
        CLIENT,
        competitors,
        settings,
        outdir=tmp_path,
        source=source,
        force_from="tariffs",
        run_id="e2e-pipeline",
        reference_mode=True,
    )
    assert DiagnosticCode.OUTSIDE_CALIBRATION_RANGE.value in result.codes()
    assert result.report_path is None
    assert not (tmp_path / "report.xlsx").is_file()
    assert "report" not in result.ran
    assert "plan" not in result.ran
    assert (tmp_path / "forecast.json").is_file()
    assert result.status is not ResultStatus.FAILED
    collected = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    assert collected["competitor_count"] == 7
    assert len(collected["competitors"]) == 7


def test_metrics_that_follow_from_inputs_match_book() -> None:
    result = _analyze_with_types()
    must = _expected()["must_reproduce"]["metrics_by_domain"]
    derived = (
        "backlinks",
        "referring_domains",
        "referring_domains_non_spam",
        "url_rating",
        "domain_rating",
        "url_traffic",
        "keywords",
        "dofollow_nofollow",
        "dinamika_f",
    )
    for domain, row in must.items():
        got = result.fixture["metrics"][domain]
        for key in derived:
            if key == "dinamika_f":
                assert got[key] == pytest.approx(row[key])
                assert got[key] == pytest.approx(
                    row["referring_domains_growth"] / row["referring_domains"]
                )
            elif isinstance(row[key], (int, float)):
                assert got[key] == pytest.approx(row[key])
            else:
                assert got[key] == row[key]
        schema = _schema_metrics(result, domain)
        assert schema["backlinks"]["value"] == row["backlinks"]
        assert schema["dynamics_f"]["available"] is True
        assert result.methods[domain]["dynamics_f"] == "computed"


def test_growth_9_and_10_values_match_but_are_given() -> None:
    result = _analyze_with_types()
    must = _expected()["must_reproduce"]["metrics_by_domain"]
    for domain, row in must.items():
        got = result.fixture["metrics"][domain]
        assert got["links_growth"] == row["links_growth"]
        assert got["referring_domains_growth"] == row["referring_domains_growth"]
        assert result.methods[domain]["links_growth_year"] == "given_not_computed"
        assert result.methods[domain]["referring_domains_growth_year"] == (
            "given_not_computed"
        )


def test_rows_11_and_13_not_algorithm_output() -> None:
    result = _analyze_with_types()
    must = _expected()["must_reproduce"]["metrics_by_domain"]
    for domain, row in must.items():
        schema = _schema_metrics(result, domain)
        assert schema["referring_domains_non_spam_growth_year"]["available"] is False
        assert schema["dynamics_f_non_spam"]["available"] is False
        assert schema["referring_domains_non_spam_growth_year"]["absence_reason"] == (
            DiagnosticCode.NOT_AVAILABLE.value
        )
        assert result.fixture["metrics"][domain]["referring_domains_growth_non_spam"] is None
        assert result.fixture["metrics"][domain]["dinamika_f_non_spam"] is None
    # Human-entered 1079 / 0.29 stay as given values, not algorithm output.
        given = result.given_not_computed[domain]
        assert given["referring_domains_growth_non_spam"] == row[
            "referring_domains_growth_non_spam"
        ]
        assert given["dinamika_f_non_spam"] == pytest.approx(row["dinamika_f_non_spam"])


def test_averages_j2_j8_and_gaps_match() -> None:
    result = _analyze_with_types()
    book = _expected()["must_reproduce"]
    for key in (
        "backlinks",
        "referring_domains",
        "referring_domains_non_spam",
        "url_rating",
        "domain_rating",
        "url_traffic",
        "keywords",
    ):
        assert result.fixture["averages"]["values"][key] == pytest.approx(book["averages"][key])
        assert result.fixture["gaps"]["values"][key] == pytest.approx(book["gaps"][key])


def test_growth_averages_include_negatives_and_book_left_them_empty() -> None:
    result = _analyze_with_types()
    book = _book()
    assert book["averages"]["values"]["links_growth"] is None
    assert book["averages"]["values"]["dinamika_f"] is None
    links = [book["metrics"][d]["links_growth"] for d in book["competitors"]]
    assert any(value < 0 for value in links)
    assert result.fixture["averages"]["values"]["links_growth"] == pytest.approx(
        sum(links) / len(links)
    )
    f_values = [book["metrics"][d]["dinamika_f"] for d in book["competitors"]]
    assert result.fixture["averages"]["values"]["dinamika_f"] == pytest.approx(
        sum(f_values) / len(f_values)
    )


def test_type_counts_and_shares_match_when_aggregates_given() -> None:
    result = _analyze_with_types()
    book = _book()
    must = _expected()["must_reproduce"]
    for domain, counts in must["type_counts"].items():
        assert result.fixture["type_counts"][domain] == counts
    for domain, shares in book["type_shares"]["with_spam"]["by_domain"].items():
        got = result.fixture["type_shares"]["with_spam"]["by_domain"][domain]
        for key, value in shares.items():
            assert got[key] == pytest.approx(value)
    for domain, shares in book["type_shares"]["without_spam"]["by_domain"].items():
        got = result.fixture["type_shares"]["without_spam"]["by_domain"][domain]
        for key, value in shares.items():
            assert got[key] == pytest.approx(value)
    client = must["type_shares_without_spam_client"]
    got_client = result.fixture["type_shares"]["without_spam"]["by_domain"][CLIENT]
    assert got_client["crowd"] == pytest.approx(client["crowd"])
    assert got_client["article"] == pytest.approx(0.543, abs=5e-3)
    assert got_client["submit"] == pytest.approx(0.15, abs=5e-3)
    assert got_client["catalog"] == pytest.approx(0.05, abs=5e-3)


def test_type_averages_use_all_seven_not_workbook_drop() -> None:
    result = _analyze_with_types()
    book = _book()
    excluded = tuple(book["type_count_averages"]["excluded_competitors"])
    assert WORKBOOK_DROPPED_COMPETITORS == ()
    assert excluded == ("peer-epsilon.example", "peer-zeta.example")
    crowd_all = [book["type_counts"][d]["crowd"] for d in book["competitors"]]
    crowd_book = workbook_average(
        {d: book["type_counts"][d]["crowd"] for d in book["competitors"]},
        excluded_domains=excluded,
    )
    assert result.fixture["type_count_averages"]["excluded_competitors"] == []
    assert result.fixture["type_count_averages"]["values"]["crowd"] == pytest.approx(
        sum(crowd_all) / len(crowd_all)
    )
    assert result.fixture["type_count_averages"]["values"]["crowd"] != pytest.approx(
        crowd_book
    )


def test_unresolved_cells_are_not_algorithm_outputs() -> None:
    result = _analyze_with_types()
    dumped = json.dumps(result.schema) + json.dumps(result.fixture)
    assert "site_trust" not in dumped
    for domain, row in result.fixture["metrics"].items():
        assert "site_trust" not in row
    # Workbook DR values are a chart input, not tariff baskets.
        assert result.fixture["donor_dr_distribution"][domain]["kind"] == "buckets"
    assert _book()["conclusions"] == []
    assert _human_tariffs()["recommended"] is None
    assert _human_tariffs()["target_donors_D"] is None
    assert _human_tariffs()["retention_k"] is None
    assert _human_tariffs()["real"] is None


def test_forecast_high_potential_keeps_full_mode_and_source_formulas() -> None:
    analysis = _book()
    tariffs = compute_tariffs(
        analysis, {"geo": "tier1", "vertical": "high_competition"}, run_id="e2e"
    )
    forecast = run_forecast(
        analysis, tariffs.document, ForecastSettings(run_id="e2e")
    )
    assert forecast.document is not None
    assert forecast.forecast_mode == "full"
    assert forecast.document["forecast_mode"] == "full"
    assert forecast.document["schema_version"] == "3.0.0"
    assert forecast.document["withheld_reason"] is None
    assert forecast.status is ResultStatus.SUCCESS_WITH_WARNINGS
    assert forecast.document["current_organic_traffic"] == pytest.approx(5900.0)
    assert forecast.potential_ratio is not None
    assert forecast.potential_ratio > DEFAULT_POTENTIAL_THRESHOLD
    assert forecast.potential_ratio == pytest.approx(44.675, abs=0.05)
    rows = [
        row for block in (forecast.document["baseline"], *forecast.document["by_tariff"].values())
        for row in block.values()
    ]
    assert len(rows) == 20
    for row in rows:
        series = row["monthly_organic_traffic"]
        assert len(series) == 13
        assert series[0] == pytest.approx(5900.0)
        assert all(math.isfinite(value) and value >= 0 for value in series)
    assert DiagnosticCode.FORECAST_HIGH_POTENTIAL.value in forecast.diagnostic_codes()
    assert DiagnosticCode.FORECAST_POTENTIAL_ONLY.value not in forecast.diagnostic_codes()
    assert forecast.document["display_policy"]["potential_threshold"] == 3.0
    assert forecast.document["display_policy"]["high_potential"] is True
    assert DiagnosticCode.MISSING_DOMAIN_AGE.value in forecast.diagnostic_codes()
    assert DiagnosticCode.MISSING_INDEXED_PAGES.value in forecast.diagnostic_codes()
    assert forecast.document["model"]["k_links_month0"] == pytest.approx(
        k_links(3700.0 / 6000.0)
    )
    assert DEFAULT_POTENTIAL_THRESHOLD == 3.0


def test_tariff_formula_does_not_reproduce_human_packages() -> None:
    human = _human_tariffs()
    result = compute_tariffs(
        _book(),
        {"geo": "tier1", "vertical": "high_competition", "k": DEFAULT_K},
        run_id="e2e",
    )
    assert result.volume.n_competitors == 7
    assert result.k == Decimal("0.625")
    assert result.D == NATURE_CAP_RATE * Decimal("1454") == Decimal("218.10")
    assert result.L == result.D / result.k
    totals = result.totals()
    assert totals["starter"] == Decimal("500")
    assert totals["starter"] <= totals["standard"] <= totals["growth"] <= totals["scale"]
    assert totals["standard"] == Decimal("2275")
    packages = human["packages"]["standard_types"]
    assert totals["starter"] != Decimal(packages["minimal"]["total_usd"])
    assert totals["standard"] != Decimal(packages["basic"]["total_usd"])
    assert totals["growth"] != Decimal(packages["maximum"]["total_usd"])
    assert packages["minimal"]["total_usd"] == 9000
    assert packages["basic"]["total_usd"] == 12000
    assert packages["maximum"]["total_usd"] == 15000
    assert result.document["price_list"]["unit_prices"]["articles"] == 350
    assert human["unit_prices_implied_usd"]["article"] == 300
    assert "scale" in result.document["tariffs"]
    assert human["recommended"] is None
    for total in (9000, 12000, 15000):
        assert result.D * Decimal(total) != result.L * Decimal(300)
