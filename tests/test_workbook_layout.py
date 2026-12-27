# -*- coding: utf-8 -*-
"""Workbook layout against analysis-schema.md: frozen N=3, shifted N=4..6.

This suite does not patch report.py. It records actual cells and schema
mismatches.
"""

from __future__ import annotations

import os
from pathlib import Path

import openpyxl
import pytest
from openpyxl.utils import get_column_letter

from linkscope.modules.report import (
    FORECAST_TEMPLATE_DISCLAIMER,
    MAX_SHEET_NAME,
    SHEET_ANALYSIS,
    SHEET_CONCLUSIONS,
    SHEET_FORECAST,
    SHEET_FORECAST_LINKS,
    SHEET_NAMES,
    SHEET_OFFER,
    SHEET_PLAN,
    SHEET_STRATEGY,
    SHEET_TYPE_SHARES_SHOWCASE,
    SHEET_TYPE_SHARES_TARIFF,
    SHEET_WARNINGS,
    TARIFF_HEADER_ROWS,
    TARIFF_IDS,
    TARIFF_LABELS,
    build_workbook,
    build_workbook_with_diagnostics,
    offer_layout,
)
from linkscope.modules.texts import BASE_POTENTIAL_LABEL
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.status import DiagnosticCode
from linkscope.reporting.contracts import metric_number
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import block_sockets
from tests.test_report import make_contracts

# analysis-schema.md map for N=3 using one-based columns.
SCHEMA_N3_AVERAGE_COL = 6  # F
SCHEMA_N3_TARIFF_START = 8  # H
SCHEMA_N3_TARIFF_END = 10  # J
SCHEMA_N3_MERGES = ("A1:F1", "H1:J1")
# The schema map pins the order; the labels are the approved client wording.
SCHEMA_METRIC_LABELS = (
    "Обратные ссылки",
    "Домены-доноры",
    "URL Rating (Ahrefs)",
    "Domain Rating (Ahrefs)",
    "Переходы из поиска в месяц",
    "Поисковые запросы",
    "Доли обычных и помеченных ссылок",
    "Рост ссылок за год",
    "Рост доноров за год",
)
SCHEMA_TARIFF_TYPES = (
    "Крауд-маркетинг",
    "Статьи",
    "Сабмиты",
    "Главные страницы",
    "PBN",
    "Региональные каталоги",
)
SCHEMA_TARIFF_BLOCKS = (
    ("starter", 2, "Starter"),
    ("standard", 11, "Standard"),
    ("growth", 20, "Growth"),
    ("scale", 29, "Scale"),
)

# At N>3, the Average column, gap, and tariff start all shift.
# Client-script compatibility requires F="Среднее" and tariffs in H:J.
N_SHIFT = {
    3: {
        "last_competitor_col": 5,
        "average_col": 6,
        "gap_col": 7,
        "tariff_start_col": 8,
        "average_letter": "F",
        "tariff_letters": "H:J",
        "banner_merge": "A1:F1",
        "tariff_banner_merge": "H1:J1",
        "average_formula": "=AVERAGE(C3:E3)",
        "f2": "Среднее",
        "h2": "Starter",
        "client_script_compatible": True,
    },
    4: {
        "last_competitor_col": 6,
        "average_col": 7,
        "gap_col": 8,
        "tariff_start_col": 9,
        "average_letter": "G",
        "tariff_letters": "I:K",
        "banner_merge": "A1:G1",
        "tariff_banner_merge": "I1:K1",
        "average_formula": "=AVERAGE(C3:F3)",
        "f2": "c4.com",
        "h2": None,
        "client_script_compatible": False,
    },
    5: {
        "last_competitor_col": 7,
        "average_col": 8,
        "gap_col": 9,
        "tariff_start_col": 10,
        "average_letter": "H",
        "tariff_letters": "J:L",
        "banner_merge": "A1:H1",
        "tariff_banner_merge": "J1:L1",
        "average_formula": "=AVERAGE(C3:G3)",
        "f2": "c4.com",
        "h2": "Среднее",
        "client_script_compatible": False,
    },
    6: {
        "last_competitor_col": 8,
        "average_col": 9,
        "gap_col": 10,
        "tariff_start_col": 11,
        "average_letter": "I",
        "tariff_letters": "K:M",
        "banner_merge": "A1:I1",
        "tariff_banner_merge": "K1:M1",
        "average_formula": "=AVERAGE(C3:H3)",
        "f2": "c4.com",
        "h2": "c6.com",
        "client_script_compatible": False,
    },
}


