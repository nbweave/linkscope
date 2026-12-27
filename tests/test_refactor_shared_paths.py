"""Regression cases for the shared sample-count, worksheet and cluster paths."""

from __future__ import annotations

from copy import deepcopy

import pytest
from openpyxl import Workbook

from linkscope.analysis.constants import SCHEMA_CATEGORIES
from linkscope.analysis.type_shares import _count_donors, _type_shares
from linkscope.modules.classify import _build_clusters, _cluster_keys, _pbn_feature_map
from linkscope.reporting.comparison import render_analysis, render_offer
from linkscope.reporting.contracts import (
    ANALYSIS_METRIC_ROWS,
    OFFER_FIRST_METRIC_ROW,
    OFFER_METRIC_ROWS,
)
from tests.test_report import make_contracts


@pytest.mark.parametrize("include_spam", [False, True])
def test_missing_subject_and_empty_sample_remain_distinct(include_spam):
    rows = [{"subject_domain": "client.example", "donor_domain": ""}]
    assert _count_donors("absent.example", rows, include_spam=include_spam) is None
    assert _count_donors("client.example", rows, include_spam=include_spam) == {
        key: 0 for key in (*SCHEMA_CATEGORIES, "spam", "homepage")
    }


@pytest.mark.parametrize("include_spam", [False, True])
def test_first_donor_wins_and_spam_is_a_showcase_overlay(include_spam):
    first = {
        "subject_domain": "client.example",
        "donor_domain": "donor.example",
        "primary_category": "articles",
        "is_spam": True,
        "placement": "homepage",
    }
    duplicate = {**first, "primary_category": "crowd", "is_spam": False}
    rows = [first, duplicate]
    before = deepcopy(rows)
    counts = _count_donors("client.example", rows, include_spam=include_spam)
    assert counts["spam"] == 1
    assert counts["articles"] == counts["homepage"] == int(include_spam)
    assert counts["crowd"] == 0
    assert rows == before


def test_aggregate_spam_has_unknown_primary_type_not_a_saleable_type():
    types = {"client.example": {"articles": 2, "spam": 3}}
    schema, fixture = _type_shares("client.example", [], types, [], empty=False)
    showcase = schema["with_spam"]["client"]
    tariff = schema["without_spam"]["client"]
    assert showcase["categories"]["articles"] == {"count": 2, "share": 2 / 5}
    assert showcase["categories"]["other"] == {"count": 3, "share": 3 / 5}
    assert showcase["spam"] == {"count": 3, "share": 3 / 5}
    assert tariff["categories"]["articles"] == {"count": 2, "share": 1.0}
    assert list(schema) == list(fixture) == ["with_spam", "without_spam"]
    assert types == {"client.example": {"articles": 2, "spam": 3}}


@pytest.mark.parametrize("alias,value", [("rdap_registrant", 0), ("adsense_id", False)])
def test_cluster_aliases_keep_falsy_values_only_with_reviewed_scope(alias, value):
    kind = "whois" if alias == "rdap_registrant" else "analytics"
    scope = "registrant" if kind == "whois" else "owner_account"
    assert _cluster_keys({alias: value})[kind] is None
    assert _cluster_keys({alias: value, alias + "_scope": scope})[kind] == str(value)
    for unqualified in (None, "shared_service", "privacy_proxy", "generic", "unknown"):
        rows = [{"root_name_source": f"donor-{index}.example", alias: value,
                 alias + "_scope": unqualified} for index in range(2)]
        assert _cluster_keys(rows[0])[kind] is None
        assert _build_clusters(rows)[kind] == {}
    qualified = [{"root_name_source": f"donor-{index}.example", alias: value,
                  alias + "_scope": scope} for index in range(2)]
    assert _build_clusters(qualified)[kind] == {str(value): {"donor-0.example", "donor-1.example"}}


@pytest.mark.parametrize("explicit", [0, False, 0.25, 1])
def test_cluster_inference_never_overwrites_an_explicit_feature(explicit):
    rows = [{"root_name_source": f"donor-{i}.example", "ip_source": "shared"} for i in range(4)]
    clusters = _build_clusters(rows)
    representative = {**rows[0], "shared_ip_cclass_cluster": explicit}
    features = _pbn_feature_map(representative, "donor-0.example", clusters)
    assert features["shared_ip_cclass_cluster"] is explicit
    assert _pbn_feature_map(rows[0], "absent.example", clusters) == {}


