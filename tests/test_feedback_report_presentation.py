"""Presentation repairs preserve computed traffic, tariff baskets and plan order."""

from __future__ import annotations

import io
from copy import deepcopy
from unittest.mock import patch

import pytest
from openpyxl import Workbook, load_workbook

from linkscope.modules.plan import build_plan
from linkscope.reporting._delivery_forecast import _write_monthly_table
from linkscope.reporting.comparison import render_offer
from linkscope.reporting.contracts import DEFAULT_SCENARIO_WEIGHTS, SCENARIO_IDS, TARIFF_IDS
from linkscope.reporting.errors import ReportError
from linkscope.reporting.layout import offer_layout
from linkscope.reporting.styles import column_width, wrapped_height
from tests.test_plan import _raw, _tariffs
from tests.test_report import make_contracts


@pytest.mark.parametrize("signed", [False, True])
def test_monthly_traffic_uses_counted_display_and_preserves_raw_roundtrip(signed):
    values = [0, 12.49, 12.5, 12.5001, 12.4999, 1.5, .5, .4999, .004,
              .00000001, 999.999, 1234.5, 0]
    formats = ["#,##0"] * 13
    for index, decimals in ((7, 1), (8, 3), (9, 8)):
        formats[index] += "." + "0" * decimals
    if signed:
        values = [-value for value in values]
    scenarios = {
        name: {"monthly_organic_traffic": list(values)} for name in SCENARIO_IDS
    }
    before = deepcopy(scenarios)
    book = Workbook()
    sheet = book.active
    _write_monthly_table(sheet, 1, "Synthetic traffic", scenarios,
                         DEFAULT_SCENARIO_WEIGHTS, allow_signed=signed)
    start = next(row for row in range(1, sheet.max_row + 1)
                 if sheet.cell(row, 1).value == "0 (текущее)")
    for column in range(2, 6):
        assert [sheet.cell(start + i, column).value for i in range(13)] == values
        assert [sheet.cell(start + i, column).number_format for i in range(13)] == formats
    stream = io.BytesIO()
    book.save(stream)
    stream.seek(0)
    saved = load_workbook(stream).active
    for column in range(2, 6):
        assert [saved.cell(start + i, column).value for i in range(13)] == values
        assert [saved.cell(start + i, column).number_format for i in range(13)] == formats
    assert scenarios == before


def test_monthly_traffic_still_refuses_negative_values_without_signed_permission():
    scenarios = {name: {"monthly_organic_traffic": [-.004] * 13}
                 for name in SCENARIO_IDS}
    with pytest.raises(ReportError):
        _write_monthly_table(Workbook().active, 1, "Synthetic traffic", scenarios,
                             DEFAULT_SCENARIO_WEIGHTS)


def _offer_case(n=3, *, equal_baskets=True):
    analysis, tariffs, *_ = make_contracts(n)
    for name in TARIFF_IDS:
        if equal_baskets:
            tariffs["tariffs"][name] = deepcopy(tariffs["tariffs"]["starter"])
        tariffs["tariffs"][name]["target_amount"] = 500
    tariffs["target_mapping"] = {"mode": "competitor_proposal"}
    return analysis, tariffs


def _render_note(analysis, tariffs):
    sheet = render_offer(Workbook(), analysis, tariffs, tariffs["settings"], [])
    layout = offer_layout(len(analysis["competitors"]))
    return sheet, sheet.cell(38, layout.tariff_start_col).value


@pytest.mark.parametrize("n", [3, 4, 5, 6])
@pytest.mark.parametrize("detail", [
    "real cost 100 raised to geo floor 500",
    "real cost 0 raised to geo floor 5E+2",
    "D=0; real uses geo floor 500",
])
def test_equal_proposed_targets_explain_matching_floor_without_changing_tables(n, detail):
    analysis, tariffs = _offer_case(n)
    tariffs["diagnostics"] = [{"code": "BUDGET_BELOW_MINIMUM", "detail": detail}]
    before = deepcopy(tariffs)
    sheet, note = _render_note(analysis, tariffs)
    assert "Целевые бюджеты всех тарифов совпадают" in note
    assert "минимальн" in note and "регион" in note
    layout = offer_layout(n)
    width = sum(column_width(sheet, c)
                for c in range(layout.tariff_start_col, layout.tariff_price_col + 1))
    height = sum(sheet.row_dimensions[r].height or 15 for r in (38, 39, 40))
    assert height >= wrapped_height(note, width, minimum=45)
    assert sheet.cell(37, layout.tariff_price_col).value is None
    assert sheet.cell(42, 1).value is not None
    assert tariffs == before
    neutral = deepcopy(tariffs)
    neutral.pop("diagnostics")
    control, _ = _render_note(analysis, neutral)
    assert [(c.coordinate, c.value) for row in sheet for c in row
            if isinstance(c.value, (int, float))] == [
        (c.coordinate, c.value) for row in control for c in row
        if isinstance(c.value, (int, float))
    ]
    assert str(sheet.merged_cells) == str(control.merged_cells)
    assert [(c.coordinate, c.value) for row in sheet for c in row
            if c.coordinate != sheet.cell(38, layout.tariff_start_col).coordinate] == [
        (c.coordinate, c.value) for row in control for c in row
        if c.coordinate != control.cell(38, layout.tariff_start_col).coordinate
    ]