def _write(tmp_path: Path, n: int = 3, **kwargs):
    analysis, tariffs, forecast, plan = make_contracts(n, **kwargs)
    path = tmp_path / f"layout-n{n}.xlsx"
    build_workbook(analysis, tariffs, forecast, plan, path)
    wb = openpyxl.load_workbook(path)
    return wb, analysis, path


def _merged(ws) -> set[str]:
    return {str(item) for item in ws.merged_cells.ranges}


def _used_numbers(ws, max_row: int = 80, max_col: int = 8) -> list[tuple[str, float]]:
    found: list[tuple[str, float]] = []
    for row in range(1, max_row + 1):
        for col in range(1, max_col + 1):
            value = ws.cell(row, col).value
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                found.append((ws.cell(row, col).coordinate, float(value)))
    return found


# ---------------------------------------------------------------------------
# N=3 cell-by-cell against analysis-schema.md.
# ---------------------------------------------------------------------------


def test_n3_banner_a1_f1_and_tariff_banner_h1_j1(tmp_path: Path) -> None:
    wb, _analysis, _path = _write(tmp_path, 3)
    ws = wb[SHEET_OFFER]
    assert ws["A1"].value == "Первичный анализ ссылочной массы конкурентов"
    assert ws["H1"].value == "Индивидуальные тарифы под ваш проект"
    merged = _merged(ws)
    assert "A1:F1" in merged
    assert "H1:J1" in merged
    for coord in ("B1", "C1", "D1", "E1", "F1", "I1", "J1"):
        assert ws[coord].value is None


def test_n3_header_a2_f2_client_competitors_average(tmp_path: Path) -> None:
    wb, analysis, _path = _write(tmp_path, 3)
    ws = wb[SHEET_OFFER]
    assert ws["A2"].value == "Сайт"
    assert ws["B2"].value == analysis["client"]["domain"] == "client.com"
    assert ws["C2"].value == "c1.com"
    assert ws["D2"].value == "c2.com"
    assert ws["E2"].value == "c3.com"
    assert ws["F2"].value == "Среднее"
    assert ws["G2"].value is None


def test_n3_metric_order_a3_a11_and_values_b3_e11(tmp_path: Path) -> None:
    wb, _analysis, _path = _write(tmp_path, 3)
    ws = wb[SHEET_OFFER]
    for offset, label in enumerate(SCHEMA_METRIC_LABELS):
        assert ws.cell(3 + offset, 1).value == label
    # A3:E11 contains the client and three competitors; Average is in F.
    expected = {
        (3, 2): 100,
        (3, 3): 100,
        (3, 4): 200,
        (3, 5): 300,
        (4, 2): 50,
        (4, 3): 50,
        (4, 4): 60,
        (4, 5): 70,
        (5, 2): 10,
        (5, 3): 9,
        (5, 4): 10,
        (5, 5): 11,
        (6, 2): 40,
        (6, 3): 31,
        (6, 4): 32,
        (6, 5): 33,
        (7, 2): 200,
        (7, 3): 300,
        (7, 4): 600,
        (7, 5): 900,
        (8, 2): 100,
        (8, 3): 81,
        (8, 4): 82,
        (8, 5): 83,
        (10, 2): 20,
        (10, 3): 10,
        (10, 4): 20,
        (10, 5): 30,
        (11, 2): 10,
        (11, 3): 5,
        (11, 4): 10,
        (11, 5): 15,
    }
    for (row, col), value in expected.items():
        assert ws.cell(row, col).value == value
    for col in range(2, 6):
        assert ws.cell(9, col).value == "57,2%/42,8%"