@pytest.mark.parametrize("n", [3, 4, 5, 6])
@pytest.mark.parametrize("available", [False, True])
def test_shared_metric_writer_keeps_distinct_offer_and_analysis_formats(n, available):
    analysis, tariffs, _forecast, _plan = make_contracts(n)
    analysis["client"]["metrics"]["dynamics_f"] = {
        "available": available,
        "value": 0 if available else None,
    }
    wb = Workbook()
    offer = render_offer(wb, analysis, tariffs, {}, [])
    details = render_analysis(wb, analysis)
    row = 2 + next(
        i for i, (_label, key, _) in enumerate(ANALYSIS_METRIC_ROWS) if key == "dynamics_f"
    )
    assert offer["B12"].number_format == "0.00%"
    assert details.cell(row, 2).number_format == ("0.00%" if available else "General")
    assert offer.cell(3, n + 3).number_format == "#,##0"
    # Counted rows show whole links on both sheets; the analysis sheet keeps its
    # two-decimal summary precision on the metrics that are not counts.
    assert details.cell(2, n + 3).number_format == "#,##0"
    traffic_row = 2 + next(
        i for i, (_label, key, _) in enumerate(ANALYSIS_METRIC_ROWS) if key == "url_traffic"
    )
    assert details.cell(traffic_row, n + 3).number_format == "#,##0"
    # Offer metric-row floor is 30; analysis is 32. Short labels keep the floor.
    offer_heights = [
        offer.row_dimensions[OFFER_FIRST_METRIC_ROW + i].height
        for i in range(len(OFFER_METRIC_ROWS))
    ]
    analysis_heights = [
        details.row_dimensions[2 + i].height for i in range(len(ANALYSIS_METRIC_ROWS))
    ]
    assert offer_heights == [30.0, 30.0, 30.0, 30.0, 32.0, 30.0, 32.0, 30.0, 30.0]
    assert analysis_heights == [
        32.0,
        32.0,
        32.0,
        32.0,
        32.0,
        32.0,
        32.0,
        32.0,
        32.0,
        32.0,
        32.0,
        32.0,
        48.0,
    ]
    assert offer.row_dimensions[OFFER_FIRST_METRIC_ROW].height != details.row_dimensions[2].height


