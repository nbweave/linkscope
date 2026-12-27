"""Validate and render the comparative donor-DR tables and chart."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from openpyxl.chart import BarChart, Reference
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from linkscope.reporting.contracts import (
    ANALYSIS_METRIC_ROWS,
    DR_ATTRIBUTION_TEXT,
    DR_ATTRIBUTION_URL,
    DR_TABLE_HEADERS,
    subjects,
)
from linkscope.reporting.errors import ReportError
from linkscope.reporting.styles import FILL_DATA, FILL_HDR, FILL_LBL, cell, column_width, wrapped_height

_DR_SAMPLE_TITLE = "Распределение доноров по DR в собранной выборке"
_DR_CHART_DATA_COL = 16


def _dr_attribution_cell(ws: Worksheet, coord: str) -> None:
    target = cell(ws, coord, DR_ATTRIBUTION_TEXT, italic=True, border=False)
    target.hyperlink = DR_ATTRIBUTION_URL
    target.style = "Hyperlink"


def _bucket_edges(buckets: Sequence[Any]) -> tuple[tuple[Any, Any], ...]:
    edges: list[tuple[Any, Any]] = []
    for item in buckets:
        if not isinstance(item, Mapping):
            raise ReportError("dr_distribution: корзина должна быть объектом")
        edges.append((item.get("dr_min"), item.get("dr_max")))
    return tuple(edges)


def _comparative_dr_subjects(
    analysis: Mapping[str, Any], distribution: Mapping[str, Any]
) -> list[Mapping[str, Any]]:
    client, competitors = subjects(analysis)
    expected_domains = [client["domain"], *(item["domain"] for item in competitors)]
    ordered: list[Any] = [distribution.get("client")]
    raw_comps = distribution.get("competitors")
    if not isinstance(raw_comps, Sequence) or isinstance(raw_comps, (str, bytes)):
        raise ReportError("dr_distribution.competitors обязателен для сравнительного графика")
    ordered.extend(raw_comps)
    if len(ordered) != 1 + len(competitors):
        raise ReportError("dr_distribution не покрывает клиента и всех конкурентов")
    actual_domains = [item.get("domain") if isinstance(item, Mapping) else None for item in ordered]
    if actual_domains != expected_domains:
        raise ReportError("dr_distribution не совпадает с порядком субъектов анализа")
    edges: tuple[tuple[Any, Any], ...] | None = None
    cleaned: list[Mapping[str, Any]] = []
    for item in ordered:
        if not isinstance(item, Mapping):
            raise ReportError("dr_distribution: у субъекта нет корзин DR")
        buckets = item.get("buckets")
        if not isinstance(buckets, Sequence) or isinstance(buckets, (str, bytes)) or not buckets:
            raise ReportError("dr_distribution: у субъекта нет корзин DR")
        pair = _bucket_edges(buckets)
        if any(lo is None or hi is None for lo, hi in pair):
            raise ReportError("dr_distribution: границы корзин не заданы")
        if edges is None:
            edges = pair
        elif pair != edges:
            raise ReportError("границы DR-корзин различаются между субъектами")
        cleaned.append(item)
    return cleaned


def _add_dr_share_chart(
    ws: Worksheet,
    subjects_dr: Sequence[Mapping[str, Any]],
    *,
    data_row: int,
    anchor: str,
) -> None:
    first = subjects_dr[0]
    buckets = [item for item in (first.get("buckets") or []) if isinstance(item, Mapping)]
    header_col = _DR_CHART_DATA_COL
    for offset, subject in enumerate(subjects_dr):
        cell(
            ws,
            f"{get_column_letter(header_col + 1 + offset)}{data_row}",
            subject.get("domain"),
            border=False,
        )
    for bucket_index, bucket in enumerate(buckets):
        row = data_row + 1 + bucket_index
        cell(
            ws,
            f"{get_column_letter(header_col)}{row}",
            f"{bucket.get('dr_min')}-{bucket.get('dr_max')}",
            border=False,
        )
        for series_index, subject in enumerate(subjects_dr):
            series_buckets = [
                item for item in (subject.get("buckets") or []) if isinstance(item, Mapping)
            ]
            share = (
                series_buckets[bucket_index].get("share")
                if bucket_index < len(series_buckets)
                else None
            )
            cell(
                ws,
                f"{get_column_letter(header_col + 1 + series_index)}{row}",
                share,
                border=False,
                numfmt="0.0%",
            )
    chart = BarChart()
    chart.type = "col"
    chart.grouping = "clustered"
    chart.title = _DR_SAMPLE_TITLE
    chart.visible_cells_only = False
    n_series = len(subjects_dr)
    n_cats = len(buckets)
    data = Reference(
        ws,
        min_col=header_col + 1,
        min_row=data_row,
        max_col=header_col + n_series,
        max_row=data_row + n_cats,
    )
    cats = Reference(
        ws,
        min_col=header_col,
        min_row=data_row + 1,
        max_row=data_row + n_cats,
    )
    chart.add_data(data, titles_from_data=True)
    chart.set_categories(cats)
    ws.add_chart(chart, anchor)
    for col in range(header_col, header_col + n_series + 1):
        ws.column_dimensions[get_column_letter(col)].hidden = True


def _write_analysis_dr_section(ws: Worksheet, analysis: Mapping[str, Any]) -> None:
    """Validate DR inputs, then write tables, hidden chart data, chart, attribution."""
    row = 2 + len(ANALYSIS_METRIC_ROWS) + 2
    distribution = analysis.get("dr_distribution")
    if not isinstance(distribution, Mapping):
        raise ReportError("analysis.dr_distribution обязателен для DR-графика")
    subjects_dr = _comparative_dr_subjects(analysis, distribution)
    if subjects_dr:
        heading_row = row
        cell(
            ws,
            f"A{row}",
            _DR_SAMPLE_TITLE,
            bold=True,
            fill=FILL_HDR,
            border=False,
        )
        row += 1
        for subject_dr in subjects_dr:
            cell(ws, f"A{row}", subject_dr.get("domain"), bold=True, fill=FILL_LBL)
            for column, label in enumerate(DR_TABLE_HEADERS, start=2):
                cell(
                    ws,
                    f"{get_column_letter(column)}{row}",
                    label,
                    bold=True,
                    fill=FILL_LBL,
                    wrap=True,
                )
            ws.row_dimensions[row].height = max(
                wrapped_height(label, column_width(ws, column), minimum=42.0)
                for column, label in enumerate(DR_TABLE_HEADERS, start=2)
            )
            row += 1
            for bucket in subject_dr.get("buckets") or []:
                if not isinstance(bucket, Mapping):
                    continue
                cell(ws, f"B{row}", bucket.get("dr_min"), fill=FILL_DATA, align="center")
                cell(ws, f"C{row}", bucket.get("dr_max"), fill=FILL_DATA, align="center")
                cell(ws, f"D{row}", bucket.get("count"), fill=FILL_DATA, align="center")
                cell(
                    ws,
                    f"E{row}",
                    bucket.get("share"),
                    fill=FILL_DATA,
                    align="center",
                    numfmt="0.0%",
                )
                row += 1
        _add_dr_share_chart(
            ws,
            subjects_dr,
            data_row=heading_row,
            anchor=f"F{heading_row}",
        )
        _dr_attribution_cell(ws, f"A{row}")