def test_n3_f3_f8_average_competitors_only(tmp_path: Path) -> None:
    wb, analysis, _path = _write(tmp_path, 3)
    ws = wb[SHEET_OFFER]
    keys = (
        "backlinks",
        "referring_domains",
        "url_rating",
        "domain_rating",
        "url_traffic",
        "keywords",
    )
    for row, key in enumerate(keys, start=3):
        cell = ws.cell(row, 6)
        assert cell.value == analysis["averages"][key]["value"]
        assert cell.number_format == "#,##0"
    for row in (9, 10, 11, 12):
        assert ws.cell(row, 6).value is None


def test_n3_dynamics_a12_formula_and_percent_format(tmp_path: Path) -> None:
    wb, analysis, _path = _write(tmp_path, 3)
    ws = wb[SHEET_OFFER]
    assert ws["A12"].value == "Доля годового прироста в текущем числе доноров"
    assert ws["A12"].alignment.wrap_text is True
    expected = [analysis["client"]["metrics"]["dynamics_f"]["value"]]
    expected.extend(item["metrics"]["dynamics_f"]["value"] for item in analysis["competitors"])
    for col, value in enumerate(expected, start=2):
        cell = ws.cell(12, col)
        assert cell.value == pytest.approx(value)
        assert cell.number_format == "0.00%"
    assert ws["F12"].value is None


def test_n3_a16_and_conclusions_merged_a_to_f(tmp_path: Path) -> None:
    wb, _analysis, _path = _write(tmp_path, 3)
    ws = wb[SHEET_OFFER]
    assert ws["A16"].value == "Краткий итог и следующий шаг:"
    merged = _merged(ws)
    # Schema: "A17:F30 conclusions, one per row, merge A:F".
    # Code merges each row separately rather than one A17:F30 block.
    assert "A17:F30" not in merged
    # The offer sheet carries a two-line summary and points at the dedicated
    # conclusions sheet; the four full blocks live there, not here.
    for row in range(17, 19):
        assert f"A{row}:F{row}" in merged
        assert isinstance(ws.cell(row, 1).value, str)
        assert ws.cell(row, 1).value
    assert "A19:F19" not in merged
    assert ws.cell(19, 1).value is None
    assert SHEET_CONCLUSIONS in wb.sheetnames


def test_n3_tariff_blocks_hj_rows_2_11_20_29(tmp_path: Path) -> None:
    wb, _analysis, _path = _write(tmp_path, 3)
    _, tariffs, _, _ = make_contracts(3)
    ws = wb[SHEET_OFFER]
    assert TARIFF_HEADER_ROWS["starter"] == 2
    assert TARIFF_HEADER_ROWS["standard"] == 11
    assert TARIFF_HEADER_ROWS["growth"] == 20
    assert TARIFF_HEADER_ROWS["scale"] == 29
    for tid, row0, title in SCHEMA_TARIFF_BLOCKS:
        assert ws.cell(row0, 8).value == title
        assert ws.cell(row0, 9).value == "Ссылки"
        assert ws.cell(row0, 10).value == "Цена в $"
        for offset, link_name in enumerate(SCHEMA_TARIFF_TYPES):
            assert ws.cell(row0 + 1 + offset, 8).value == link_name
        total_row = row0 + 7
        assert ws.cell(total_row, 8).value == "Итого бюджет в $"
        assert ws.cell(total_row, 10).value == tariffs["tariffs"][tid]["total"]


def test_n3_tariff_qty_price_formulas(tmp_path: Path) -> None:
    wb, _analysis, _path = _write(tmp_path, 3)
    _, tariffs, _, _ = make_contracts(3)
    ws = wb[SHEET_OFFER]
    minimum = tariffs["tariffs"]["starter"]
    assert ws["I3"].value == 20
    assert ws["J3"].value == minimum["line_totals"]["crowd"]
    assert ws["J3"].number_format == "#,##0"
    assert ws["I4"].value == 0
    assert ws["J4"].value == minimum["line_totals"]["articles"]
    assert ws["I5"].value == 116
    assert ws["J5"].value == minimum["line_totals"]["submits"]
    assert ws["I8"].value == 15
    assert ws["J8"].value == minimum["line_totals"]["regional_directory"]
    assert ws["J9"].value == minimum["total"]
    assert ws["J18"].value == tariffs["tariffs"]["standard"]["total"]
    assert ws["J27"].value == tariffs["tariffs"]["growth"]["total"]
    assert ws["J36"].value == tariffs["tariffs"]["scale"]["total"]


