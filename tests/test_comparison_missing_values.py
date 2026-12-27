"""Unavailable comparison observations stay explicit without changing calculations."""

from __future__ import annotations

import copy
import statistics

import pytest
from openpyxl import Workbook, load_workbook

from linkscope.modules.report import build_workbook
from linkscope.reporting.comparison import render_analysis, render_offer
from linkscope.reporting.contracts import (
    ANALYSIS_METRIC_ROWS,
    DR_ATTRIBUTION_TEXT,
    DR_ATTRIBUTION_URL,
    OFFER_FIRST_METRIC_ROW,
    OFFER_METRIC_ROWS,
    SHEET_ANALYSIS,
    SHEET_NAMES,
    SHEET_OFFER,
)
from linkscope.reporting.layout import offer_layout
from tests.test_report import make_contracts

SCALARS = tuple(key for _label, key, eligible in ANALYSIS_METRIC_ROWS if eligible)


def _row(key):
    return 2 + next(i for i, (_label, name, _eligible) in enumerate(ANALYSIS_METRIC_ROWS)
                    if name == key)


def _remove_scalars(analysis, variant):
    bags = [subject["metrics"] for subject in [analysis["client"], *analysis["competitors"]]]
    bags.extend((analysis["averages"], analysis["gaps"]))
    values = {
        "null": None,
        "unavailable": {"available": False, "value": None, "absence_reason": "NOT_AVAILABLE"},
        "stale_unavailable": {"available": False, "value": -19},
        "empty_metric": {},
        "available_without_value": {"available": True},
    }
    for bag in bags:
        for key in SCALARS:
            if variant == "absent":
                bag.pop(key, None)
            else:
                bag[key] = copy.deepcopy(values[variant])


@pytest.mark.parametrize("n", [3, 4, 6])
@pytest.mark.parametrize("variant", [
    "absent", "null", "unavailable", "stale_unavailable", "empty_metric",
    "available_without_value",
])
def test_unavailable_scalar_subjects_and_applicable_summaries_are_explicit(n, variant):
    analysis, tariffs, *_ = make_contracts(n)
    _remove_scalars(analysis, variant)
    before = copy.deepcopy(analysis)
    book = Workbook()
    offer = render_offer(book, analysis, tariffs, tariffs["settings"], [])
    detail = render_analysis(book, analysis)
    for key in SCALARS:
        assert [detail.cell(_row(key), column).value for column in range(2, n + 7)] == [
            "н/д"
        ] * (n + 5)
    for row, (_label, key, eligible) in enumerate(OFFER_METRIC_ROWS, OFFER_FIRST_METRIC_ROW):
        if key in SCALARS:
            assert [offer.cell(row, column).value for column in range(2, n + 3)] == [
                "н/д"
            ] * (n + 1)
            assert offer.cell(row, offer_layout(n).average_col).value == (
                "н/д" if eligible else None
            )
    assert [offer.cell(12, column).value for column in range(2, n + 3)] == ["н/д"] * (n + 1)
    assert offer.cell(12, offer_layout(n).average_col).value is None
    assert analysis == before


@pytest.mark.parametrize("n", [3, 4, 6])
def test_mixed_peers_keep_zero_negative_and_finite_values_without_rebuilding_means(n):
    analysis, *_ = make_contracts(n)
    observations = [None, 0, -10.5, 8.25, None, 4][:n]
    for key in SCALARS:
        analysis["client"]["metrics"][key] = {"available": False, "value": 999}
        for peer, value in zip(analysis["competitors"], observations):
            peer["metrics"][key] = (
                {"available": False, "value": 999} if value is None else value
            )
        analysis["averages"][key] = {"available": False, "value": 999}
        analysis["gaps"].pop(key)
    before = copy.deepcopy(analysis)
    detail = render_analysis(Workbook(), analysis)
    expected_median = statistics.median(value for value in observations if value is not None)
    for key in SCALARS:
        assert detail.cell(_row(key), 2).value == "н/д"
        assert [detail.cell(_row(key), column).value for column in range(3, n + 3)] == [
            "н/д" if value is None else value for value in observations
        ]
        assert detail.cell(_row(key), n + 3).value == expected_median
        assert [detail.cell(_row(key), column).value for column in range(n + 4, n + 7)] == [
            "н/д", "н/д", "н/д"
        ]
    assert analysis == before


