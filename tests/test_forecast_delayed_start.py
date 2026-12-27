# -*- coding: utf-8 -*-
"""A delayed scenario must not read as a missing one on the forecast sheets.

A stakeholder reading the zero-traffic demonstration reported that only the
realistic scenario was shown. No code path can do that: both sheets iterate the
frozen SCENARIO_IDS. What the reader saw were the two slower scenarios sitting
at exact zero for their first months, next to two columns that had already
moved. The table now names the first non-zero month of every column and says in
words that those zeros are a later start in the calculation, not absent data.

The annotation is keyed on a leading run of zeros, so the nonzero regime, where
the same spans sit flat at the current traffic, keeps its previous layout.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import openpyxl
import pytest

from linkscope.forecast.constants import TARIFF_IDS
from linkscope.reporting.contracts import SHEET_FORECAST, SHEET_FORECAST_LINKS
from linkscope.reporting.delivery import (
    DELAYED_START_ABSENT,
    DELAYED_START_LABEL,
    DELAYED_START_NOTE,
    SCENARIO_SHARE_NOTE,
    render_forecast,
    render_forecast_links,
)
from linkscope.reporting.workbook import build_workbook
from tests.test_report import make_contracts

# The zero-traffic demonstration: the very pessimistic column leaves zero at
# month 5, the pessimistic one at month 4, the two faster ones at month 2.
_DELAYED = {
    "very_pessimistic": [0, 0, 0, 0, 0, 0.14, 0.46, 1.4, 3.27, 8.88, 17.29, 29.92, 38.34],
    "pessimistic": [0, 0, 0, 0, 0.14, 0.46, 1.4, 3.27, 8.88, 17.29, 29.92, 38.34, 43.95],
    "realistic": [0, 0, 0.14, 0.46, 1.4, 3.27, 8.88, 17.29, 29.92, 38.34, 43.95, 45.35, 46.75],
    "optimistic": [0, 0, 0.21, 0.70, 2.10, 4.90, 13.32, 25.94, 44.88, 57.51, 65.92, 70.13, 72.0],
}
_EXPECTED_STARTS = ["месяц 5", "месяц 4", "месяц 2", "месяц 2"]
_EXPECTED_HEADER = [
    "Очень пессимистичный (доля сценария 5%)",
    "Пессимистичный (доля сценария 20%)",
    "Реалистичный (доля сценария 55%)",
    "Оптимистичный (доля сценария 20%)",
]


def _scenario_set(series: dict[str, list[float]]) -> dict[str, Any]:
    return {sid: {"monthly_organic_traffic": list(values)} for sid, values in series.items()}


def _zero_start_contracts(series: dict[str, list[float]] | None = None):
    analysis, tariffs, forecast, plan = make_contracts(3)
    forecast["current_organic_traffic"] = 0
    forecast["potential_ratio"] = None
    scenario_set = _scenario_set(series or _DELAYED)
    forecast["baseline"] = scenario_set
    forecast["by_tariff"] = {
        tariff_id: _scenario_set(series or _DELAYED) for tariff_id in forecast["by_tariff"]
    }
    return analysis, tariffs, forecast, plan


def _write(tmp_path: Path, analysis, tariffs, forecast, plan):
    path = tmp_path / "report.xlsx"
    build_workbook(analysis, tariffs, forecast, plan, path)
    return openpyxl.load_workbook(path)


def _rows(ws) -> list[list[Any]]:
    return [[ws.cell(row, col).value for col in range(1, 6)] for row in range(1, ws.max_row + 1)]


def _blob(ws) -> str:
    return " ".join(str(value) for row in _rows(ws) for value in row if value is not None)


@pytest.mark.parametrize("sheet", [SHEET_FORECAST, SHEET_FORECAST_LINKS])
def test_delayed_columns_name_their_first_non_zero_month(tmp_path: Path, sheet: str) -> None:
    ws = _write(tmp_path, *_zero_start_contracts())[sheet]
    rows = _rows(ws)
    starts = [row[1:5] for row in rows if row[0] == DELAYED_START_LABEL]
    headers = [row[1:5] for row in rows if row[0] == "Месяц"]
    assert len(starts) == len(headers) == (1 if sheet == SHEET_FORECAST else 4)
    for row in starts:
        assert row == _EXPECTED_STARTS


def test_the_delayed_start_label_is_not_clipped(tmp_path: Path) -> None:
    """Falsifier: the label wraps to three lines in column A of a 32 pt row."""
    from tests.test_wave10_client_workbook import _clipped_cells

    assert _clipped_cells(_write(tmp_path, *_zero_start_contracts())) == []


@pytest.mark.parametrize("sheet", [SHEET_FORECAST, SHEET_FORECAST_LINKS])
def test_delayed_start_row_sits_directly_under_the_header(tmp_path: Path, sheet: str) -> None:
    """A reader skimming the top of the table meets the explanation first."""
    ws = _write(tmp_path, *_zero_start_contracts())[sheet]
    rows = _rows(ws)
    header_rows = [index for index, row in enumerate(rows) if row[0] == "Месяц"]
    for index in header_rows:
        assert rows[index + 1][0] == DELAYED_START_LABEL
        assert rows[index + 2][0] == "0 (текущее)"


@pytest.mark.parametrize("sheet", [SHEET_FORECAST, SHEET_FORECAST_LINKS])
def test_zero_regime_keeps_real_zeros_as_numbers(tmp_path: Path, sheet: str) -> None:
    """Rule: a real zero stays a zero, never a blank and never a dash."""
    ws = _write(tmp_path, *_zero_start_contracts())[sheet]
    rows = _rows(ws)
    month_rows = [row for row in rows if row[0] == "0 (текущее)" or row[0] == "1"]
    assert month_rows
    for row in month_rows:
        for value in row[1:5]:
            assert value == 0
            assert isinstance(value, (int, float))


@pytest.mark.parametrize("sheet", [SHEET_FORECAST, SHEET_FORECAST_LINKS])
def test_notes_explain_the_zeros_and_the_shares(tmp_path: Path, sheet: str) -> None:
    ws = _write(tmp_path, *_zero_start_contracts())[sheet]
    texts = [str(value) for row in _rows(ws) for value in row if isinstance(value, str)]
    assert texts.count(DELAYED_START_NOTE) == 1
    assert texts.count(SCENARIO_SHARE_NOTE) == 1
    assert "отсутствие данных" in DELAYED_START_NOTE
    # TZ 8.2 holds "вероятность" back: the shares are planning shares.
    assert "не являются измеренной вероятностью" in SCENARIO_SHARE_NOTE
    for text in (DELAYED_START_NOTE, SCENARIO_SHARE_NOTE, DELAYED_START_LABEL):
        for forbidden in ("«", "»", "—", "–", '"', "это не "):
            assert forbidden not in text
        assert "\n" not in text
        assert "гарант" not in text.lower()


@pytest.mark.parametrize("sheet", [SHEET_FORECAST, SHEET_FORECAST_LINKS])
def test_scenario_shares_stay_in_every_header(tmp_path: Path, sheet: str) -> None:
    """Anti-regression: the pre 2026-09-02 workbook had no shares at all."""
    for contracts in (_zero_start_contracts(), make_contracts(3)):
        ws = _write(tmp_path, *contracts)[sheet]
        headers = [row[1:5] for row in _rows(ws) if row[0] == "Месяц"]
        assert headers
        for header in headers:
            assert header == _EXPECTED_HEADER


@pytest.mark.parametrize("sheet", [SHEET_FORECAST, SHEET_FORECAST_LINKS])
def test_non_zero_regime_is_not_annotated(tmp_path: Path, sheet: str) -> None:
    """The flat opening of a nonzero series cannot be misread, so it stays plain."""
    ws = _write(tmp_path, *make_contracts(3))[sheet]
    rows = _rows(ws)
    assert not [row for row in rows if row[0] == DELAYED_START_LABEL]
    blob = _blob(ws)
    assert DELAYED_START_NOTE not in blob
    assert DELAYED_START_LABEL not in blob
    assert SCENARIO_SHARE_NOTE in blob
    header_rows = [index for index, row in enumerate(rows) if row[0] == "Месяц"]
    for index in header_rows:
        assert rows[index + 1][0] == "0 (текущее)"


def test_potential_only_stays_a_prose_block_without_the_annotation(tmp_path: Path) -> None:
    """The degraded mode writes no scenario column, so it gains no scenario note."""
    analysis, tariffs, forecast, plan = make_contracts(3, forecast_mode="potential_only")
    wb = _write(tmp_path, analysis, tariffs, forecast, plan)
    for name in (SHEET_FORECAST, SHEET_FORECAST_LINKS):
        blob = _blob(wb[name])
        assert DELAYED_START_LABEL not in blob
        assert DELAYED_START_NOTE not in blob
        assert SCENARIO_SHARE_NOTE not in blob
        assert "не выводятся" in blob


def test_a_column_that_never_leaves_zero_says_so() -> None:
    series = dict(_DELAYED)
    series["very_pessimistic"] = [0] * 13
    zero_tariff_series = {scenario_id: [0] * 13 for scenario_id in series}
    wb = openpyxl.Workbook()
    forecast = {
        "forecast_mode": "full",
        "current_organic_traffic": 0,
        "baseline": _scenario_set(series),
        "by_tariff": {
            tariff_id: _scenario_set(zero_tariff_series) for tariff_id in TARIFF_IDS
        },
    }
    render_forecast(wb, forecast)
    render_forecast_links(wb, forecast)
    ws = wb[SHEET_FORECAST]
    starts = [
        [ws.cell(row, col).value for col in range(2, 6)]
        for row in range(1, ws.max_row + 1)
        if ws.cell(row, 1).value == DELAYED_START_LABEL
    ]
    assert starts == [[DELAYED_START_ABSENT, "месяц 4", "месяц 2", "месяц 2"]]
    tariff_sheet = wb[SHEET_FORECAST_LINKS]
    tariff_starts = [
        [tariff_sheet.cell(row, col).value for col in range(2, 6)]
        for row in range(1, tariff_sheet.max_row + 1)
        if tariff_sheet.cell(row, 1).value == DELAYED_START_LABEL
    ]
    assert tariff_starts == [[DELAYED_START_ABSENT] * 4] * len(TARIFF_IDS)
    for ws in (wb[SHEET_FORECAST], tariff_sheet):
        for row in range(1, ws.max_row + 1):
            if ws.cell(row, 1).value in ("0 (текущее)", *map(str, range(1, 13))):
                assert ws.cell(row, 2).value == 0
                if ws is tariff_sheet:
                    assert [ws.cell(row, col).value for col in range(2, 6)] == [0] * 4