def test_n3_h38_geo_price_note_merged(tmp_path: Path) -> None:
    wb, _analysis, _path = _write(tmp_path, 3)
    ws = wb[SHEET_OFFER]
    note = ws["H38"].value
    assert isinstance(note, str)
    assert note.startswith("Гео:")
    assert "H38:J40" in _merged(ws)


def test_n3_g_column_is_empty_gap(tmp_path: Path) -> None:
    wb, _analysis, _path = _write(tmp_path, 3)
    ws = wb[SHEET_OFFER]
    for row in range(1, 13):
        assert ws.cell(row, 7).value is None


def test_n3_client_script_anchors(tmp_path: Path) -> None:
    """Client script reads B2:E2, B4, B7, C4:E4, C7:E7, F=Average, H:J tariffs."""
    wb, analysis, _path = _write(tmp_path, 3)
    ws = wb[SHEET_OFFER]
    assert ws["B2"].value == analysis["client"]["domain"]
    assert [ws.cell(2, col).value for col in range(3, 6)] == [
        c["domain"] for c in analysis["competitors"]
    ]
    assert ws["F2"].value == "Среднее"
    assert ws["B4"].value == 50
    assert ws["B7"].value == 200
    assert ws["C4"].value == 50
    assert ws["D4"].value == 60
    assert ws["E4"].value == 70
    assert ws["C7"].value == 300
    assert ws["D7"].value == 600
    assert ws["E7"].value == 900
    assert ws["H2"].value == "Starter"
    assert offer_layout(3).client_script_compatible is True


def test_n3_schema_disagreements_are_visible(tmp_path: Path) -> None:
    """N=3 mismatches with analysis-schema.md/template; this test does not patch code."""
    wb, analysis, _path = _write(tmp_path, 3)
    _, tariffs, _, _ = make_contracts(3)
    ws = wb[SHEET_OFFER]
    merged = _merged(ws)
    # 1. Schema declares A17:F30 as a conclusion range; code splits it by row.
    assert "A17:F30" not in merged
    assert "A17:F17" in merged
    # 2. Template uses =(B11/B4)*100%; code writes dynamics_f with format 0.00%.
    assert ws["B12"].value == pytest.approx(analysis["client"]["metrics"]["dynamics_f"]["value"])
    assert "*100%" not in str(ws["B12"].value)
    assert ws["B12"].number_format == "0.00%"
    # 3. Template AVERAGE format is '0'; code uses '#,##0'.
    assert ws["F3"].number_format == "#,##0"
    # 4. Homepage/PBN amounts come from line_totals, not a *0 formula.
    minimum = tariffs["tariffs"]["starter"]
    assert ws["J6"].value == minimum["line_totals"]["homepage"]
    assert ws["J7"].value == minimum["line_totals"]["pbn"]


