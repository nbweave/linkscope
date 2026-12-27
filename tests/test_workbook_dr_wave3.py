"""Small independent XLSX fixtures for the saved-report DR admission boundary."""

from __future__ import annotations

from hashlib import sha256

import openpyxl
from openpyxl.chart import BarChart, Reference
import pytest

from linkscope.reporting.comparison import ANALYSIS_AVERAGE_HEADER
from linkscope.reporting.contracts import DR_TABLE_HEADERS
from linkscope.reporting.workbook import ReportError, validate_saved_report_workbook


SHEETS = (
    "Предложение по ссылкам", "Анализ конкурентов", "Доли типов витрина",
    "Прогноз", "Прогноз с учётом ссылок",
    "Стратегия на 6 месяцев", "План первого месяца", "Выводы и рекомендации",
    "Предупреждения",
)
TITLE = "Распределение доноров по DR в собранной выборке"
PREFIX = "сохранённая книга "
ERRORS = {
    "subjects": PREFIX + "изменила заголовки субъектов анализа",
    "heading": PREFIX + "потеряла подпись выборки DR",
    "visible": PREFIX + "изменила видимую таблицу DR",
    "empty": PREFIX + "потеряла данные DR-графика",
    "buckets": PREFIX + "рассогласовала DR-корзины",
    "series": PREFIX + "изменила порядок субъектов DR-графика",
    "categories": PREFIX + "рассогласовала категории DR-графика",
    "shares": PREFIX + "рассогласовала значения DR-графика",
}


def test_dr_table_headers_are_the_published_client_wording() -> None:
    """The admission check compares against this exact published tuple."""
    assert DR_TABLE_HEADERS == (
        "Рейтинг от",
        "Рейтинг до",
        "Доноры в выборке, шт.",
        "Доля в выборке",
    )


def literal_book(n=3, heading=4):
    """Two buckets and distinct literal shares; never use the production renderer."""
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name in SHEETS:
        wb.create_sheet(name)
    ws = wb[SHEETS[1]]
    subjects = ["client.example"] + [f"competitor-{index}.example" for index in range(n)]
    for index, subject in enumerate(subjects):
        ws.cell(1, 2 + index, subject)
        ws.cell(heading, 17 + index, subject)
        row = heading + 1 + 3 * index
        for col, value in enumerate((subject, *DR_TABLE_HEADERS), 1):
            ws.cell(row, col, value)
        for offset, (lo, hi) in enumerate(((0, 10), (11, 20)), 1):
            share = (index + offset) / 16
            for col, value in ((2, lo), (3, hi), (4, index + offset), (5, share)):
                ws.cell(row + offset, col, value)
            ws.cell(heading + offset, 16, f"{lo}-{hi}")
            ws.cell(heading + offset, 17 + index, share)
    ws.cell(1, len(subjects) + 2, ANALYSIS_AVERAGE_HEADER)
    ws.cell(heading, 1, TITLE)
    chart = BarChart()
    chart.type = "col"
    chart.grouping = "clustered"
    chart.visible_cells_only = False
    chart.title = TITLE
    chart.add_data(
        Reference(ws, min_col=17, max_col=16 + len(subjects), min_row=heading, max_row=heading + 2),
        titles_from_data=True,
    )
    chart.set_categories(Reference(ws, min_col=16, min_row=heading + 1, max_row=heading + 2))
    ws.add_chart(chart, "H3")
    for name in SHEETS[:2]:
        attribution = wb[name].cell(50, 1, "Domain Rating by Ahrefs")
        attribution.hyperlink = "https://ahrefs.com/"
    return wb


def save_and_validate(wb, path):
    wb.save(path)
    wb.close()
    before = sha256(path.read_bytes()).hexdigest()
    try:
        return validate_saved_report_workbook(path)
    finally:
        assert sha256(path.read_bytes()).hexdigest() == before


@pytest.mark.parametrize("n", [3, 4, 5, 6])
@pytest.mark.parametrize("heading", [4, 19])
def test_saved_projection_accepts_supported_geometry_without_rewriting(tmp_path, n, heading):
    assert save_and_validate(literal_book(n, heading), tmp_path / "report.xlsx") is None


@pytest.mark.parametrize(
    ("patches", "error"),
    [
        ([("F1", None)], "subjects"),
        ([("G1", ANALYSIS_AVERAGE_HEADER)], "subjects"),
        ([("B1", " ")], "subjects"),
        ([("A4", None)], "heading"),
        ([("A45", TITLE)], "heading"),
        ([("B5", "changed")], "visible"),
        ([("B6", None)], "empty"),
        ([("C9", None)], "visible"),
        ([("B9", 1)], "buckets"),
        ([("Q4", "wrong.example")], "series"),
        ([("U4", "extra.example")], "series"),
        ([("P5", None)], "categories"),
        ([("P5", "broken")], "categories"),
        ([("P5", "NaN-10")], "categories"),
        ([("P6", "11-21")], "categories"),
        ([("Q5", None)], "shares"),
        ([("Q5", 0.5)], "shares"),
        ([("T6", 0.5)], "shares"),
        # Competing corruption pins phase and exception precedence.
        ([("B1", " "), ("A4", None)], "subjects"),
        ([("B9", 1), ("Q4", "wrong.example")], "buckets"),
        ([("C9", None), ("P5", "broken")], "visible"),
        ([("Q4", "wrong.example"), ("P5", "broken")], "series"),
        ([("P5", "broken"), ("Q5", 0.5)], "categories"),
    ],
)
def test_saved_projection_rejects_tampering_in_historical_order(tmp_path, patches, error):
    wb = literal_book()
    ws = wb[SHEETS[1]]
    for coordinate, value in patches:
        ws[coordinate] = value
    with pytest.raises(ReportError) as caught:
        save_and_validate(wb, tmp_path / "report.xlsx")
    assert str(caught.value) == ERRORS[error]


def test_categories_are_numeric_not_string_equal_and_shares_keep_tolerance(tmp_path):
    wb = literal_book()
    ws = wb[SHEETS[1]]
    ws["P5"] = "0.00-1E1"
    ws["P6"] = "11.0-20.000"
    ws["Q5"] = ws["E6"].value + 1e-13
    assert save_and_validate(wb, tmp_path / "report.xlsx") is None


def test_count_cells_do_not_substitute_for_share_evidence(tmp_path):
    wb = literal_book()
    ws = wb[SHEETS[1]]
    ws["D6"] = None
    ws["D7"] = "unmeasured"
    assert save_and_validate(wb, tmp_path / "report.xlsx") is None


def test_hidden_projection_failure_precedes_missing_chart(tmp_path):
    wb = literal_book()
    ws = wb[SHEETS[1]]
    ws["Q5"] = 0.5
    ws._charts.clear()
    with pytest.raises(ReportError) as caught:
        save_and_validate(wb, tmp_path / "report.xlsx")
    assert str(caught.value) == ERRORS["shares"]


@pytest.mark.parametrize("corruption", ["formula", "chart-reference", "attribution"])
def test_outer_report_guards_still_reject_corruption(tmp_path, corruption):
    wb = literal_book()
    ws = wb[SHEETS[1]]
    if corruption == "formula":
        ws["J45"] = "=1+1"
    elif corruption == "chart-reference":
        ws._charts[0].series[0].val.numRef.f = "'Анализ конкурентов'!$Q$5:$Q$5"
    else:
        wb[SHEETS[0]]["A50"].hyperlink = "https://other.example/"
    with pytest.raises(ReportError):
        save_and_validate(wb, tmp_path / "report.xlsx")
