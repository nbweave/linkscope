# -*- coding: utf-8 -*-
"""Module 3: TZ 5.2-5.4 formulas against the fixture and 3.6 boundaries.

Numbers derived from the input must match the example. Values listed in
unspecified legacy fields (site_trust, chart screenshot metrics, D/k, and undated rows)
must not be reconstructed.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest

from linkscope.modules.analysis import (
    ANOMALY_FACTOR,
    ANOMALY_LEVEL_KEYS,
    AVERAGED_SCHEMA,
    DEFAULT_DR_BUCKETS,
    FIXTURE_TO_SCHEMA,
    FIXTURE_TYPE_KEYS,
    GROWTH_SCHEMA,
    OTHER_SHARE_THRESHOLD,
    SCHEMA_CATEGORIES,
    SCHEMA_TO_FIXTURE,
    SCHEMA_VERSION,
    THIRTEEN_FIXTURE,
    THIRTEEN_SCHEMA,
    WORKBOOK_DROPPED_COMPETITORS,
    AnalysisResult,
    NegativeGrowthMode,
    ZeroCompetitorMeanError,
    analyze,
    workbook_average,
)
from linkscope.pipeline.status import DiagnosticCode, ResultStatus

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "manual_example"


def _load(name: str) -> dict:
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


def _example_raw() -> dict:
    return _load("raw.json")


def _example_analysis() -> dict:
    return _load("analysis.json")


def _example_expected() -> dict:
    return _load("expected.json")


def _run_example(*, with_types: bool = False, **kwargs) -> AnalysisResult:
    classified: dict = {}
    if with_types:
        classified["type_counts"] = _example_analysis()["type_counts"]
    return analyze(_example_raw(), classified, **kwargs)


def _codes(result: AnalysisResult) -> set[str]:
    return {item["code"] for item in result.diagnostics}


def test_public_facade_keeps_import_surface() -> None:
    """Every name that was importable from the single file stays on the facade."""

    import linkscope.modules.analysis as facade

    for name in (
        "ANOMALY_FACTOR",
        "ANOMALY_LEVEL_KEYS",
        "AVERAGED_SCHEMA",
        "DEFAULT_DR_BUCKETS",
        "FIXTURE_TO_SCHEMA",
        "FIXTURE_TYPE_KEYS",
        "GROWTH_SCHEMA",
        "OTHER_SHARE_THRESHOLD",
        "SCHEMA_CATEGORIES",
        "SCHEMA_TO_FIXTURE",
        "SCHEMA_VERSION",
        "THIRTEEN_FIXTURE",
        "THIRTEEN_SCHEMA",
        "WORKBOOK_DROPPED_COMPETITORS",
        "AnalysisResult",
        "NegativeGrowthMode",
        "ZeroCompetitorMeanError",
        "analyze",
        "workbook_average",
    ):
        assert hasattr(facade, name), name
        assert name in facade.__all__

    signature = inspect.signature(analyze)
    assert list(signature.parameters) == [
        "raw",
        "classified",
        "include_negative_growth",
        "negative_growth",
        "run_id",
        "produced_at",
        "dr_buckets",
        "link_mass_basis",
        "type_counts",
    ]
    defaults = {
        name: parameter.default
        for name, parameter in signature.parameters.items()
        if parameter.default is not inspect.Parameter.empty
    }
    assert defaults["classified"] is None
    assert defaults["include_negative_growth"] is True
    assert defaults["negative_growth"] is None
    assert defaults["run_id"] is None
    assert defaults["produced_at"] is None
    assert defaults["dr_buckets"] is None
    assert defaults["link_mass_basis"] == "referring_domains"
    assert defaults["type_counts"] is None
    assert ANOMALY_FACTOR == 5.0
    assert ANOMALY_LEVEL_KEYS[0] == "backlinks"
    assert DEFAULT_DR_BUCKETS[0] == (0.0, 10.0)
    assert FIXTURE_TYPE_KEYS[0] == "crowd"
    assert GROWTH_SCHEMA
    assert OTHER_SHARE_THRESHOLD == 0.20
    assert SCHEMA_VERSION == "1.0.0"
    assert THIRTEEN_SCHEMA[0] == "backlinks"
    assert THIRTEEN_FIXTURE[0] == "backlinks"
    assert NegativeGrowthMode.INCLUDE_ALL.value == "include_all"
    assert ZeroCompetitorMeanError("url_traffic", 0.0).result_status is ResultStatus.FAILED


def _minimal_raw(
    client: dict,
    competitors: list[dict],
    *,
    extra_client: dict | None = None,
) -> dict:
    """Fixture path: ``domains{}`` plus a list of names."""

    client_domain = client["domain"]
    domains = {client_domain: {**client, "role": "client"}}
    names: list[str] = []
    for row in competitors:
        names.append(row["domain"])
        domains[row["domain"]] = {**row, "role": "competitor"}
    payload = {
        "client": {"domain": client_domain, **(extra_client or {})},
        "competitors": names,
        "domains": domains,
    }
    return payload


def _metrics(**values: float) -> dict:
    base = {
        "backlinks": 100,
        "referring_domains": 50,
        "referring_domains_non_spam": 40,
        "url_rating": 10,
        "domain_rating": 20,
        "url_traffic": 1000,
        "keywords": 30,
        "dofollow_share": 0.6,
        "nofollow_share": 0.4,
        "links_growth": 10,
        "referring_domains_growth": 5,
        "referring_domains_growth_non_spam": 3,
    }
    base.update(values)
    return base


def _exact_ns(value: int) -> dict:
    """Exact-population NS cell. Bare integers on fixture-path rows are ignored."""

    return {
        "referring_domains_non_spam": {
            "available": True,
            "value": int(value),
            "basis": "exact_population",
            "source": "test_declared_exact_population",
        }
    }


def _with_exact_ns(raw: dict, *, client_ns: int, competitor_ns: int) -> dict:
    raw["client"]["metrics"] = _exact_ns(client_ns)
    raw["competitors"] = [
        {"domain": name, "metrics": _exact_ns(competitor_ns)}
        for name in raw["competitors"]
    ]
    return raw


# ---------------------------------------------------------------------------
# client-gaming.example worked example.
# ---------------------------------------------------------------------------


def test_n7_is_outside_calibration_and_still_computes() -> None:
    result = _run_example()
    assert result.schema["competitor_count"] == 7
    assert result.fixture["competitor_count"] == 7
    assert DiagnosticCode.OUTSIDE_CALIBRATION_RANGE.value in _codes(result)
    assert DiagnosticCode.INSUFFICIENT_COMPETITORS.value not in _codes(result)
    assert len(result.schema["competitors"]) == 7


def test_passthrough_metrics_1_to_7_and_8_match_example() -> None:
    result = _run_example()
    expected = _example_expected()["must_reproduce"]["metrics_by_domain"]
    for domain, row in expected.items():
        got = result.fixture["metrics"][domain]
        assert got["backlinks"] == row["backlinks"]
        assert got["referring_domains"] == row["referring_domains"]
        assert got["url_rating"] == row["url_rating"]
        assert got["domain_rating"] == row["domain_rating"]
        assert got["url_traffic"] == row["url_traffic"]
        assert got["keywords"] == row["keywords"]
        assert got["dofollow_share"] == pytest.approx(row["dofollow_share"] if "dofollow_share" in row else _example_analysis()["metrics"][domain]["dofollow_share"])
        schema = (
            result.schema["client"]["metrics"]
            if domain == "client-gaming.example"
            else next(c["metrics"] for c in result.schema["competitors"] if c["domain"] == domain)
        )
        assert schema["backlinks"]["value"] == row["backlinks"]
        assert schema["dofollow_nofollow"]["available"] is True
        assert "dofollow_nofollow" not in result.schema["averages"]
        assert "dofollow_nofollow" not in result.schema["gaps"]


def test_non_spam_rd_given_when_no_donors() -> None:
    result = _run_example()
    assert result.methods["client-gaming.example"]["referring_domains_non_spam"] == "given_not_computed"
    assert result.fixture["metrics"]["client-gaming.example"]["referring_domains_non_spam"] == 1454
    assert result.given_not_computed["client-gaming.example"]["referring_domains_non_spam"] == 1454


def test_dynamics_f_uses_rd_denominator() -> None:
    result = _run_example()
    expected = _example_expected()["must_reproduce"]
    for domain, row in expected["metrics_by_domain"].items():
        got = result.fixture["metrics"][domain]
        rd = row["referring_domains"]
        growth = row["referring_domains_growth"]
        assert got["dinamika_f"] == pytest.approx(growth / rd)
        assert got["dinamika_f"] == pytest.approx(row["dinamika_f"])
        assert result.methods[domain]["dynamics_f"] == "computed"


def test_non_spam_dynamics_uses_same_denominator_when_computed() -> None:
    classified = {
        "donors": [
            {
                "subject_domain": "client.test",
                "donor_domain": "a.test",
                "primary_category": "crowd",
                "all_categories": ["crowd"],
                "placement": "inner",
                "is_spam": False,
                "is_sitewide": False,
                "confidence": 1,
                "pbn_score": 0,
                "needs_human_review": False,
                "evidence": [],
                "method": "rule",
                "rules_version": "1",
            },
            {
                "subject_domain": "client.test",
                "donor_domain": "b.test",
                "primary_category": "articles",
                "all_categories": ["articles"],
                "placement": "inner",
                "is_spam": True,
                "is_sitewide": False,
                "confidence": 1,
                "pbn_score": 0,
                "needs_human_review": False,
                "evidence": [],
                "method": "rule",
                "rules_version": "1",
            },
        ],
        "donors_year_ago": [
            {
                "subject_domain": "client.test",
                "donor_domain": "old.test",
                "primary_category": "crowd",
                "all_categories": ["crowd"],
                "placement": "inner",
                "is_spam": False,
                "is_sitewide": False,
                "confidence": 1,
                "pbn_score": 0,
                "needs_human_review": False,
                "evidence": [],
                "method": "rule",
                "rules_version": "1",
            }
        ],
    }
    raw = _minimal_raw(
        {
            "domain": "client.test",
            **_metrics(
                referring_domains=10,
                referring_domains_non_spam=1,
                referring_domains_non_spam_year_ago=1,
            ),
        },
        [
            {"domain": "a.com", **_metrics(referring_domains=10, url_traffic=10)},
            {"domain": "b.com", **_metrics(referring_domains=10, url_traffic=10)},
            {"domain": "c.com", **_metrics(referring_domains=10, url_traffic=10)},
        ],
    )
    raw["client"]["metrics"] = {
        "referring_domains_non_spam": {
            "available": True,
            "value": 1,
            "basis": "exact_population",
            "source": "test_declared_exact_population",
        },
        "referring_domains_non_spam_year_ago": {
            "available": True,
            "value": 1,
            "basis": "exact_population",
            "source": "test_declared_exact_population",
        },
    }
    result = analyze(raw, classified)
    ns_growth = result.schema["client"]["metrics"]["referring_domains_non_spam_growth_year"]
    dyn = result.schema["client"]["metrics"]["dynamics_f_non_spam"]
    assert ns_growth["available"] is True
    assert ns_growth["value"] == pytest.approx(1 - 1)  # 1 now - 1 year ago
    # Row 13 divides by referring_domains=10, not by the non-spam value.
    assert dyn["available"] is True
    assert dyn["value"] == pytest.approx(0.0 / 10)


def test_metrics_11_and_13_not_available_without_year_ago_flags() -> None:
    result = _run_example()
    for domain in result.fixture["metrics"]:
        schema = (
            result.schema["client"]["metrics"]
            if domain == result.schema["client"]["domain"]
            else next(c["metrics"] for c in result.schema["competitors"] if c["domain"] == domain)
        )
        row11 = schema["referring_domains_non_spam_growth_year"]
        row13 = schema["dynamics_f_non_spam"]
        assert row11["available"] is False
        assert row11["absence_reason"] == DiagnosticCode.NOT_AVAILABLE.value
        assert row13["available"] is False
        assert row13["absence_reason"] == DiagnosticCode.NOT_AVAILABLE.value
        assert result.fixture["metrics"][domain]["referring_domains_growth_non_spam"] is None
        assert result.fixture["metrics"][domain]["dinamika_f_non_spam"] is None


def test_given_not_computed_copies_human_11_and_13() -> None:
    result = _run_example()
    expected = _example_expected()["must_reproduce"]["metrics_by_domain"]
    for domain, row in expected.items():
        given = result.given_not_computed[domain]
        assert given["referring_domains_growth_non_spam"] == row["referring_domains_growth_non_spam"]
        assert given["dinamika_f_non_spam"] == pytest.approx(row["dinamika_f_non_spam"])
        assert result.methods[domain]["referring_domains_non_spam_growth_year"] == "given_not_computed"
        assert result.methods[domain]["dynamics_f_non_spam"] == "given_not_computed"


def test_growth_9_and_10_are_given_when_year_ago_missing() -> None:
    result = _run_example()
    expected = _example_expected()["must_reproduce"]["metrics_by_domain"]
    for domain, row in expected.items():
        assert result.methods[domain]["links_growth_year"] == "given_not_computed"
        assert result.methods[domain]["referring_domains_growth_year"] == "given_not_computed"
        assert result.fixture["metrics"][domain]["links_growth"] == row["links_growth"]
        assert result.fixture["metrics"][domain]["referring_domains_growth"] == row["referring_domains_growth"]
        # Preserve the sign of negative growth (TZ 5.2).
        if row["links_growth"] < 0:
            assert result.fixture["metrics"][domain]["links_growth"] < 0


def test_averages_and_gaps_for_rows_1_to_7() -> None:
    result = _run_example()
    book = _example_expected()["must_reproduce"]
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
        schema_key = FIXTURE_TO_SCHEMA[key]
        assert result.schema["averages"][schema_key]["value"] == pytest.approx(book["averages"][key])
        assert result.schema["gaps"][schema_key]["value"] == pytest.approx(book["gaps"][key])
        # Gap = competitor mean minus client.
        client = result.fixture["metrics"]["client-gaming.example"][key]
        assert result.fixture["gaps"]["values"][key] == pytest.approx(
            result.fixture["averages"]["values"][key] - client
        )


def test_growth_averages_include_negatives_by_default() -> None:
    result = _run_example()
    book = _example_analysis()
    # The workbook left J9:J14 blank; the algorithm includes negative values.
    assert book["averages"]["values"]["links_growth"] is None
    links = [
        book["metrics"][d]["links_growth"]
        for d in book["competitors"]
    ]
    expected = sum(links) / len(links)
    assert result.fixture["averages"]["values"]["links_growth"] == pytest.approx(expected)
    assert expected != 0
    assert any(v < 0 for v in links)
    rd = [book["metrics"][d]["referring_domains_growth"] for d in book["competitors"]]
    assert result.fixture["averages"]["values"]["referring_domains_growth"] == pytest.approx(
        sum(rd) / len(rd)
    )
    f_values = [book["metrics"][d]["dinamika_f"] for d in book["competitors"]]
    assert result.fixture["averages"]["values"]["dinamika_f"] == pytest.approx(
        sum(f_values) / len(f_values)
    )


def test_workbook_average_type_counts_drops_fixture_exclusions() -> None:
    book = _example_analysis()
    excluded = tuple(book["type_count_averages"]["excluded_competitors"])
    assert WORKBOOK_DROPPED_COMPETITORS == ()
    assert excluded == ("peer-epsilon.example", "peer-zeta.example")
    for key, expected in book["type_count_averages"]["values"].items():
        by_domain = {
            domain: book["type_counts"][domain][key] for domain in book["competitors"]
        }
        got = workbook_average(
            by_domain, excluded_domains=excluded
        )
        assert got == pytest.approx(expected)
    # The algorithm does not reproduce the omission.
    result = _run_example(with_types=True)
    crowd_all = [
        book["type_counts"][d]["crowd"] for d in book["competitors"]
    ]
    assert result.fixture["type_count_averages"]["excluded_competitors"] == []
    assert result.fixture["type_count_averages"]["values"]["crowd"] == pytest.approx(
        sum(crowd_all) / len(crowd_all)
    )
    assert result.fixture["type_count_averages"]["values"]["crowd"] != pytest.approx(
        book["type_count_averages"]["values"]["crowd"]
    )


def test_exclude_negative_growth_parameter() -> None:
    result_all = _run_example(include_negative_growth=True)
    result_pos = _run_example(
        include_negative_growth=False,
        negative_growth=NegativeGrowthMode.EXCLUDE_NEGATIVE,
    )
    book = _example_analysis()
    positives = [
        book["metrics"][d]["links_growth"]
        for d in book["competitors"]
        if book["metrics"][d]["links_growth"] >= 0
    ]
    assert result_pos.schema["averages"]["links_growth_year"]["value"] == pytest.approx(
        sum(positives) / len(positives)
    )
    assert result_all.schema["averages"]["links_growth_year"]["value"] != pytest.approx(
        result_pos.schema["averages"]["links_growth_year"]["value"]
    )


def test_dofollow_never_averaged_or_gapped() -> None:
    result = _run_example()
    assert result.schema["averages"].get("dofollow_nofollow") is None
    assert result.schema["gaps"].get("dofollow_nofollow") is None
    assert result.fixture["averages"]["values"]["dofollow_nofollow"] is None
    assert result.fixture["gaps"]["values"]["dofollow_nofollow"] is None
    assert set(result.schema["averages"]) == set(AVERAGED_SCHEMA)
    assert set(result.schema["gaps"]) == set(AVERAGED_SCHEMA)


def test_site_trust_is_not_emitted() -> None:
    result = _run_example()
    assert "site_trust" in _example_analysis()["metrics"]["client-gaming.example"]
    for domain, row in result.fixture["metrics"].items():
        assert "site_trust" not in row
    dumped = json.dumps(result.schema)
    assert "site_trust" not in dumped
    assert "site_trust" not in json.dumps(result.fixture)


def test_client_excluded_from_mean() -> None:
    result = _run_example()
    client_bl = result.fixture["metrics"]["client-gaming.example"]["backlinks"]
    avg = result.fixture["averages"]["values"]["backlinks"]
    # Including the client would pull the 618171 mean down.
    assert avg != pytest.approx((avg * 7 + client_bl) / 8)
    comps = [result.fixture["metrics"][d]["backlinks"] for d in result.fixture["competitors"]]
    assert avg == pytest.approx(sum(comps) / len(comps))
    assert client_bl not in comps


def test_link_mass_and_missing_forecast_inputs() -> None:
    result = _run_example()
    book = _example_analysis()["forecast_inputs"]
    assert result.fixture["forecast_inputs"]["link_mass_ratio_referring_domains"] == pytest.approx(
        book["link_mass_ratio_referring_domains"]
    )
    assert result.fixture["forecast_inputs"]["link_mass_ratio_non_spam"] == pytest.approx(
        book["link_mass_ratio_non_spam"]
    )
    assert result.schema["forecast_inputs"]["link_mass_ratio"]["value"] == pytest.approx(
        3700 / 6000
    )
    assert result.schema["forecast_inputs"]["link_mass_basis"] == "referring_domains"
    assert result.schema["forecast_inputs"]["age_difference_years"]["available"] is False
    assert result.schema["forecast_inputs"]["age_difference_years"]["absence_reason"] == (
        DiagnosticCode.MISSING_DOMAIN_AGE.value
    )
    assert result.schema["forecast_inputs"]["assortment_ratio"]["available"] is False
    assert result.schema["forecast_inputs"]["assortment_ratio"]["absence_reason"] == (
        DiagnosticCode.MISSING_INDEXED_PAGES.value
    )
    assert DiagnosticCode.MISSING_DOMAIN_AGE.value in _codes(result)
    assert DiagnosticCode.MISSING_INDEXED_PAGES.value in _codes(result)
    assert result.fixture["forecast_inputs"]["age_difference_years"] is None
    assert result.fixture["forecast_inputs"]["assortment_ratio"] is None


def test_type_shares_empty_without_classified() -> None:
    result = _run_example(with_types=False)
    assert result.fixture["type_shares"]["with_spam"]["by_domain"] == {}
    assert result.fixture["type_shares"]["without_spam"]["by_domain"] == {}
    assert result.fixture["type_shares_note"]
    assert DiagnosticCode.NOT_AVAILABLE.value in _codes(result)
    client_cats = result.schema["type_shares"]["with_spam"]["client"]["categories"]
    assert all(cell["count"] == 0 and cell["share"] == 0 for cell in client_cats.values())


def test_type_shares_match_example_on_both_bases() -> None:
    result = _run_example(with_types=True)
    book = _example_analysis()
    for domain, shares in book["type_shares"]["with_spam"]["by_domain"].items():
        got = result.fixture["type_shares"]["with_spam"]["by_domain"][domain]
        for key, value in shares.items():
            assert got[key] == pytest.approx(value), (domain, key)
        assert sum(got.values()) == pytest.approx(1.0)
    for domain, shares in book["type_shares"]["without_spam"]["by_domain"].items():
        got = result.fixture["type_shares"]["without_spam"]["by_domain"][domain]
        for key, value in shares.items():
            assert got[key] == pytest.approx(value), (domain, key)
        assert sum(got.values()) == pytest.approx(1.0)
    client_ns = book["type_shares"]["without_spam"]["by_domain"]["client-gaming.example"]
    assert client_ns["crowd"] == pytest.approx(0.25, abs=5e-3)
    assert client_ns["article"] == pytest.approx(0.543, abs=5e-3)
    assert client_ns["submit"] == pytest.approx(0.15, abs=5e-3)
    assert client_ns["catalog"] == pytest.approx(0.05, abs=5e-3)
    assert client_ns["homepage"] < 0.01


def test_schema_type_keys_map_from_fixture() -> None:
    result = _run_example(with_types=True)
    client = result.schema["type_shares"]["without_spam"]["client"]["categories"]
    book = _example_analysis()["type_shares"]["without_spam"]["by_domain"]["client-gaming.example"]
    assert client["articles"]["share"] == pytest.approx(book["article"])
    assert client["submits"]["share"] == pytest.approx(book["submit"])
    assert client["regional_directory"]["share"] == pytest.approx(book["catalog"])
    # Uncategorized homepage aggregates belong to other.
    assert client["other"]["share"] == pytest.approx(book["homepage"])
    assert client["crowd"]["share"] == pytest.approx(book["crowd"])


def test_both_output_shapes_expose_mapped_keys() -> None:
    result = _run_example()
    for fixture_key, schema_key in FIXTURE_TO_SCHEMA.items():
        assert fixture_key in result.fixture["metrics"]["client-gaming.example"]
        assert schema_key in result.schema["client"]["metrics"]
    assert SCHEMA_TO_FIXTURE["dynamics_f"] == "dinamika_f"
    assert SCHEMA_TO_FIXTURE["links_growth_year"] == "links_growth"


# ---------------------------------------------------------------------------
# Section 3.6 boundary cases.
# ---------------------------------------------------------------------------


def test_insufficient_competitors_still_computes() -> None:
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics()},
        [
            {"domain": "a.com", **_metrics(url_traffic=10)},
            {"domain": "b.com", **_metrics(url_traffic=20)},
        ],
    )
    result = analyze(raw, {})
    assert result.schema["competitor_count"] == 2
    assert DiagnosticCode.INSUFFICIENT_COMPETITORS.value in _codes(result)
    assert result.schema["averages"]["url_traffic"]["value"] == pytest.approx(15)


def test_n_equals_1_accepted() -> None:
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics(url_traffic=5)},
        [{"domain": "a.com", **_metrics(url_traffic=10, referring_domains=4)}],
    )
    result = analyze(raw, {})
    assert result.schema["competitor_count"] == 1
    assert DiagnosticCode.INSUFFICIENT_COMPETITORS.value in _codes(result)
    assert result.schema["gaps"]["url_traffic"]["value"] == pytest.approx(5)


def test_zero_competitor_mean_traffic_is_failed() -> None:
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics(url_traffic=1)},
        [
            {"domain": "a.com", **_metrics(url_traffic=0)},
            {"domain": "b.com", **_metrics(url_traffic=0)},
            {"domain": "d.com", **_metrics(url_traffic=0)},
        ],
    )
    with pytest.raises(ZeroCompetitorMeanError) as exc:
        analyze(raw, {})
    assert exc.value.metric == "url_traffic"
    assert exc.value.result_status is ResultStatus.FAILED


def test_zero_competitor_mean_domains_is_failed() -> None:
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics(referring_domains=0)},
        [
            {"domain": "a.com", **_metrics(referring_domains=0, url_traffic=10)},
            {"domain": "b.com", **_metrics(referring_domains=0, url_traffic=10)},
            {"domain": "d.com", **_metrics(referring_domains=0, url_traffic=10)},
        ],
    )
    with pytest.raises(ZeroCompetitorMeanError) as exc:
        analyze(raw, {})
    assert exc.value.metric == "referring_domains"
    assert exc.value.result_status is ResultStatus.FAILED


def test_client_zero_rd_omits_dynamics_not_zero_over_zero() -> None:
    raw = _minimal_raw(
        {
            "domain": "c.test",
            **_metrics(
                referring_domains=0,
                referring_domains_growth=0,
                referring_domains_growth_non_spam=0,
            ),
        },
        [
            {"domain": "a.com", **_metrics(referring_domains=10, url_traffic=10)},
            {"domain": "b.com", **_metrics(referring_domains=10, url_traffic=10)},
            {"domain": "d.com", **_metrics(referring_domains=10, url_traffic=10)},
        ],
    )
    result = analyze(raw, {})
    dyn = result.schema["client"]["metrics"]["dynamics_f"]
    dyn_ns = result.schema["client"]["metrics"]["dynamics_f_non_spam"]
    assert dyn["available"] is False
    assert dyn["value"] is None
    assert "zero referring domains" in dyn["absence_reason"]
    assert dyn_ns["available"] is False
    assert dyn_ns["value"] is None
    assert result.methods["c.test"]["dynamics_f"] == "omitted"


def test_growth_from_year_ago_snapshot() -> None:
    raw = {
        "run_id": "t",
        "client": {
            "domain": "c.test",
            "metrics": {
                "backlinks": {"available": True, "value": 120},
                "backlinks_year_ago": {"available": True, "value": 100},
                "referring_domains": {"available": True, "value": 20},
                "referring_domains_year_ago": {"available": True, "value": 15},
                "url_rating": {"available": True, "value": 1},
                "domain_rating": {"available": True, "value": 2},
                "organic_traffic": {"available": True, "value": 3},
                "organic_keywords_count": {"available": True, "value": 4},
            },
            "domain_age": {"available": False},
            "indexed_pages": {"available": False},
            "donors": [],
            "top_pages": [],
        },
        "competitors": [
            _schema_competitor("a.com", backlinks=10, rd=5, traffic=8),
            _schema_competitor("b.com", backlinks=10, rd=5, traffic=8),
            _schema_competitor("d.com", backlinks=10, rd=5, traffic=8),
        ],
    }
    result = analyze(raw, {})
    assert result.schema["client"]["metrics"]["links_growth_year"]["value"] == 20
    assert result.schema["client"]["metrics"]["referring_domains_growth_year"]["value"] == 5
    assert result.methods["c.test"]["links_growth_year"] == "computed"
    assert result.schema["client"]["metrics"]["dynamics_f"]["value"] == pytest.approx(5 / 20)


def test_age_difference_and_assortment() -> None:
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics(), "domain_age_years": 2, "indexed_pages": 10},
        [
            {"domain": "a.com", **_metrics(), "domain_age_years": 6, "indexed_pages": 40},
            {"domain": "b.com", **_metrics(), "domain_age_years": 8, "indexed_pages": 20},
            {"domain": "d.com", **_metrics(), "indexed_pages": 30},  # Age unavailable.
        ],
    )
    result = analyze(raw, {})
    # Only a and b enter mean age: 7; difference max(0, 7-2)=5; d is excluded.
    assert result.schema["forecast_inputs"]["age_difference_years"]["value"] == pytest.approx(5)
    assert "d.com" in result.schema["forecast_inputs"]["age_excluded_subjects"]
    assert result.schema["forecast_inputs"]["assortment_ratio"]["value"] == pytest.approx(
        10 / ((40 + 20 + 30) / 3)
    )


def test_fractional_age_mean_and_difference_are_not_rounded_in_analysis() -> None:
    client_age = 1.24
    competitor_ages = (3.14, 5.26, 7.38)
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics(), "domain_age_years": client_age},
        [
            {
                "domain": f"comp-{index}.test",
                **_metrics(),
                "domain_age_years": age,
            }
            for index, age in enumerate(competitor_ages)
        ],
    )

    result = analyze(raw, {})
    exact_mean = sum(competitor_ages) / len(competitor_ages)
    inputs = result.schema["forecast_inputs"]
    assert inputs["average_competitor_age_years"]["value"] == pytest.approx(
        exact_mean
    )
    assert inputs["age_difference_years"]["value"] == pytest.approx(
        exact_mean - client_age
    )


def test_age_difference_floors_at_zero() -> None:
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics(), "domain_age_years": 20},
        [
            {"domain": "a.com", **_metrics(), "domain_age_years": 4},
            {"domain": "b.com", **_metrics(), "domain_age_years": 6},
            {"domain": "d.com", **_metrics(), "domain_age_years": 5},
        ],
    )
    result = analyze(raw, {})
    assert result.schema["forecast_inputs"]["age_difference_years"]["value"] == 0


def test_zero_competitor_mean_indexed_pages_is_failed() -> None:
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics(), "indexed_pages": 10},
        [
            {"domain": "a.com", **_metrics(), "indexed_pages": 0},
            {"domain": "b.com", **_metrics(), "indexed_pages": 0},
            {"domain": "d.com", **_metrics(), "indexed_pages": 0},
        ],
    )
    with pytest.raises(ZeroCompetitorMeanError) as exc:
        analyze(raw, {})
    assert exc.value.metric == "indexed_pages"
    assert exc.value.result_status is ResultStatus.FAILED


def test_zero_non_spam_mean_raises_only_on_selected_basis() -> None:
    raw = _with_exact_ns(
        _minimal_raw(
            {"domain": "c.test", **_metrics()},
            [
                {"domain": "a.com", **_metrics()},
                {"domain": "b.com", **_metrics()},
                {"domain": "d.com", **_metrics()},
            ],
        ),
        client_ns=40,
        competitor_ns=0,
    )
    result = analyze(raw, {}, link_mass_basis="referring_domains")
    inputs = result.schema["forecast_inputs"]
    ns_avg = result.schema["averages"]["referring_domains_non_spam"]
    assert ns_avg["available"] is True
    assert ns_avg["value"] == 0.0
    assert inputs["link_mass_basis"] == "referring_domains"
    assert inputs["link_mass_ratio"]["available"] is True
    assert inputs["link_mass_ratio"]["value"] == pytest.approx(1.0)
    assert result.fixture["forecast_inputs"]["link_mass_ratio_non_spam"] is None

    with pytest.raises(ZeroCompetitorMeanError) as exc:
        analyze(raw, {}, link_mass_basis="referring_domains_non_spam")
    assert exc.value.metric == "referring_domains_non_spam"
    assert exc.value.result_status is ResultStatus.FAILED


def test_indexed_pages_zero_mean_precedes_non_spam_zero_mean() -> None:
    raw = _with_exact_ns(
        _minimal_raw(
            {"domain": "c.test", **_metrics(), "indexed_pages": 10},
            [
                {"domain": "a.com", **_metrics(), "indexed_pages": 0},
                {"domain": "b.com", **_metrics(), "indexed_pages": 0},
                {"domain": "d.com", **_metrics(), "indexed_pages": 0},
            ],
        ),
        client_ns=40,
        competitor_ns=0,
    )
    with pytest.raises(ZeroCompetitorMeanError) as exc:
        analyze(raw, {}, link_mass_basis="referring_domains_non_spam")
    assert exc.value.metric == "indexed_pages"


def test_missing_client_pages_zero_competitor_pages_does_not_raise() -> None:
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics()},
        [
            {"domain": "a.com", **_metrics(), "domain_age_years": 5, "indexed_pages": 0},
            {"domain": "b.com", **_metrics(), "domain_age_years": 6, "indexed_pages": 0},
            {"domain": "d.com", **_metrics(), "domain_age_years": 7, "indexed_pages": 0},
        ],
    )
    result = analyze(raw, {})
    inputs = result.schema["forecast_inputs"]
    assert inputs["average_competitor_indexed_pages"]["available"] is True
    assert inputs["average_competitor_indexed_pages"]["value"] == 0.0
    assert inputs["assortment_ratio"]["available"] is False
    assert inputs["average_competitor_age_years"]["available"] is False
    assert inputs["average_competitor_age_years"]["absence_reason"] == (
        DiagnosticCode.MISSING_DOMAIN_AGE.value
    )


def test_missing_age_diagnostics_precede_missing_pages_and_keep_subject_order() -> None:
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics()},
        [
            {"domain": "a.com", **_metrics()},
            {"domain": "b.com", **_metrics()},
            {"domain": "d.com", **_metrics()},
        ],
    )
    result = analyze(raw, {})
    age_code = DiagnosticCode.MISSING_DOMAIN_AGE.value
    pages_code = DiagnosticCode.MISSING_INDEXED_PAGES.value
    forecast_diags = [
        item
        for item in result.diagnostics
        if item["code"] in {age_code, pages_code}
    ]
    assert [item["code"] for item in forecast_diags] == [age_code, pages_code]
    assert forecast_diags[0]["detail"] == (
        "age missing; excluded from the mean, zero is not substituted (TZ 3.6)"
    )
    assert forecast_diags[0]["subjects"] == ["a.com", "b.com", "d.com", "c.test"]
    assert forecast_diags[1]["detail"] == (
        "K_assortment will be 1 in module 5 (TZ 3.6)"
    )
    assert forecast_diags[1]["subjects"] == ["a.com", "b.com", "d.com", "c.test"]
    assert result.schema["forecast_inputs"]["age_excluded_subjects"] == [
        "a.com",
        "b.com",
        "d.com",
        "c.test",
    ]


def test_client_age_present_without_competitor_ages_is_unavailable() -> None:
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics(), "domain_age_years": 2},
        [
            {"domain": "a.com", **_metrics()},
            {"domain": "b.com", **_metrics()},
            {"domain": "d.com", **_metrics()},
        ],
    )
    result = analyze(raw, {})
    inputs = result.schema["forecast_inputs"]
    assert inputs["age_difference_years"]["available"] is False
    assert inputs["average_competitor_age_years"]["available"] is False
    assert inputs["client_age_years"]["available"] is True
    assert inputs["client_age_years"]["value"] == 2.0
    assert inputs["age_excluded_subjects"] == ["a.com", "b.com", "d.com"]
    age_diags = [
        item
        for item in result.diagnostics
        if item["code"] == DiagnosticCode.MISSING_DOMAIN_AGE.value
    ]
    assert len(age_diags) == 1
    assert age_diags[0]["detail"] == "no competitor age left to average"
    assert age_diags[0]["subjects"] == ["a.com", "b.com", "d.com"]


def test_partial_competitor_age_and_pages_exclusions_keep_details_and_order() -> None:
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics(), "domain_age_years": 2, "indexed_pages": 10},
        [
            {"domain": "a.com", **_metrics(), "domain_age_years": 6, "indexed_pages": 40},
            {"domain": "b.com", **_metrics(), "indexed_pages": 20},
            {"domain": "d.com", **_metrics(), "domain_age_years": 8},
        ],
    )
    result = analyze(raw, {})
    inputs = result.schema["forecast_inputs"]
    assert inputs["age_difference_years"]["value"] == pytest.approx(5)
    assert inputs["average_competitor_age_years"]["value"] == pytest.approx(7)
    assert inputs["assortment_ratio"]["value"] == pytest.approx(10 / 30)
    assert inputs["age_excluded_subjects"] == ["b.com"]
    age_code = DiagnosticCode.MISSING_DOMAIN_AGE.value
    pages_code = DiagnosticCode.MISSING_INDEXED_PAGES.value
    forecast_diags = [
        item
        for item in result.diagnostics
        if item["code"] in {age_code, pages_code}
    ]
    assert [item["code"] for item in forecast_diags] == [age_code, pages_code]
    assert forecast_diags[0]["detail"] == "excluded from age mean"
    assert forecast_diags[0]["subjects"] == ["b.com"]
    assert forecast_diags[1]["detail"] == "excluded from indexed-page mean"
    assert forecast_diags[1]["subjects"] == ["d.com"]


def test_dr_histogram_from_raw_donors() -> None:
    donors = [
        {"url_from": "https://x.test/", "root_name_source": "x.test", "domain_rating_source": 5},
        {"url_from": "https://y.test/", "root_name_source": "y.test", "domain_rating_source": 15},
        {"url_from": "https://z.test/", "root_name_source": "z.test", "domain_rating_source": 100},
    ]
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics(), "donors": donors},
        [
            {"domain": "a.com", **_metrics()},
            {"domain": "b.com", **_metrics()},
            {"domain": "d.com", **_metrics()},
        ],
    )
    result = analyze(raw, {})
    buckets = result.schema["dr_distribution"]["client"]["buckets"]
    assert buckets[0]["dr_min"] == 0
    assert buckets[0]["count"] == 1
    assert buckets[1]["count"] == 1
    assert buckets[-1]["count"] == 1
    assert buckets[-1]["dr_max"] == 100
    assert sum(b["share"] for b in buckets) == pytest.approx(1.0)


def test_dr_empty_when_no_donor_ratings() -> None:
    result = _run_example()
    buckets = result.schema["dr_distribution"]["client"]["buckets"]
    assert buckets
    assert all(b["count"] == 0 for b in buckets)
    assert any(d.get("metric") == "dr_distribution" for d in result.diagnostics)


def test_anomalous_competitor_flagged_not_dropped() -> None:
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics(url_traffic=1)},
        [
            {"domain": "a.com", **_metrics(url_traffic=10, referring_domains=10)},
            {"domain": "b.com", **_metrics(url_traffic=10, referring_domains=10)},
            {"domain": "huge.com", **_metrics(url_traffic=1000, referring_domains=1000, keywords=1000)},
        ],
    )
    result = analyze(raw, {})
    flagged = {c["domain"]: c["anomalous"] for c in result.schema["competitors"]}
    assert flagged["huge.com"] is True
    assert flagged["a.com"] is False
    assert DiagnosticCode.ANOMALOUS_COMPETITOR.value in _codes(result)
    # The anomalous value still enters the mean.
    assert result.schema["averages"]["url_traffic"]["value"] == pytest.approx(
        (10 + 10 + 1000) / 3
    )


def test_anomalous_detail_names_only_flagged_competitors() -> None:
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics(url_traffic=1)},
        [
            {"domain": "a.com", **_metrics(url_traffic=10, referring_domains=10, keywords=10)},
            {"domain": "b.com", **_metrics(url_traffic=10, referring_domains=10, keywords=10)},
            {"domain": "single.com", **_metrics(url_traffic=10, referring_domains=10, keywords=1000)},
            {"domain": "huge.com", **_metrics(url_traffic=1000, referring_domains=1000, keywords=10)},
        ],
    )
    result = analyze(raw, {})
    flagged = {c["domain"]: c["anomalous"] for c in result.schema["competitors"]}
    assert flagged["huge.com"] is True
    assert flagged["single.com"] is False
    details = [
        item.get("detail") or ""
        for item in result.diagnostics
        if item.get("code") == DiagnosticCode.ANOMALOUS_COMPETITOR.value
    ]
    assert details
    text = " ".join(details)
    assert "huge.com" in text
    assert "single.com" not in text
    subjects = [
        item.get("subjects") or []
        for item in result.diagnostics
        if item.get("code") == DiagnosticCode.ANOMALOUS_COMPETITOR.value
    ]
    assert subjects
    assert "huge.com" in subjects[0]
    assert "single.com" not in subjects[0]


def test_anomalous_detail_keeps_every_flagged_competitor_when_long() -> None:
    raw = _minimal_raw(
        {"domain": "client.test", **_metrics(url_traffic=1)},
        [
            {"domain": "s1.com", **_metrics(backlinks=10, referring_domains=10, url_rating=10, domain_rating=10, url_traffic=1000, keywords=1000)},
            {"domain": "s2.com", **_metrics(backlinks=10, referring_domains=10, url_rating=10, domain_rating=10, url_traffic=1000, keywords=1000)},
            {"domain": "s3.com", **_metrics(backlinks=10, referring_domains=10, url_rating=10, domain_rating=10, url_traffic=1000, keywords=1000)},
            {"domain": "l1.com", **_metrics(backlinks=1000, referring_domains=1000, url_rating=1000, domain_rating=1000, url_traffic=1000, keywords=1000)},
            {"domain": "l2.com", **_metrics(backlinks=1000, referring_domains=1000, url_rating=1000, domain_rating=1000, url_traffic=1000, keywords=1000)},
            {"domain": "late.com", **_metrics(backlinks=1000, referring_domains=1000, url_rating=1000, domain_rating=1000, url_traffic=10, keywords=10)},
        ],
    )
    result = analyze(raw, {})
    flagged = {c["domain"]: c["anomalous"] for c in result.schema["competitors"]}
    assert flagged["s1.com"] is True
    assert flagged["s2.com"] is True
    assert flagged["s3.com"] is True
    assert flagged["late.com"] is True
    details = [
        item.get("detail") or ""
        for item in result.diagnostics
        if item.get("code") == DiagnosticCode.ANOMALOUS_COMPETITOR.value
    ]
    assert details
    text = " ".join(details)
    for domain in ("s1.com", "s2.com", "s3.com", "late.com"):
        assert domain in text
    subjects = [
        item.get("subjects") or []
        for item in result.diagnostics
        if item.get("code") == DiagnosticCode.ANOMALOUS_COMPETITOR.value
    ]
    assert set(subjects[0]) == {"s1.com", "s2.com", "s3.com", "late.com"}


def test_section_url_reduced_to_domain() -> None:
    raw = _minimal_raw(
        {"domain": "https://client.test/blog", **_metrics()},
        [
            {"domain": "https://a.com/casino", **_metrics()},
            {"domain": "b.com", **_metrics()},
            {"domain": "d.com", **_metrics()},
        ],
    )
    result = analyze(raw, {})
    assert result.schema["client"]["domain"] == "client.test"
    assert result.schema["client"]["input_host"] == "https://client.test/blog"
    assert result.schema["competitors"][0]["domain"] == "a.com"
    assert result.schema["competitors"][0]["input_host"] == "https://a.com/casino"


def test_type_shares_from_classified_donors_renormalize() -> None:
    def donor(subject: str, name: str, cat: str, spam: bool = False) -> dict:
        return {
            "subject_domain": subject,
            "donor_domain": name,
            "primary_category": cat,
            "all_categories": [cat],
            "placement": "inner",
            "is_spam": spam,
            "is_sitewide": False,
            "confidence": 1,
            "pbn_score": 0,
            "needs_human_review": False,
            "evidence": [],
            "method": "rule",
            "rules_version": "1",
        }

    classified = {
        "donors": [
            donor("c.test", "1.test", "crowd"),
            donor("c.test", "2.test", "crowd"),
            donor("c.test", "3.test", "articles"),
            donor("c.test", "4.test", "articles", spam=True),
        ]
    }
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics(referring_domains=4, referring_domains_non_spam=3)},
        [
            {"domain": "a.com", **_metrics()},
            {"domain": "b.com", **_metrics()},
            {"domain": "d.com", **_metrics()},
        ],
    )
    raw["client"]["metrics"] = {
        "referring_domains_non_spam": {
            "available": True,
            "value": 3,
            "basis": "exact_population",
            "source": "test_declared_exact_population",
        }
    }
    result = analyze(raw, classified)
    with_spam = result.fixture["type_shares"]["with_spam"]["by_domain"]["c.test"]
    without = result.fixture["type_shares"]["without_spam"]["by_domain"]["c.test"]
    # D3: the showcase keeps every donor in its own primary category, so the
    # spam-marked articles donor is still an articles donor. Spam is a separate
    # overlay over the same four-donor denominator, not a seventh category.
    assert with_spam["crowd"] == pytest.approx(2 / 4)
    assert with_spam["article"] == pytest.approx(2 / 4)
    assert with_spam["spam"] == pytest.approx(1 / 4)
    schema_with = result.schema["type_shares"]["with_spam"]["client"]
    assert schema_with["categories"]["crowd"] == {"count": 2, "share": pytest.approx(2 / 4)}
    assert schema_with["categories"]["articles"] == {"count": 2, "share": pytest.approx(2 / 4)}
    assert schema_with["spam"] == {"count": 1, "share": pytest.approx(1 / 4)}
    assert sum(
        schema_with["categories"][key]["share"] for key in SCHEMA_CATEGORIES
    ) == pytest.approx(1.0)
    # The tariff basis is unchanged: spam donors are excluded and the rest renormalised.
    assert without["crowd"] == pytest.approx(2 / 3)
    assert without["article"] == pytest.approx(1 / 3)
    assert "spam" not in without
    assert result.schema["client"]["metrics"]["referring_domains_non_spam"]["value"] == 3
    assert result.methods["c.test"]["referring_domains_non_spam"] == "given_not_computed"


def test_showcase_homepage_overlay_counts_spam_marked_homepage_donor() -> None:
    """Showcase homepage is an overlay: spam homepage still counts, inner does not.

    Falsifier: dropping ``out["homepage"] += 1`` in ``_showcase_counts_from_donors``
    zeroes ``fixture.type_shares.with_spam`` homepage while the tariff
    ``without_spam`` homepage from non-spam homepage donors stays intact.
    """

    def donor(
        name: str,
        cat: str,
        *,
        spam: bool = False,
        placement: str = "inner",
    ) -> dict:
        return {
            "subject_domain": "c.test",
            "donor_domain": name,
            "primary_category": cat,
            "all_categories": [cat],
            "placement": placement,
            "is_spam": spam,
            "is_sitewide": False,
            "confidence": 1,
            "pbn_score": 0,
            "needs_human_review": False,
            "evidence": [],
            "method": "rule",
            "rules_version": "1",
        }

    classified = {
        "donors": [
            donor("home-spam.test", "crowd", spam=True, placement="homepage"),
            donor("home-clean.test", "articles", placement="homepage"),
            donor("inner.test", "crowd"),
        ]
    }
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics(referring_domains=3, referring_domains_non_spam=2)},
        [
            {"domain": "a.com", **_metrics()},
            {"domain": "b.com", **_metrics()},
            {"domain": "d.com", **_metrics()},
        ],
    )
    raw["client"]["metrics"] = {
        "referring_domains_non_spam": {
            "available": True,
            "value": 2,
            "basis": "exact_population",
            "source": "test_declared_exact_population",
        }
    }
    result = analyze(raw, classified)
    with_spam = result.fixture["type_shares"]["with_spam"]["by_domain"]["c.test"]
    without = result.fixture["type_shares"]["without_spam"]["by_domain"]["c.test"]
    schema_with = result.schema["type_shares"]["with_spam"]["client"]
    schema_without = result.schema["type_shares"]["without_spam"]["client"]

    assert with_spam["homepage"] == pytest.approx(2 / 3)
    assert with_spam["spam"] == pytest.approx(1 / 3)
    assert with_spam["crowd"] == pytest.approx(2 / 3)
    assert with_spam["article"] == pytest.approx(1 / 3)
    assert schema_with["categories"]["crowd"] == {"count": 2, "share": pytest.approx(2 / 3)}
    assert schema_with["categories"]["articles"] == {"count": 1, "share": pytest.approx(1 / 3)}
    assert schema_with["spam"] == {"count": 1, "share": pytest.approx(1 / 3)}
    assert "homepage" not in schema_with["categories"]
    assert sum(
        schema_with["categories"][key]["share"] for key in SCHEMA_CATEGORIES
    ) == pytest.approx(1.0)

    # The tariff basis sells each non-spam donor once: home-clean is already an
    # article, so it is not sold again as homepage and the shares sum to 1.
    assert without["homepage"] == pytest.approx(0.0)
    assert without["crowd"] == pytest.approx(1 / 2)
    assert without["article"] == pytest.approx(1 / 2)
    assert sum(without.values()) == pytest.approx(1.0)
    assert "spam" not in without
    assert schema_without["categories"]["crowd"] == {"count": 1, "share": pytest.approx(1 / 2)}
    assert schema_without["categories"]["articles"] == {"count": 1, "share": pytest.approx(1 / 2)}
    assert "spam" not in schema_without


def test_other_share_warning() -> None:
    classified = {
        "type_counts": {
            "c.test": {"other": 3, "crowd": 1, "spam": 0},
            "a.com": {"crowd": 4, "spam": 0},
            "b.com": {"crowd": 4, "spam": 0},
            "d.com": {"crowd": 4, "spam": 0},
        }
    }
    raw = _minimal_raw(
        {"domain": "c.test", **_metrics(referring_domains=4, referring_domains_non_spam=4)},
        [
            {"domain": "a.com", **_metrics(referring_domains=4, referring_domains_non_spam=4)},
            {"domain": "b.com", **_metrics(referring_domains=4, referring_domains_non_spam=4)},
            {"domain": "d.com", **_metrics(referring_domains=4, referring_domains_non_spam=4)},
        ],
    )
    result = analyze(raw, classified)
    assert DiagnosticCode.OTHER_SHARE_ABOVE_THRESHOLD.value in _codes(result)


def test_non_spam_basis_for_link_mass() -> None:
    result = _run_example(link_mass_basis="referring_domains_non_spam")
    assert result.schema["forecast_inputs"]["link_mass_basis"] == "referring_domains_non_spam"
    assert result.schema["forecast_inputs"]["link_mass_ratio"]["value"] == pytest.approx(
        1454 / 2519.571429
    )


def test_no_competitors_rejected() -> None:
    raw = {"client": {"domain": "c.test"}, "competitors": [], "domains": {}}
    result = analyze(raw, {})
    assert result.schema["competitor_count"] == 0
    assert DiagnosticCode.INSUFFICIENT_COMPETITORS.value in _codes(result)


def test_client_referring_domains_above_calibration_warns() -> None:
    competitors = [
        {"domain": "a.com", **_metrics(referring_domains=1200)},
        {"domain": "b.com", **_metrics(referring_domains=1300)},
        {"domain": "d.com", **_metrics(referring_domains=1400)},
    ]
    at_limit = analyze(
        _minimal_raw(
            {"domain": "c.test", **_metrics(referring_domains=1000)},
            competitors,
        ),
        {},
    )
    above_limit = analyze(
        _minimal_raw(
            {"domain": "c.test", **_metrics(referring_domains=1001)},
            competitors,
        ),
        {},
    )

    code = DiagnosticCode.OUTSIDE_CALIBRATION_RANGE.value
    assert code not in _codes(at_limit)
    assert code in _codes(above_limit)
    assert any(
        item["code"] == code and "client referring_domains=1001" in item["detail"]
        for item in above_limit.diagnostics
    )


def test_schema_and_fixture_accessors() -> None:
    result = _run_example()
    assert result.to_schema() is result.schema
    assert result.to_fixture() is result.fixture
    assert result.schema["schema_version"] == "1.0.0"
    assert "produced_at" in result.schema


def _schema_competitor(domain: str, *, backlinks: float, rd: float, traffic: float) -> dict:
    return {
        "domain": domain,
        "metrics": {
            "backlinks": {"available": True, "value": backlinks},
            "referring_domains": {"available": True, "value": rd},
            "url_rating": {"available": True, "value": 1},
            "domain_rating": {"available": True, "value": 1},
            "organic_traffic": {"available": True, "value": traffic},
            "organic_keywords_count": {"available": True, "value": 1},
        },
        "domain_age": {"available": False},
        "indexed_pages": {"available": False},
        "donors": [],
        "top_pages": [],
    }