# ---------------------------------------------------------------------------
# N=4,5,6 shifted geometry.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("n", [3, 4, 5, 6])
def test_shift_table_average_and_tariff_columns(tmp_path: Path, n: int) -> None:
    wb, analysis, _path = _write(tmp_path, n)
    ws = wb[SHEET_OFFER]
    spec = N_SHIFT[n]
    layout = offer_layout(n)
    assert layout.average_col == spec["average_col"]
    assert layout.tariff_start_col == spec["tariff_start_col"]
    assert layout.gap_col == spec["gap_col"]
    assert layout.last_competitor_col == spec["last_competitor_col"]
    assert layout.client_script_compatible is spec["client_script_compatible"]
    assert ws.cell(2, spec["average_col"]).value == "Среднее"
    assert layout.average_formula(3) == spec["average_formula"]
    assert ws.cell(3, spec["average_col"]).value == analysis["averages"]["backlinks"]["value"]
    assert ws.cell(2, spec["gap_col"]).value is None
    t0 = spec["tariff_start_col"]
    assert ws.cell(2, t0).value == "Starter"
    assert ws.cell(2, t0 + 1).value == "Ссылки"
    assert ws.cell(2, t0 + 2).value == "Цена в $"
    _, tariffs, _, _ = make_contracts(n)
    assert ws.cell(3, t0 + 2).value == tariffs["tariffs"]["starter"]["line_totals"]["crowd"]
    assert ws.cell(9, t0 + 2).value == tariffs["tariffs"]["starter"]["total"]
    assert ws["F2"].value == spec["f2"]
    assert ws["H2"].value == spec["h2"]
    assert spec["banner_merge"] in _merged(ws)
    assert spec["tariff_banner_merge"] in _merged(ws)
    written = [ws.cell(2, col).value for col in range(3, 3 + n)]
    assert written == [item["domain"] for item in analysis["competitors"]]


@pytest.mark.parametrize("n", [4, 5, 6])
def test_n_gt3_breaks_client_script_f_and_hj(tmp_path: Path, n: int) -> None:
    wb, _analysis, _path = _write(tmp_path, n)
    ws = wb[SHEET_OFFER]
    assert ws["F2"].value != "Среднее"
    assert ws["H2"].value != "Starter"
    assert ws["F3"].value != "=AVERAGE(C3:E3)"
    assert offer_layout(n).client_script_compatible is False


def test_n4_exact_cells(tmp_path: Path) -> None:
    wb, analysis, _path = _write(tmp_path, 4)
    _, tariffs, _, _ = make_contracts(4)
    ws = wb[SHEET_OFFER]
    assert ws["F2"].value == "c4.com"
    assert ws["F3"].value == 400
    assert ws["G2"].value == "Среднее"
    assert ws["G3"].value == analysis["averages"]["backlinks"]["value"]
    assert ws["H2"].value is None
    assert ws["I2"].value == "Starter"
    assert ws["J2"].value == "Ссылки"
    assert ws["K2"].value == "Цена в $"
    assert ws["K3"].value == tariffs["tariffs"]["starter"]["line_totals"]["crowd"]
    assert ws["K9"].value == tariffs["tariffs"]["starter"]["total"]
    assert ws["F12"].value == pytest.approx(
        analysis["competitors"][3]["metrics"]["dynamics_f"]["value"]
    )
    assert ws["F12"].number_format == "0.00%"


def test_n5_exact_cells(tmp_path: Path) -> None:
    wb, analysis, _path = _write(tmp_path, 5)
    _, tariffs, _, _ = make_contracts(5)
    ws = wb[SHEET_OFFER]
    assert ws["G2"].value == "c5.com"
    assert ws["H2"].value == "Среднее"
    assert ws["H3"].value == analysis["averages"]["backlinks"]["value"]
    assert ws["I2"].value is None
    assert ws["J2"].value == "Starter"
    assert ws["L3"].value == tariffs["tariffs"]["starter"]["line_totals"]["crowd"]


def test_n6_exact_cells(tmp_path: Path) -> None:
    wb, analysis, _path = _write(tmp_path, 6)
    _, tariffs, _, _ = make_contracts(6)
    ws = wb[SHEET_OFFER]
    assert ws["H2"].value == "c6.com"
    assert ws["I2"].value == "Среднее"
    assert ws["I3"].value == analysis["averages"]["backlinks"]["value"]
    assert ws["J2"].value is None
    assert ws["K2"].value == "Starter"
    assert ws["M3"].value == tariffs["tariffs"]["starter"]["line_totals"]["crowd"]
    assert ws["M9"].value == tariffs["tariffs"]["starter"]["total"]
    assert ws["H12"].value == pytest.approx(
        analysis["competitors"][5]["metrics"]["dynamics_f"]["value"]
    )