def test_engine_and_comparison_keep_historical_binding_identities():
    """Names historically importable from the split modules still resolve to owners."""
    import math
    import statistics

    from openpyxl.chart import BarChart, Reference

    from linkscope.analysis import constants as analysis_constants
    from linkscope.analysis import diagnostics as analysis_diagnostics
    from linkscope.analysis import engine as analysis_engine
    from linkscope.analysis import forecast_inputs
    from linkscope.analysis import metrics as analysis_metrics
    from linkscope.analysis import models as analysis_models
    from linkscope.analysis import serialization as analysis_serialization
    from linkscope.analysis import subjects as analysis_subjects
    from linkscope.analysis import type_shares as analysis_type_shares
    from linkscope.constants import MAX_COMPETITORS, MIN_COMPETITORS
    from linkscope.pipeline.status import DiagnosticCode
    from linkscope.reporting import comparison as reporting_comparison
    from linkscope.reporting import contracts as reporting_contracts
    from linkscope.reporting import dr_distribution
    from linkscope.reporting import errors as reporting_errors
    from linkscope.reporting import type_shares as reporting_type_shares

    aliases = (
        (analysis_engine, "statistics", statistics),
        (analysis_engine, "MAX_COMPETITORS", MAX_COMPETITORS),
        (analysis_engine, "MIN_COMPETITORS", MIN_COMPETITORS),
        (analysis_engine, "DiagnosticCode", DiagnosticCode),
        (analysis_engine, "ANOMALY_FACTOR", analysis_constants.ANOMALY_FACTOR),
        (analysis_engine, "ANOMALY_LEVEL_KEYS", analysis_constants.ANOMALY_LEVEL_KEYS),
        (analysis_engine, "AVERAGED_SCHEMA", analysis_constants.AVERAGED_SCHEMA),
        (analysis_engine, "FIXTURE_TYPE_KEYS", analysis_constants.FIXTURE_TYPE_KEYS),
        (analysis_engine, "GROWTH_SCHEMA", analysis_constants.GROWTH_SCHEMA),
        (analysis_engine, "OTHER_SHARE_THRESHOLD", analysis_constants.OTHER_SHARE_THRESHOLD),
        (analysis_engine, "SCHEMA_CATEGORIES", analysis_constants.SCHEMA_CATEGORIES),
        (analysis_engine, "SCHEMA_TO_FIXTURE", analysis_constants.SCHEMA_TO_FIXTURE),
        (analysis_engine, "SCHEMA_VERSION", analysis_constants.SCHEMA_VERSION),
        (analysis_engine, "THIRTEEN_FIXTURE", analysis_constants.THIRTEEN_FIXTURE),
        (analysis_engine, "ZeroCompetitorMeanError", analysis_models.ZeroCompetitorMeanError),
        (analysis_engine, "workbook_average", analysis_models.workbook_average),
        (analysis_engine, "_FIXTURE_CAT_TO_SCHEMA", analysis_constants._FIXTURE_CAT_TO_SCHEMA),
        (analysis_engine, "_SubjectIn", analysis_subjects._SubjectIn),
        (analysis_engine, "_as_number", analysis_subjects._as_number),
        (analysis_engine, "_analyze_subject", analysis_metrics._analyze_subject),
        (analysis_engine, "_non_spam_rd_metric", analysis_metrics._non_spam_rd_metric),
        (analysis_engine, "_record_year_growth", analysis_metrics._record_year_growth),
        (analysis_engine, "_non_spam_growth_metric", analysis_metrics._non_spam_growth_metric),
        (analysis_engine, "_dynamics_pair", analysis_metrics._dynamics_pair),
        (analysis_engine, "_scalar", analysis_metrics._scalar),
        (analysis_engine, "_year_growth", analysis_metrics._year_growth),
        (analysis_engine, "_dofollow_metric", analysis_metrics._dofollow_metric),
        (analysis_engine, "_is_anomalous", analysis_metrics._is_anomalous),
        (analysis_engine, "_histogram", analysis_metrics._histogram),
        (analysis_engine, "_bucket_index", analysis_metrics._bucket_index),
        (analysis_engine, "_non_spam_from_type_counts", analysis_type_shares._non_spam_from_type_counts),
        (analysis_engine, "_subject_type_counts", analysis_type_shares._subject_type_counts),
        (analysis_engine, "_donor_subject", analysis_type_shares._donor_subject),
        (analysis_engine, "_other_share_of", analysis_type_shares._other_share_of),
        (analysis_engine, "_fixture_shares", analysis_type_shares._fixture_shares),
        (analysis_engine, "_schema_shares", analysis_type_shares._schema_shares),
        (analysis_engine, "_average_category_shares", analysis_type_shares._average_category_shares),
        (
            analysis_engine,
            "_algorithm_type_count_averages",
            analysis_type_shares._algorithm_type_count_averages,
        ),
        (analysis_engine, "_fixture_type_count", analysis_type_shares._fixture_type_count),
        (analysis_engine, "_to_fixture_type_counts", analysis_type_shares._to_fixture_type_counts),
        (analysis_engine, "_coerce_type_counts", analysis_type_shares._coerce_type_counts),
        (
            analysis_engine,
            "_partition_competitor_metric",
            forecast_inputs._partition_competitor_metric,
        ),
        (analysis_engine, "_forecast_age_block", forecast_inputs._forecast_age_block),
        (analysis_engine, "_forecast_pages_block", forecast_inputs._forecast_pages_block),
        (analysis_engine, "_forecast_link_mass_block", forecast_inputs._forecast_link_mass_block),
        (analysis_engine, "_to_fixture_metrics", analysis_serialization._to_fixture_metrics),
        (
            analysis_engine,
            "_to_fixture_average_values",
            analysis_serialization._to_fixture_average_values,
        ),
        (analysis_engine, "_format_dofollow", analysis_serialization._format_dofollow),
        (analysis_engine, "_metric_value", analysis_models._metric_value),
        (analysis_engine, "_mv", analysis_models._mv),
        (analysis_engine, "_diag", analysis_diagnostics._diag),
        (reporting_comparison, "math", math),
        (reporting_comparison, "BarChart", BarChart),
        (reporting_comparison, "Reference", Reference),
        (reporting_comparison, "DR_ATTRIBUTION_TEXT", reporting_contracts.DR_ATTRIBUTION_TEXT),
        (reporting_comparison, "DR_ATTRIBUTION_URL", reporting_contracts.DR_ATTRIBUTION_URL),
        (reporting_comparison, "DR_TABLE_HEADERS", reporting_contracts.DR_TABLE_HEADERS),
        (
            reporting_comparison,
            "SHEET_TYPE_SHARES_SHOWCASE",
            reporting_contracts.SHEET_TYPE_SHARES_SHOWCASE,
        ),
        (
            reporting_comparison,
            "SHEET_TYPE_SHARES_TARIFF",
            reporting_contracts.SHEET_TYPE_SHARES_TARIFF,
        ),
        (reporting_comparison, "TYPE_SHARE_KEYS", reporting_contracts.TYPE_SHARE_KEYS),
        (reporting_comparison, "ReportError", reporting_errors.ReportError),
        (reporting_comparison, "_bucket_edges", dr_distribution._bucket_edges),
        (reporting_comparison, "_comparative_dr_subjects", dr_distribution._comparative_dr_subjects),
        (reporting_comparison, "_add_dr_share_chart", dr_distribution._add_dr_share_chart),
        (reporting_comparison, "_type_share_basis", reporting_type_shares._type_share_basis),
        (reporting_comparison, "_share_cell", reporting_type_shares._share_cell),
        (
            reporting_comparison,
            "_write_type_share_headers",
            reporting_type_shares._write_type_share_headers,
        ),
        (
            reporting_comparison,
            "_write_type_share_sample_note",
            reporting_type_shares._write_type_share_sample_note,
        ),
    )
    for facade, name, expected in aliases:
        assert getattr(facade, name) is expected, name
