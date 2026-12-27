# -*- coding: utf-8 -*-
"""Stable report-workbook surface and nine-sheet assembler.

Sheet-family implementations live in :mod:`linkscope.reporting.comparison` and
:mod:`linkscope.reporting.delivery`. Functions remain defined here so callers keep
their existing signatures and ``__module__`` identity.
"""

from __future__ import annotations

import os
import stat
import tempfile
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from math import isclose
from numbers import Real
from pathlib import Path
from typing import Any, Mapping, Sequence

import openpyxl
from openpyxl.chart import BarChart
from openpyxl.utils.cell import range_to_tuple
from openpyxl.workbook import Workbook
from openpyxl.worksheet.worksheet import Worksheet

from linkscope.constants import MAX_COMPETITORS, MIN_COMPETITORS
from linkscope.reporting.comparison import (
    ANALYSIS_AVERAGE_HEADER,
    _DR_CHART_DATA_COL,
    _DR_SAMPLE_TITLE,
    render_analysis as _render_analysis,
    render_offer as _render_offer,
    render_type_shares as _render_type_shares,
    render_type_shares_showcase as _render_type_shares_showcase,
    render_type_shares_tariff as _render_type_shares_tariff,
)
from linkscope.reporting.contracts import (
    ANALYSIS_METRIC_ROWS as ANALYSIS_METRIC_ROWS,
    DEFAULT_SCENARIO_WEIGHTS as DEFAULT_SCENARIO_WEIGHTS,
    DR_ATTRIBUTION_TEXT as DR_ATTRIBUTION_TEXT,
    DR_ATTRIBUTION_URL as DR_ATTRIBUTION_URL,
    DR_TABLE_HEADERS as _DR_TABLE_HEADERS,
    FORECAST_TEMPLATE_DISCLAIMER as FORECAST_TEMPLATE_DISCLAIMER,
    GEO_LABELS as GEO_LABELS,
    LINK_TYPES as LINK_TYPES,
    MAX_SHEET_NAME as MAX_SHEET_NAME,
    OFFER_METRIC_ROWS as OFFER_METRIC_ROWS,
    SCENARIO_IDS as SCENARIO_IDS,
    SCENARIO_LABELS as SCENARIO_LABELS,
    SHEET_ANALYSIS as SHEET_ANALYSIS,
    SHEET_CONCLUSIONS as SHEET_CONCLUSIONS,
    SHEET_FORECAST as SHEET_FORECAST,
    SHEET_FORECAST_LINKS as SHEET_FORECAST_LINKS,
    SHEET_NAMES as SHEET_NAMES,
    SHEET_OFFER as SHEET_OFFER,
    SHEET_PLAN as SHEET_PLAN,
    SHEET_STRATEGY as SHEET_STRATEGY,
    SHEET_TYPE_SHARES_SHOWCASE as SHEET_TYPE_SHARES_SHOWCASE,
    SHEET_TYPE_SHARES_TARIFF as SHEET_TYPE_SHARES_TARIFF,
    TARIFF_HEADER_ROWS as TARIFF_HEADER_ROWS,
    TARIFF_IDS as TARIFF_IDS,
    TARIFF_LABELS as TARIFF_LABELS,
    TYPE_SHARE_KEYS as TYPE_SHARE_KEYS,
    merge_settings as _merge_settings,
    validate_competitor_count as _validate_competitor_count,
    validate_plan as _validate_plan,
)
from linkscope.reporting.delivery import (
    render_conclusion_blocks as _render_conclusion_blocks,
    render_offer_lead as _render_offer_lead,
    render_conclusions as _render_conclusions,
    render_conclusions_from_blocks as _render_conclusions_from_blocks,
    render_forecast as _render_forecast,
    render_forecast_links as _render_forecast_links,
    render_plan as _render_plan,
    render_strategy as _render_strategy,
)
from linkscope.reporting.errors import ReportError
from linkscope.reporting.layout import offer_layout
from linkscope.reporting.warnings import SHEET_WARNINGS as SHEET_WARNINGS
from linkscope.reporting.warnings import sheet_warnings


def resolve_competitor_count(analysis: Mapping[str, Any]) -> int:
    """N from the competitor array; competitor_count is checked when present."""
    return _validate_competitor_count(analysis)