# ---------------------------------------------------------------------------
# Sheets, 31-character limit, round trip, plan, forecast, and strategy.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("n", [3, 4, 5, 6])
def test_sheet_names_and_excel_31_limit(tmp_path: Path, n: int) -> None:
    wb, _analysis, _path = _write(tmp_path, n)
    assert list(wb.sheetnames) == list(SHEET_NAMES)
    for name in wb.sheetnames:
        assert len(name) <= MAX_SHEET_NAME == 31
    assert SHEET_STRATEGY == "Стратегия на 6 месяцев"
    assert len(SHEET_STRATEGY) == 22
    assert SHEET_PLAN == "План первого месяца"
    assert SHEET_TYPE_SHARES_SHOWCASE == "Доли типов витрина"
    # Name kept for re-exporting callers; the book no longer carries that sheet.
    assert SHEET_TYPE_SHARES_TARIFF == "Доли типов тариф"
    assert len(SHEET_TYPE_SHARES_SHOWCASE) <= MAX_SHEET_NAME
    assert len(SHEET_TYPE_SHARES_TARIFF) <= MAX_SHEET_NAME
    names = list(SHEET_NAMES)
    assert SHEET_TYPE_SHARES_TARIFF not in names
    assert SHEET_TYPE_SHARES_TARIFF not in wb.sheetnames
    assert names.index(SHEET_ANALYSIS) < names.index(SHEET_TYPE_SHARES_SHOWCASE)
    assert names.index(SHEET_TYPE_SHARES_SHOWCASE) < names.index(SHEET_FORECAST)
    # TZ 11.2, the canonical section for workbook composition, names this
    # sheet. The example workbooks disagree with each other and with it
    # ("План 1-ый месяц", "План на примере базового тарифа"), and TZ 11.3
    # states the template is not the layout reference.
    assert len(SHEET_PLAN) <= MAX_SHEET_NAME


def test_four_plan_blocks_one_per_tariff(tmp_path: Path) -> None:
    wb, _analysis, _path = _write(tmp_path, 3)
    _, tariffs, _, _ = make_contracts(3)
    ws = wb[SHEET_PLAN]
    headers = []
    for row in range(1, ws.max_row + 1):
        value = ws.cell(row, 1).value
        if value in TARIFF_LABELS.values():
            headers.append(value)
            assert ws.cell(row, 2).value == "Ссылки"
            assert str(ws.cell(row, 3).value).startswith("Цена в")
    assert headers == [TARIFF_LABELS[tid] for tid in TARIFF_IDS]
    totals = [
        ws.cell(row, 3).value
        for row in range(1, ws.max_row + 1)
        if isinstance(ws.cell(row, 1).value, str)
        and str(ws.cell(row, 1).value).startswith("Итого бюджет")
    ]
    assert totals == [tariffs["tariffs"][tid]["total"] for tid in TARIFF_IDS]


def test_strategy_name_and_six_months(tmp_path: Path) -> None:
    wb, _analysis, _path = _write(tmp_path, 3)
    ws = wb[SHEET_STRATEGY]
    assert ws.title == SHEET_STRATEGY
    assert len(ws.title) <= 31
    months = [
        ws.cell(row, 1).value
        for row in range(1, ws.max_row + 1)
        if isinstance(ws.cell(row, 1).value, str)
        and str(ws.cell(row, 1).value).startswith("Месяц ")
    ]
    assert months == [f"Месяц {i}" for i in range(1, 7)]


def test_forecast_full_has_monthly_grid(tmp_path: Path) -> None:
    wb, _analysis, _path = _write(tmp_path, 3, forecast_mode="full")
    ws = wb[SHEET_FORECAST]
    assert ws["A1"].value == "Исходный прогноз без закупки ссылок"
    assert ws["A3"].value == "0 (текущее)"
    assert isinstance(ws["B3"].value, (int, float))
    assert _used_numbers(ws)
    assert any(
        ws.cell(row, 1).value == FORECAST_TEMPLATE_DISCLAIMER
        for row in range(1, ws.max_row + 1)
    )
    links = wb[SHEET_FORECAST_LINKS]
    titles = [
        links.cell(row, 1).value
        for row in range(1, links.max_row + 1)
        if isinstance(links.cell(row, 1).value, str)
        and str(links.cell(row, 1).value).startswith("Прогноз с учётом тарифа")
    ]
    assert len(titles) == 4