@pytest.mark.parametrize("raw", [-7.125, 0, 12.3456789])
@pytest.mark.parametrize("wrapped", [False, True])
def test_observed_raw_values_and_formats_are_preserved(raw, wrapped):
    analysis, tariffs, *_ = make_contracts(3)
    value = {"available": True, "value": raw} if wrapped else raw
    for key in SCALARS:
        for subject in [analysis["client"], *analysis["competitors"]]:
            subject["metrics"][key] = copy.deepcopy(value)
        analysis["averages"][key] = copy.deepcopy(value)
        analysis["gaps"][key] = 0
    book = Workbook()
    offer = render_offer(book, analysis, tariffs, tariffs["settings"], [])
    detail = render_analysis(book, analysis)
    for key in SCALARS:
        assert [detail.cell(_row(key), column).value for column in range(2, 10)] == [
            raw, raw, raw, raw, raw, 0, raw, 0
        ]
    assert detail.cell(_row("backlinks"), 2).number_format == "#,##0"
    assert detail.cell(_row("url_rating"), 2).number_format == (
        "#,##0" if raw == 0 else "#,##0.00"
    )
    assert detail.cell(_row("domain_rating"), 6).number_format == "#,##0.00"
    assert detail.cell(_row("dynamics_f"), 2).number_format == "0.00%"
    assert detail.cell(_row("dynamics_f_non_spam"), 6).number_format == "0.00%"
    assert offer.cell(12, 2).value == raw
    assert offer.cell(12, 2).number_format == "0.00%"


def test_unavailable_dofollow_subjects_leave_inapplicable_summaries_blank():
    analysis, tariffs, *_ = make_contracts(3)
    for subject in [analysis["client"], *analysis["competitors"]]:
        subject["metrics"]["dofollow_nofollow"] = {"available": False}
    book = Workbook()
    offer = render_offer(book, analysis, tariffs, tariffs["settings"], [])
    detail = render_analysis(book, analysis)
    assert [detail.cell(_row("dofollow_nofollow"), col).value for col in range(2, 6)] == [
        "н/д"
    ] * 4
    assert [detail.cell(_row("dofollow_nofollow"), col).value for col in range(6, 10)] == [
        None
    ] * 4
    assert offer["F9"].value is None
    assert offer["G2"].value is None


def test_unavailability_survives_values_only_full_workbook_roundtrip(tmp_path):
    documents = make_contracts(3)
    _remove_scalars(documents[0], "unavailable")
    before = copy.deepcopy(documents)
    path = tmp_path / "report.xlsx"
    build_workbook(*documents, path)
    book = load_workbook(path, data_only=True)
    assert tuple(book.sheetnames) == SHEET_NAMES
    assert [book[SHEET_ANALYSIS].cell(row, 1).value for row in range(2, 15)] == [
        label for label, _key, _eligible in ANALYSIS_METRIC_ROWS
    ]
    for row in (12, 14):
        assert [book[SHEET_ANALYSIS].cell(row, column).value for column in range(2, 10)] == [
            "н/д"
        ] * 8
    assert book[SHEET_OFFER]["J9"].value == 500
    for name in (SHEET_OFFER, SHEET_ANALYSIS):
        attributions = [cell for row in book[name] for cell in row
                        if cell.value == DR_ATTRIBUTION_TEXT]
        assert attributions
        assert all(cell.hyperlink.target == DR_ATTRIBUTION_URL for cell in attributions)
    assert not any(cell.data_type == "f" for sheet in book for row in sheet for cell in row)
    assert documents == before
