# -*- coding: utf-8 -*-
"""Dynamics averages and gaps share the percent unit of their subject cells."""

from __future__ import annotations

from pathlib import Path

from linkscope.reporting.contracts import SHEET_ANALYSIS
from tests.test_report import make_contracts
from tests.test_wave10_client_workbook import _write

DYNAMICS_LABEL = "Доля годового прироста в текущем числе доноров"


def _columns(ws) -> dict[str, int]:
    return {str(ws.cell(1, column).value): column for column in range(1, ws.max_column + 1)}


def _row(ws, label: str) -> int:
    for row in range(1, ws.max_row + 1):
        if ws.cell(row, 1).value == label:
            return row
    raise AssertionError(label)


def test_dynamics_average_and_gap_use_percent_format(tmp_path: Path) -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    analysis["averages"]["dynamics_f"] = 0.5368711035050328
    analysis["gaps"]["dynamics_f"] = -0.417948173603401
    ws = _write(tmp_path, analysis, tariffs, forecast, plan)[SHEET_ANALYSIS]
    columns = _columns(ws)
    row = _row(ws, DYNAMICS_LABEL)
    # This row is median-governed: the primary pair holds the median, the signed
    # mean is in the reference pair. Both keep the percent unit of the subjects.
    for header in (
        "Ориентир по конкурентам",
        "Разрыв к ориентиру",
        "Среднее арифметическое (справочно)",
        "Разрыв к среднему (справочно)",
    ):
        target = ws.cell(row, columns[header])
        assert isinstance(target.value, (int, float))
        assert target.number_format == "0.00%"
    assert ws.cell(row, 2).number_format == "0.00%"


def test_count_rows_show_whole_donors_in_the_summary(tmp_path: Path) -> None:
    ws = _write(tmp_path, *make_contracts(3))[SHEET_ANALYSIS]
    columns = _columns(ws)
    row = _row(ws, "Домены-доноры")
    # Donors are counted in whole units; the cells keep the computed values.
    assert ws.cell(row, columns["Ориентир по конкурентам"]).number_format == "#,##0"
    assert ws.cell(row, columns["Разрыв к ориентиру"]).number_format == "#,##0"
    traffic = _row(ws, "Переходы из поиска в месяц")
    assert (
        ws.cell(traffic, columns["Ориентир по конкурентам"]).number_format == "#,##0"
    )