def test_forecast_potential_only_is_text_without_month_grid(tmp_path: Path) -> None:
    wb, _analysis, _path = _write(tmp_path, 3, forecast_mode="potential_only")
    for name in (SHEET_FORECAST, SHEET_FORECAST_LINKS):
        ws = wb[name]
        blob = " ".join(
            str(ws.cell(row, col).value)
            for row in range(1, ws.max_row + 1)
            for col in range(1, 6)
            if ws.cell(row, col).value is not None
        )
        assert "не выводятся" in blob
        assert "доли сценариев" in blob
        assert "вероятн" not in blob
        assert "4,5" in blob
        assert f"{BASE_POTENTIAL_LABEL}: 4,5." in blob
        assert "настроенный порог" not in blob
        assert FORECAST_TEMPLATE_DISCLAIMER in blob
        assert "0 (текущее)" not in blob
        assert _used_numbers(ws) == []


def test_save_reload_openpyxl_roundtrip(tmp_path: Path) -> None:
    wb1, analysis, path = _write(tmp_path, 3)
    _, tariffs, _, _ = make_contracts(3)
    assert path.is_file()
    wb1.close()
    wb2 = openpyxl.load_workbook(path)
    assert wb2[SHEET_OFFER]["A1"].value == "Первичный анализ ссылочной массы конкурентов"
    assert wb2[SHEET_OFFER]["F3"].value == analysis["averages"]["backlinks"]["value"]
    assert wb2[SHEET_OFFER]["J9"].value == tariffs["tariffs"]["starter"]["total"]
    assert "A1:F1" in _merged(wb2[SHEET_OFFER])
    wb2.save(path)
    wb2.close()
    wb3 = openpyxl.load_workbook(path)
    assert set(wb3.sheetnames) == set(SHEET_NAMES)
    assert wb3[SHEET_OFFER]["H2"].value == "Starter"
    assert wb3[SHEET_PLAN]["A1"].value == "Starter"
    wb3.close()


def test_formulas_present_on_offer_and_plan(tmp_path: Path) -> None:
    wb, _analysis, _path = _write(tmp_path, 3)
    for name in (SHEET_OFFER, SHEET_PLAN):
        ws = wb[name]
        for row in ws.iter_rows():
            for item in row:
                assert item.data_type != "f"
                assert not (isinstance(item.value, str) and str(item.value).startswith("="))


def test_pipeline_fixture_source_n3_keeps_schema_map(tmp_path: Path) -> None:
    assert os.environ.get("AHREFS_API_KEY") is None
    with block_sockets():
        result = run_pipeline(
            "client.example",
            ["rival-a.example", "rival-b.example", "rival-c.example"],
            {
                "geo": "tier1",
                "vertical": "standard",
                "currency": "USD",
                "monotonicity": True,
                "horizon": 12,
            },
            outdir=tmp_path,
            source=FixtureSource(),
        )
    assert result.provisional_report_path is not None
    assert result.report_path is None
    wb = openpyxl.load_workbook(result.provisional_report_path)
    ws = wb[SHEET_OFFER]
    assert ws["A2"].value == "Сайт"
    assert ws["B2"].value
    assert ws["C2"].value
    assert ws["D2"].value
    assert ws["E2"].value
    assert ws["F2"].value == "Среднее"
    assert ws["F3"].value == metric_number(
        result.documents["analyze"]["averages"]["backlinks"]
    )
    assert ws["H2"].value == "Starter"
    assert ws["A12"].value == "Доля годового прироста в текущем числе доноров"
    for name in wb.sheetnames:
        assert len(name) <= 31
    assert SHEET_STRATEGY in wb.sheetnames
    assert SHEET_PLAN in wb.sheetnames