def sheet_offer(
    wb: Workbook,
    analysis: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    settings: Mapping[str, Any],
    conclusions_preview: Sequence[str],
) -> Worksheet:
    """Offer sheet: comparison plus four tariff blocks."""
    return _render_offer(wb, analysis, tariffs, settings, conclusions_preview)


def sheet_analysis(wb: Workbook, analysis: Mapping[str, Any]) -> Worksheet:
    """Analysis sheet: 13 metrics, average, gap, and DR distribution."""
    return _render_analysis(wb, analysis)


def sheet_type_shares(
    wb: Workbook,
    analysis: Mapping[str, Any],
    *,
    basis_key: str,
    sheet_name: str,
    heading: str,
) -> Worksheet:
    """One share basis: only numbers from analysis['type_shares'][basis_key]."""
    return _render_type_shares(
        wb,
        analysis,
        basis_key=basis_key,
        sheet_name=sheet_name,
        heading=heading,
    )


def sheet_type_shares_showcase(wb: Workbook, analysis: Mapping[str, Any]) -> Worksheet:
    return _render_type_shares_showcase(wb, analysis)


OFFER_NEXT_STEP = (
    "Перед выбором тарифа сравните месячные бюджеты и состав размещений в таблицах. "
    f'Выводы и ограничения прогноза - на листе "{SHEET_CONCLUSIONS}", '
    f'показатели каждого конкурента - на листе "{SHEET_ANALYSIS}".'
)


def sheet_type_shares_tariff(wb: Workbook, analysis: Mapping[str, Any]) -> Worksheet:
    """Facade kept for re-exporting callers; the book no longer carries this sheet.

    The non-spam basis is rendered inside the offer sheet under the tariffs.
    """
    return _render_type_shares_tariff(wb, analysis)


def sheet_plan(
    wb: Workbook,
    plan: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    settings: Mapping[str, Any],
) -> Worksheet:
    """One sheet with one first-month plan block per configured tariff."""
    return _render_plan(wb, plan, tariffs, settings)


def sheet_strategy(
    wb: Workbook, analysis: Mapping[str, Any], plan: Mapping[str, Any]
) -> Worksheet:
    """Six-month strategy. Sheet name <= 31 characters."""
    return _render_strategy(wb, analysis, plan)


def sheet_forecast(wb: Workbook, forecast: Mapping[str, Any]) -> Worksheet:
    """Baseline forecast without purchase, or a potential_only text block."""
    return _render_forecast(wb, forecast)


def sheet_forecast_links(
    wb: Workbook,
    forecast: Mapping[str, Any],
    *,
    tariffs: Mapping[str, Any] | None = None,
) -> Worksheet:
    """Configured tariffs x four scenarios, or the potential-only text block."""
    return _render_forecast_links(wb, forecast, tariffs=tariffs)