@pytest.mark.parametrize("mode,diagnostics", [
    ("operator_exact", [{"code": "BUDGET_BELOW_MINIMUM", "detail":
                         "real cost 100 raised to geo floor 500"}]),
    ("competitor_proposal", []),
    ("competitor_proposal", [{"code": "OTHER", "detail":
                             "real cost 100 raised to geo floor 500"}]),
    ("competitor_proposal", [{"code": "BUDGET_BELOW_MINIMUM", "detail":
                             "real cost 100 raised to geo floor 600"}]),
    ("competitor_proposal", [{"code": "BUDGET_BELOW_MINIMUM", "detail":
                             "real cost 600 raised to geo floor 500"}]),
    ("competitor_proposal", [{"code": "BUDGET_BELOW_MINIMUM", "detail": None}]),
    ("competitor_proposal", [None, "BUDGET_BELOW_MINIMUM"]),
    ("unknown", [{"code": "BUDGET_BELOW_MINIMUM", "detail":
                  "real cost 100 raised to geo floor 500"}]),
])
def test_equal_targets_do_not_invent_floor_cause_or_equal_actual_baskets(mode, diagnostics):
    analysis, tariffs = _offer_case(equal_baskets=False)
    tariffs["target_mapping"] = {"mode": mode}
    tariffs["diagnostics"] = diagnostics
    sheet, note = _render_note(analysis, tariffs)
    assert "Целевые бюджеты всех тарифов совпадают" in note
    assert "минимальн" not in note and "регион" not in note
    assert "состав" in note.lower() and "итогов" in note.lower()
    layout = offer_layout(3)
    assert [sheet.cell(row, layout.tariff_price_col).value for row in (9, 18, 27, 36)] == [
        500, 1000, 1500, 2000
    ]


def test_zero_targets_are_valid_and_do_not_imply_a_floor_without_mapping():
    analysis, tariffs = _offer_case(equal_baskets=False)
    for block in tariffs["tariffs"].values():
        block["target_amount"] = 0
    tariffs.pop("target_mapping")
    _, note = _render_note(analysis, tariffs)
    assert "Целевые бюджеты всех тарифов совпадают" in note
    assert "минимальн" not in note


@pytest.mark.parametrize("target", [None, True, "500", -1, float("nan"), float("inf"), 501])
def test_missing_invalid_or_unequal_target_does_not_claim_coincidence(target):
    analysis, tariffs = _offer_case()
    tariffs["tariffs"]["scale"]["target_amount"] = target
    _, note = _render_note(analysis, tariffs)
    assert "Целевые бюджеты" not in note
    tariffs["tariffs"]["scale"].pop("target_amount")
    _, note = _render_note(analysis, tariffs)
    assert "Целевые бюджеты" not in note


@pytest.mark.parametrize("counts", [(8, 8, 8, 8), (8, 12, 16, 20), (0, 0, 0, 0)])
def test_strategy_quantity_copy_uses_actual_baskets_and_preserves_plan(counts):
    tariffs = _tariffs(*({"submits": count} for count in counts))
    raw = _raw(structure=["https://example.com/a", "https://example.com/b"])
    before = deepcopy(tariffs)
    plan = build_plan(raw, tariffs)
    assert [sum(row["quantity"] for row in plan["first_month"][name]["rows"])
            for name in TARIFF_IDS] == list(counts)
    final = plan["strategy"]["final_comment"]
    assert "Число ссылок по каждому тарифу зависит от рассчитанного состава размещений" in final
    assert "Более высокий тариф увеличивает" not in final
    with patch("linkscope.plan.pages._STRATEGY_FINAL_REPEATS", ""):
        control = build_plan(raw, tariffs)
    plan["strategy"]["final_comment"] = control["strategy"]["final_comment"]
    assert plan == control
    assert tariffs == before