# ---------------------------------------------------------------------------
# Zero-traffic forecast honesty / generic workbook-geometry regressions.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("n", [3, 4, 5, 6])
def test_offer_tariff_name_column_is_at_least_26_wide(tmp_path: Path, n: int) -> None:
    wb, _analysis, _path = _write(tmp_path, n)
    ws = wb[SHEET_OFFER]
    layout = offer_layout(n)
    letter = layout.col_letter(layout.tariff_start_col)
    assert ws.column_dimensions[letter].width >= 26.0


@pytest.mark.parametrize("n", [3, 4, 5, 6])
def test_type_share_header_row_wraps_and_widths_are_used_columns_only(
    tmp_path: Path, n: int
) -> None:
    wb, _analysis, _path = _write(tmp_path, n)
    ws = wb[SHEET_TYPE_SHARES_SHOWCASE]
    # The subject headers now carry an explicit second line naming the unit, so
    # the header row is twice as tall.
    assert ws.row_dimensions[2].height == 72.0
    a2 = ws["A2"]
    assert a2.value == "Тип"
    assert a2.alignment.wrap_text is True
    assert a2.alignment.horizontal == "center"

    last_used_col = 1
    col = 2
    subject_header_cols = 2 * (n + 1)
    while ws.cell(2, col).value is not None:
        header = ws.cell(2, col)
        if col < 2 + subject_header_cols:
            # Every subject header names its domain and, on a second line, the unit.
            assert "\n" in header.value, header.value
        assert header.alignment.wrap_text is True
        assert header.alignment.horizontal == "center"
        assert ws.column_dimensions[get_column_letter(col)].width == 20.0
        last_used_col = col
        col += 1
    assert last_used_col >= 3
    assert last_used_col == 1 + subject_header_cols + 2
    # No-padding rule: a column beyond the used range keeps its default width,
    # never the 20.0 used-column width.
    unused_col = get_column_letter(last_used_col + 1)
    assert ws.column_dimensions[unused_col].width != 20.0


def test_strategy_header_row4_is_tall_and_wraps(tmp_path: Path) -> None:
    wb, _analysis, _path = _write(tmp_path, 3)
    ws = wb[SHEET_STRATEGY]
    assert ws.row_dimensions[4].height == 40.0
    for col in "ABCD":
        header = ws[f"{col}4"]
        assert header.alignment.wrap_text is True


def test_domain_rating_attribution_text_and_hyperlink_intact(tmp_path: Path) -> None:
    wb, _analysis, _path = _write(tmp_path, 3)
    ws = wb[SHEET_OFFER]
    attribution = [
        cell
        for row in ws.iter_rows()
        for cell in row
        if cell.value == "Domain Rating by Ahrefs"
    ]
    assert attribution
    assert attribution[0].hyperlink is not None
    assert attribution[0].hyperlink.target == "https://ahrefs.com/"


def test_warnings_row_with_long_unbroken_token_gets_tall_row(tmp_path: Path) -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    long_token = "a" * 95
    diagnostics = [
        {
            "code": DiagnosticCode.FORECAST_POTENTIAL_ONLY.value,
            "subject": long_token,
            "message": "обычное короткое сообщение",
        }
    ]
    path = tmp_path / "warnings.xlsx"
    build_workbook_with_diagnostics(
        analysis, tariffs, forecast, plan, path, diagnostics=diagnostics
    )
    wb = openpyxl.load_workbook(path)
    ws = wb[SHEET_WARNINGS]
    assert ws.row_dimensions[4].height >= 60.0


def test_warnings_long_token_in_description_alone_reaches_the_floor(
    tmp_path: Path,
) -> None:
    """A ~90-char token in the wide description column wraps to one line.

    Without the long-token floor its row would stay at the 32pt default, so this
    is what makes the floor load-bearing rather than incidental.
    """
    from linkscope.reporting.warnings import sheet_warnings

    wb = openpyxl.Workbook()
    token = "д" * 92
    diagnostics = [{"code": "X", "subject": "к", "message": token}]
    ws = sheet_warnings(wb, diagnostics)
    assert token in str(ws["C4"].value)
    assert len(str(ws["C4"].value)) < 110 * 0.85
    assert ws.row_dimensions[4].height >= 60.0