def build_conclusion_blocks(
    analysis: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    forecast: Mapping[str, Any],
    settings: Mapping[str, Any],
    plan: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Four conclusion blocks: numbers only by identifier substitution."""
    return _render_conclusion_blocks(analysis, tariffs, forecast, settings, plan)


def sheet_conclusions(
    wb: Workbook,
    analysis: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    forecast: Mapping[str, Any],
    settings: Mapping[str, Any],
    plan: Mapping[str, Any] | None = None,
) -> tuple[Worksheet, dict[str, str]]:
    return _render_conclusions(wb, analysis, tariffs, forecast, settings, plan)


def build_workbook(
    analysis: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    forecast: Mapping[str, Any],
    plan: Mapping[str, Any],
    path: str | Path,
    settings: Mapping[str, Any] | None = None,
) -> Path:
    """Build report.xlsx without run-level diagnostics. Returns the path."""
    return build_workbook_with_diagnostics(
        analysis,
        tariffs,
        forecast,
        plan,
        path,
        diagnostics=(),
        settings=settings,
    )


def _cell_is_formula(cell: Any) -> bool:
    if getattr(cell, "data_type", None) == "f":
        return True
    value = getattr(cell, "value", None)
    return isinstance(value, str) and value.startswith("=")


def _formula_count(wb: Workbook) -> int:
    count = 0
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for item in row:
                if _cell_is_formula(item):
                    count += 1
    return count


def _reject_formulas(wb: Workbook) -> None:
    if _formula_count(wb):
        raise ReportError("книга содержит формулы; допускаются только литералы")


def _workbook_values(wb: Workbook) -> dict[tuple[str, str], Any]:
    return {
        (ws.title, item.coordinate): item.value
        for ws in wb.worksheets
        for row in ws.iter_rows()
        for item in row
        if item.value not in (None, "")
    }


def _same_literal_values(
    expected: Mapping[tuple[str, str], Any], actual: Mapping[tuple[str, str], Any]
) -> bool:
    if expected.keys() != actual.keys():
        return False
    for key, wanted in expected.items():
        got = actual[key]
        if (
            isinstance(wanted, Real)
            and not isinstance(wanted, bool)
            and isinstance(got, Real)
            and not isinstance(got, bool)
        ):
            if not isclose(float(wanted), float(got), rel_tol=1e-12, abs_tol=1e-12):
                return False
        elif wanted != got:
            return False
    return True


def _attribution_cells(ws: Worksheet) -> list[Any]:
    """Every cell carrying the Ahrefs attribution text.

    Located by value, never by coordinate: the row of the attribution line is a
    layout decision that is still open, so pinning a coordinate here would
    freeze it.
    """
    return [
        item
        for row in ws.iter_rows()
        for item in row
        if item.value == DR_ATTRIBUTION_TEXT
    ]


def _chart_title_text(chart: Any) -> str:
    """Return the literal chart title written by openpyxl."""
    title = getattr(chart, "title", None)
    if isinstance(title, str):
        return title
    tx = getattr(title, "tx", None)
    rich = getattr(tx, "rich", None)
    parts: list[str] = []
    for paragraph in getattr(rich, "p", ()) or ():
        for run in getattr(paragraph, "r", ()) or ():
            if getattr(run, "t", None) is not None:
                parts.append(str(run.t))
    return "".join(parts)


@dataclass(frozen=True, kw_only=True)
class _VisibleDrProjection:
    """Invocation-local visible evidence, before checking the chart's hidden copy."""

    subjects: list[str]
    heading_row: int
    bucket_count: int
    edges: tuple[tuple[Any, Any], ...] | None
    shares: list[list[Any]]


def _analysis_dr_layout(ws: Worksheet) -> tuple[list[str], int]:
    """Resolve subject order and the unique sample heading before reading data."""
    average_cols = [
        col
        for col in range(2, MAX_COMPETITORS + 4)
        if ws.cell(1, col).value == ANALYSIS_AVERAGE_HEADER
    ]
    if len(average_cols) != 1:
        raise ReportError("сохранённая книга изменила заголовки субъектов анализа")
    subjects = [ws.cell(1, col).value for col in range(2, average_cols[0])]
    if not (
        MIN_COMPETITORS + 1 <= len(subjects) <= MAX_COMPETITORS + 1
        and all(isinstance(item, str) and item.strip() for item in subjects)
    ):
        raise ReportError("сохранённая книга изменила заголовки субъектов анализа")
    heading_rows = [
        row
        for row in range(1, ws.max_row + 1)
        if ws.cell(row, 1).value == _DR_SAMPLE_TITLE
    ]
    if len(heading_rows) != 1:
        raise ReportError("сохранённая книга потеряла подпись выборки DR")
    return subjects, heading_rows[0]


def _first_dr_bucket_count(ws: Worksheet, cursor: int) -> int:
    """Only the first visible block establishes the shared bucket extent."""
    count = 0
    while ws.cell(cursor + count, 1).value in (None, ""):
        if any(ws.cell(cursor + count, col).value in (None, "") for col in (2, 3, 5)):
            break
        count += 1
    if count == 0:
        raise ReportError("сохранённая книга потеряла данные DR-графика")
    return count


def _read_visible_dr_projection(
    ws: Worksheet, subjects: list[str], heading_row: int
) -> _VisibleDrProjection:
    """Validate every visible block before consulting any hidden chart cells."""
    visible_edges: tuple[tuple[Any, Any], ...] | None = None
    visible_shares: list[list[Any]] = []
    cursor = heading_row + 1
    bucket_count = 0
    for subject_index, subject in enumerate(subjects):
        if (
            ws.cell(cursor, 1).value != subject
            or tuple(ws.cell(cursor, col).value for col in range(2, 6))
            != _DR_TABLE_HEADERS
        ):
            raise ReportError("сохранённая книга изменила видимую таблицу DR")
        cursor += 1
        if subject_index == 0:
            bucket_count = _first_dr_bucket_count(ws, cursor)
        edges = tuple(
            (ws.cell(cursor + offset, 2).value, ws.cell(cursor + offset, 3).value)
            for offset in range(bucket_count)
        )
        shares = [ws.cell(cursor + offset, 5).value for offset in range(bucket_count)]
        if any(lo is None or hi is None for lo, hi in edges) or any(
            share is None for share in shares
        ):
            raise ReportError("сохранённая книга изменила видимую таблицу DR")
        if visible_edges is None:
            visible_edges = edges
        elif edges != visible_edges:
            raise ReportError("сохранённая книга рассогласовала DR-корзины")
        visible_shares.append(shares)
        cursor += bucket_count
    return _VisibleDrProjection(
        subjects=subjects,
        heading_row=heading_row,
        bucket_count=bucket_count,
        edges=visible_edges,
        shares=visible_shares,
    )


def _validate_hidden_dr_projection(ws: Worksheet, visible: _VisibleDrProjection) -> None:
    """Compare hidden subjects, categories, then shares against one visible basis."""
    category_col = _DR_CHART_DATA_COL
    hidden_subjects = [
        ws.cell(visible.heading_row, category_col + 1 + index).value
        for index in range(len(visible.subjects))
    ]
    if (
        hidden_subjects != visible.subjects
        or ws.cell(visible.heading_row, category_col + 1 + len(visible.subjects)).value
        not in (None, "")
    ):
        raise ReportError("сохранённая книга изменила порядок субъектов DR-графика")
    if visible.edges is None:  # keep the historical fail-closed guard and order
        raise ReportError("сохранённая книга потеряла данные DR-графика")
    hidden_categories = [
        ws.cell(visible.heading_row + 1 + offset, category_col).value
        for offset in range(visible.bucket_count)
    ]
    for label, (lo, hi) in zip(hidden_categories, visible.edges, strict=True):
        try:
            raw_lo, raw_hi = str(label).split("-", 1)
            matches = Decimal(raw_lo) == Decimal(str(lo)) and Decimal(raw_hi) == Decimal(
                str(hi)
            )
        except (InvalidOperation, ValueError):
            matches = False
        if not matches:
            raise ReportError("сохранённая книга рассогласовала категории DR-графика")
    for subject_index, shares in enumerate(visible.shares):
        hidden_shares = [
            ws.cell(visible.heading_row + 1 + offset, category_col + 1 + subject_index).value
            for offset in range(visible.bucket_count)
        ]
        if not _same_literal_values(
            {("DR", str(index)): value for index, value in enumerate(shares)},
            {("DR", str(index)): value for index, value in enumerate(hidden_shares)},
        ):
            raise ReportError("сохранённая книга рассогласовала значения DR-графика")


def _analysis_subjects_and_dr_rows(ws: Worksheet) -> tuple[list[str], int, int]:
    """Derive chart bounds only after both representations agree, in failure order."""
    subjects, heading_row = _analysis_dr_layout(ws)
    visible = _read_visible_dr_projection(ws, subjects, heading_row)
    _validate_hidden_dr_projection(ws, visible)
    return subjects, heading_row, visible.bucket_count


def _chart_reference(raw: Any) -> tuple[str, tuple[int, int, int, int]] | None:
    if not isinstance(raw, str):
        return None
    try:
        return range_to_tuple(raw)
    except (TypeError, ValueError):
        return None


def _validate_dr_chart(ws: Worksheet) -> None:
    subjects, heading_row, bucket_count = _analysis_subjects_and_dr_rows(ws)
    charts = ws._charts
    if len(charts) != 1:
        raise ReportError("сохранённая книга потеряла обязательный DR-график")
    chart = charts[0]
    if not (
        isinstance(chart, BarChart)
        and chart.type == "col"
        and chart.grouping == "clustered"
        and chart.visible_cells_only is False
        and _chart_title_text(chart) == _DR_SAMPLE_TITLE
        and len(chart.series) == len(subjects)
    ):
        raise ReportError("сохранённая книга изменила обязательный DR-график")

    category_col = _DR_CHART_DATA_COL
    first_data_row = heading_row + 1
    last_data_row = heading_row + bucket_count
    expected_categories = (category_col, first_data_row, category_col, last_data_row)
    for index, series in enumerate(chart.series):
        data_col = category_col + 1 + index
        title_source = getattr(series, "tx", None)
        values_source = getattr(series, "val", None)
        categories_source = getattr(series, "cat", None)
        title_ref = _chart_reference(
            getattr(getattr(title_source, "strRef", None), "f", None)
        )
        values_ref = _chart_reference(
            getattr(getattr(values_source, "numRef", None), "f", None)
        )
        categories_ref = _chart_reference(
            getattr(getattr(categories_source, "numRef", None), "f", None)
        )
        expected_title = (data_col, heading_row, data_col, heading_row)
        expected_values = (data_col, first_data_row, data_col, last_data_row)
        if (
            title_ref != (ws.title, expected_title)
            or values_ref != (ws.title, expected_values)
            or categories_ref != (ws.title, expected_categories)
            or getattr(title_source, "v", None) is not None
            or getattr(values_source, "numLit", None) is not None
            or any(
                getattr(categories_source, name, None) is not None
                for name in ("numLit", "strLit", "strRef", "multiLvlStrRef")
            )
        ):
            raise ReportError("сохранённая книга перепривязала данные DR-графика")


def _check_report_invariants(wb: Workbook) -> None:
    """Assert the expectation-free invariants of an already opened report book.

    These are exactly the facts a cached report.xlsx must still carry for the
    resume gate to reuse it verbatim; they need no reference workbook, so the
    same code serves both the build-time postcondition and the resume check.
    """
    if _formula_count(wb) != 0:
        raise ReportError("сохранённая книга содержит формулы")
    if tuple(wb.sheetnames) != tuple(SHEET_NAMES):
        raise ReportError("сохранённая книга изменила состав или порядок листов")
    # A contract name can be carried by a Chartsheet, which has neither
    # iter_rows nor _charts; without this guard that would surface as an
    # AttributeError instead of a ReportError. The sheet set is wrong in that
    # case, so it reuses the sheet-composition message rather than a new one.
    if not all(isinstance(wb[name], Worksheet) for name in SHEET_NAMES):
        raise ReportError("сохранённая книга изменила состав или порядок листов")
    _validate_dr_chart(wb[SHEET_ANALYSIS])
    for sheet_name in (SHEET_OFFER, SHEET_ANALYSIS):
        found = _attribution_cells(wb[sheet_name])
        if (
            len(found) != 1
            or found[0].hyperlink is None
            or found[0].hyperlink.target != DR_ATTRIBUTION_URL
        ):
            raise ReportError("сохранённая книга потеряла обязательную атрибуцию Ahrefs")


def validate_saved_report_workbook(path: str | Path) -> None:
    """Validate a report.xlsx on disk against its expectation-free invariants.

    Read-only: the workbook is never mutated. Raises :class:`ReportError` on the
    first violated invariant, returns None when the book is intact. Opening the
    file is deliberately left unguarded, so an unreadable or non-xlsx path still
    propagates whatever openpyxl raises (OSError, BadZipFile,
    InvalidFileException, KeyError). Converting those belongs to the fail-closed
    boolean wrapper (:func:`linkscope.pipeline.io.is_valid_report_xlsx`), not here.

    Both reopen modes are exercised because a formula cell and its cached value
    are visible under different modes. ``read_only=True`` is deliberately not
    used: on ReadOnlyWorksheet/ReadOnlyCell the ``_charts`` and ``hyperlink``
    attributes are absent rather than empty, so a read-only pass could only
    either raise or silently accept a stripped chart.
    """
    for kwargs in ({}, {"data_only": True}):
        loaded = openpyxl.load_workbook(path, **kwargs)
        try:
            _check_report_invariants(loaded)
        finally:
            loaded.close()


def _validate_saved_workbook(path: Path, expected: Workbook) -> None:
    """Build-time postcondition: the shared invariants plus what only the
    just-built workbook can tell us - every literal value and the exact chart
    series count.

    The shared helper is applied to the book this loop already has open instead
    of calling :func:`validate_saved_report_workbook`, which would open the file
    twice more; every build in the suite pays this, so the build path stays at
    two opens. The checks keep their order - shared invariants first, then the
    expectation-dependent ones - so messages and precedence are unchanged.
    """
    expected_values = _workbook_values(expected)
    expected_chart_series = len(expected[SHEET_ANALYSIS]._charts[0].series)
    for kwargs in ({}, {"data_only": True}):
        loaded = openpyxl.load_workbook(path, **kwargs)
        try:
            _check_report_invariants(loaded)
            if not _same_literal_values(expected_values, _workbook_values(loaded)):
                mode = "data_only" if kwargs else "normal"
                raise ReportError(f"сохранённая книга изменила литеральные значения ({mode})")
            charts = loaded[SHEET_ANALYSIS]._charts
            if len(charts) != 1 or len(charts[0].series) != expected_chart_series:
                raise ReportError("сохранённая книга потеряла обязательный DR-график")
        finally:
            loaded.close()


def _save_workbook_atomically(wb: Workbook, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    output_mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
    tmp_path: Path | None = None
    try:
        fd, raw_tmp = tempfile.mkstemp(suffix=".xlsx", dir=str(path.parent))
        tmp_path = Path(raw_tmp)
        os.close(fd)
        wb.save(tmp_path)
        _validate_saved_workbook(tmp_path, wb)
        os.chmod(tmp_path, output_mode)
        os.replace(tmp_path, path)
        tmp_path = None
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
    return path


def build_workbook_with_diagnostics(
    analysis: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    forecast: Mapping[str, Any],
    plan: Mapping[str, Any],
    path: str | Path,
    *,
    diagnostics: Sequence[Mapping[str, Any]],
    settings: Mapping[str, Any] | None = None,
    narrative_blocks: Mapping[str, str] | None = None,
) -> Path:
    """Build report.xlsx with the complete run-level diagnostic bag."""
    n = resolve_competitor_count(analysis)
    offer_layout(n)
    merged = _merge_settings(tariffs, plan, settings)
    _validate_plan(plan, tariffs)
    if forecast.get("forecast_mode") not in ("full", "potential_only"):
        raise ReportError("forecast.forecast_mode должен быть full или potential_only")

    use_narrative = narrative_blocks is not None
    if use_narrative:
        blocks = {
            key: str(narrative_blocks[key])
            for key in ("resume", "budget", "gap", "risk")
        }
        if narrative_blocks.get("recommendations"):
            blocks["recommendations"] = str(narrative_blocks["recommendations"])
    else:
        blocks = build_conclusion_blocks(analysis, tariffs, forecast, merged, plan)
    # The lead is code-owned and says what the offer sheet must say first. It is
    # never a copy of the narrative resume, which develops other evidence.
    preview = [
        _render_offer_lead(analysis, tariffs, forecast, merged, plan),
        OFFER_NEXT_STEP,
    ]

    wb = openpyxl.Workbook()
    sheet_offer(wb, analysis, tariffs, merged, preview)
    sheet_analysis(wb, analysis)
    sheet_type_shares_showcase(wb, analysis)
    sheet_forecast(wb, forecast)
    sheet_forecast_links(wb, forecast, tariffs=tariffs)
    sheet_strategy(wb, analysis, plan)
    sheet_plan(wb, plan, tariffs, merged)
    if use_narrative:
        _render_conclusions_from_blocks(wb, blocks)
    else:
        sheet_conclusions(wb, analysis, tariffs, forecast, merged, plan)
    sheet_warnings(wb, diagnostics)

    for name in wb.sheetnames:
        if len(name) > MAX_SHEET_NAME:
            raise ReportError(f"имя листа {name!r} длиннее {MAX_SHEET_NAME}")

    _reject_formulas(wb)
    return _save_workbook_atomically(wb, Path(path))
