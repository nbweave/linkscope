"""Every scalar comparison uses peer medians without moving calculation inputs."""

from __future__ import annotations

import copy
import math
import statistics

import pytest
from openpyxl import Workbook

from linkscope.narrative.evidence import build_evidence_packet
from linkscope.reporting.comparison import render_analysis, render_offer
from linkscope.reporting.contracts import ANALYSIS_METRIC_ROWS
from linkscope.reporting.layout import offer_layout
from tests.test_report import make_contracts

SCALARS = tuple(key for _label, key, eligible in ANALYSIS_METRIC_ROWS if eligible)
COUNTS = {
    "backlinks", "referring_domains", "referring_domains_non_spam", "url_traffic",
    "keywords", "links_growth_year", "referring_domains_growth_year",
    "referring_domains_non_spam_growth_year",
}


def _row(key):
    return 2 + next(i for i, (_label, name, _eligible) in enumerate(ANALYSIS_METRIC_ROWS) if name == key)


@pytest.mark.parametrize("n", [3, 4, 5, 6])
def test_all_twelve_scalar_rows_use_peer_medians_and_keep_recorded_means(n):
    analysis, *_ = make_contracts(n)
    for key in SCALARS:
        values = (
            [-0.5, 0, 0.125, 0.25, 7, 100] if key.startswith("dynamics_")
            else [-100, 0, 12, 30, 1000, 2000] if "growth" in key
            else [0, 1, 2, 99, 100, 101] if key.endswith("rating")
            else [0, 12, 30, 1000, 2000, 3000]
        )[:n]
        for peer, value in zip(analysis["competitors"], values):
            peer["metrics"][key] = {"available": True, "value": value}
        analysis["competitors"][-1]["anomalous"] = True
        analysis["averages"][key] = {"available": True, "value": 654.25}
        analysis["gaps"][key] = {"available": True, "value": 321.125}
    before = copy.deepcopy(analysis)
    ws = render_analysis(Workbook(), analysis)
    assert len(SCALARS) == 12
    for key in SCALARS:
        row = _row(key)
        values = [peer["metrics"][key]["value"] for peer in analysis["competitors"]]
        median = statistics.median(values)
        assert ws.cell(row, 3 + n).value == median
        assert ws.cell(row, 4 + n).value == median - analysis["client"]["metrics"][key]["value"]
        assert ws.cell(row, 5 + n).value == 654.25
        assert ws.cell(row, 6 + n).value == 321.125
        expected_format = "0.00%" if key.startswith("dynamics_") else "#,##0" if key in COUNTS else "#,##0.00"
        assert ws.cell(row, 3 + n).number_format == expected_format
        assert ws.cell(row, 4 + n).number_format == expected_format
    for column in range(3 + n, 7 + n):
        assert ws.cell(_row("dofollow_nofollow"), column).value is None
    assert analysis == before


def test_even_count_medians_keep_raw_halves_with_whole_unit_display():
    analysis, *_ = make_contracts(4)
    for key in COUNTS | {"url_rating", "domain_rating"}:
        for peer, value in zip(analysis["competitors"], [0, 0, 1, 1]):
            peer["metrics"][key] = {"available": True, "value": value}
    ws = render_analysis(Workbook(), analysis)
    for key in COUNTS | {"url_rating", "domain_rating"}:
        assert ws.cell(_row(key), 7).value == 0.5
        assert ws.cell(_row(key), 8).value == 0.5 - analysis["client"]["metrics"][key]["value"]
        expected = "#,##0" if key in COUNTS else "#,##0.00"
        assert ws.cell(_row(key), 7).number_format == expected
        assert ws.cell(_row(key), 8).number_format == expected


@pytest.mark.parametrize("unusable", [None, math.nan, math.inf, -math.inf, True, "12"])
def test_unusable_peer_and_client_values_do_not_become_median_observations(unusable):
    analysis, *_ = make_contracts(3)
    for key in SCALARS:
        for peer, value in zip(analysis["competitors"], [0, 12, unusable]):
            peer["metrics"][key] = {"available": True, "value": value}
        analysis["client"]["metrics"][key] = {"available": True, "value": unusable}
    ws = render_analysis(Workbook(), analysis)
    for key in SCALARS:
        assert ws.cell(_row(key), 6).value == 6
        assert ws.cell(_row(key), 7).value == "н/д"


def test_unavailable_peers_are_excluded_and_absent_medians_are_explicit():
    analysis, *_ = make_contracts(3)
    for key in SCALARS:
        for peer in analysis["competitors"]:
            peer["metrics"][key] = {"available": False, "value": 999}
    ws = render_analysis(Workbook(), analysis)
    for key in SCALARS:
        assert ws.cell(_row(key), 6).value == "н/д"
        assert ws.cell(_row(key), 7).value == "н/д"


def test_dynamics_median_is_of_existing_individual_ratios():
    analysis, *_ = make_contracts(3)
    for peer, growth, donors in zip(analysis["competitors"], [1, 4, 200], [1, 10, 100]):
        for key, value in (("referring_domains_growth_year", growth), ("referring_domains", donors),
                           ("dynamics_f", growth / donors), ("dynamics_f_non_spam", growth / donors)):
            peer["metrics"][key] = {"available": True, "value": value}
    ws = render_analysis(Workbook(), analysis)
    assert ws.cell(_row("dynamics_f"), 6).value == 1
    assert ws.cell(_row("dynamics_f_non_spam"), 6).value == 1
    assert ws.cell(_row("referring_domains_growth_year"), 6).value / ws.cell(_row("referring_domains"), 6).value == 0.4


def test_offer_discloses_arithmetic_reference_and_narrative_inputs_stay_arithmetic():
    documents = make_contracts(4)
    documents[0]["averages"]["url_traffic"] = {"available": True, "value": 61.5}
    before = copy.deepcopy(documents)
    facts_before = build_evidence_packet(*documents, run_id="medians")
    analysis, tariffs, forecast, plan = documents
    wb = Workbook()
    offer = render_offer(wb, analysis, tariffs, tariffs["settings"], [])
    details = render_analysis(wb, analysis)
    assert offer.cell(2, offer_layout(4).average_col).value == "Среднее"
    assert offer.cell(7, offer_layout(4).average_col).value == 61.5
    assert offer.cell(7, offer_layout(4).average_col).number_format == "#,##0.0"
    assert details.cell(_row("url_traffic"), 9).value == 61.5
    assert details.cell(_row("url_traffic"), 9).number_format == "#,##0.00"
    assert details.cell(_row("url_traffic"), 7).number_format == "#,##0"
    note = " ".join(str(c.value) for row in offer.iter_rows() for c in row if isinstance(c.value, str))
    assert "среднее арифметическое" in note.lower()
    assert "расчёт" in note.lower()
    assert "медиан" in note.lower()
    assert build_evidence_packet(*documents, run_id="medians") == facts_before
    assert documents == before


def test_median_note_is_generic_and_distinguishes_calculation_means():
    analysis, *_ = make_contracts(3)
    ws = render_analysis(Workbook(), analysis)
    note = ws.cell(2 + len(ANALYSIS_METRIC_ROWS), 1).value
    assert "по всем числовым строкам" in note
    assert "арифметическое" in note
    assert "расчёт" in note
    assert "резкое падение" not in note and "уходит в минус" not in note
