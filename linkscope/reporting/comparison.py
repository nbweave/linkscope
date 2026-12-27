"""Offer and competitor-metric worksheets. Share and DR renderers have separate owners."""

from __future__ import annotations

import math as math
import re as _re
from typing import Any, Mapping, Sequence

from openpyxl.chart import BarChart as BarChart
from openpyxl.chart import Reference as Reference
from openpyxl.utils import get_column_letter
from openpyxl.workbook import Workbook
from openpyxl.worksheet.worksheet import Worksheet

from linkscope.analysis.metrics import competitor_median
from linkscope.modules._client_numbers import (
    MISSING,
    _number,
    comparison_display,
    counted_comparison_display,
    display_counts,
    display_numbers,
    workbook_number_format,
)
from linkscope.reporting.contracts import (
    ANALYSIS_METRIC_ROWS,
    DR_ATTRIBUTION_TEXT as DR_ATTRIBUTION_TEXT,
    DR_ATTRIBUTION_URL as DR_ATTRIBUTION_URL,
    DR_TABLE_HEADERS as DR_TABLE_HEADERS,
    OFFER_DYNAMICS_ROW,
    OFFER_FIRST_METRIC_ROW,
    OFFER_METRIC_ROWS,
    SHEET_ANALYSIS,
    SHEET_OFFER,
    SHEET_TYPE_SHARES_SHOWCASE as SHEET_TYPE_SHARES_SHOWCASE,
    SHEET_TYPE_SHARES_TARIFF as SHEET_TYPE_SHARES_TARIFF,
    TYPE_SHARE_KEYS as TYPE_SHARE_KEYS,
    currency_symbol,
    metric_number,
    price_note,
    subject_metric,
    subjects,
    tariff_display_meta,
    tariff_header_rows,
    validate_competitor_count,
    write_tariff_block,
)
from linkscope.reporting.dr_distribution import (
    _DR_CHART_DATA_COL as _DR_CHART_DATA_COL,
)
from linkscope.reporting.dr_distribution import (
    _DR_SAMPLE_TITLE as _DR_SAMPLE_TITLE,
)
from linkscope.reporting.dr_distribution import (
    _add_dr_share_chart as _add_dr_share_chart,
)
from linkscope.reporting.dr_distribution import (
    _bucket_edges as _bucket_edges,
)
from linkscope.reporting.dr_distribution import (
    _comparative_dr_subjects as _comparative_dr_subjects,
)
from linkscope.reporting.dr_distribution import (
    _dr_attribution_cell,
    _write_analysis_dr_section,
)
from linkscope.reporting.errors import ReportError as ReportError
from linkscope.reporting.layout import OfferLayout, offer_layout
from linkscope.reporting.styles import (
    FILL_DATA,
    FILL_HDR,
    FILL_LBL,
    FILL_OUR,
    cell,
    column_width,
    wrapped_height,
)
from linkscope.reporting.tariff_options import render_tariff_options

# Preserve the historical import paths used by the workbook facade and tests.
from linkscope.reporting.type_shares import (
    _category_sample_size as _category_sample_size,
)
from linkscope.reporting.type_shares import (
    _share_cell as _share_cell,
)
from linkscope.reporting.type_shares import (
    _type_share_basis as _type_share_basis,
)
from linkscope.reporting.type_shares import (
    _write_type_share_headers as _write_type_share_headers,
)
from linkscope.reporting.type_shares import (
    _write_type_share_sample_note as _write_type_share_sample_note,
)
from linkscope.reporting.type_shares import (
    render_type_shares as render_type_shares,
)
from linkscope.reporting.type_shares import (
    render_type_shares_showcase as render_type_shares_showcase,
)
from linkscope.reporting.type_shares import (
    render_type_shares_tariff as render_type_shares_tariff,
)


# The first summary pair a reader meets carries the comparison the sheet stands
# behind. ANALYSIS_AVERAGE_HEADER keeps its name because the saved-workbook check
# imports it to find where the subject columns end.
ANALYSIS_AVERAGE_HEADER = "Ориентир по конкурентам"
ANALYSIS_GAP_HEADER = "Разрыв к ориентиру"
ANALYSIS_MEAN_REFERENCE_HEADER = "Среднее арифметическое (справочно)"
ANALYSIS_MEAN_REFERENCE_GAP_HEADER = "Разрыв к среднему (справочно)"

# Donors and links are counted in whole units. Only the displayed value is
# rounded; the cell keeps the computed number and every calculation is unchanged.
_WHOLE_COUNT_METRICS: frozenset[str] = frozenset(
    {
        "backlinks",
        "referring_domains",
        "referring_domains_non_spam",
        "links_growth_year",
        "referring_domains_growth_year",
        "referring_domains_non_spam_growth_year",
    }
)

# Client comparison uses medians of every available scalar peer observation.
# Stored means remain the calculation and narrative inputs; dofollow/nofollow
# has no scalar aggregation contract and therefore has no benchmark.
_MEDIAN_BENCHMARK_METRICS: tuple[str, ...] = (
    *(key for _label, key, has_average in ANALYSIS_METRIC_ROWS if has_average),
)
# Preserve the historical imported constant name while replacing its narrow,
# unconditional claim about negative growth with the general comparison rule.
GROWTH_MEDIAN_NOTE = (
    'Основное сравнение - в столбцах "Ориентир по конкурентам" и "Разрыв к '
    'ориентиру": по всем числовым строкам ориентир - медиана по конкурентам, '
    "разрыв - медиана минус показатель клиента. Учтены доступные конечные значения "
    "всех конкурентов, включая нули и отрицательный рост. Для долей годового "
    "прироста взята медиана индивидуальных долей. Доли обычных и помеченных ссылок "
    "показаны без общего ориентира. Среднее арифметическое и разрыв к нему сохранены "
    "в справочных столбцах; расчёт тарифов и прогноза, а также выводы используют "
    "эти средние. Значения всех конкурентов показаны без изменений."
)
OFFER_MEAN_REFERENCE_NOTE = (
    'Столбец "Среднее" - среднее арифметическое по конкурентам, справочный '
    'показатель для расчётов тарифов и прогноза. Основное сравнение по медианам '
    'и разрывы к ним показаны на листе "Анализ конкурентов".'
)


def _set_offer_widths(ws: Worksheet, layout: OfferLayout) -> None:
    ws.column_dimensions["A"].width = 30
    for col in layout.domain_cols:
        ws.column_dimensions[get_column_letter(col)].width = 18
    ws.column_dimensions[layout.col_letter(layout.average_col)].width = 12
    ws.column_dimensions[layout.col_letter(layout.gap_col)].width = 4
    ws.column_dimensions[layout.col_letter(layout.tariff_start_col)].width = 26.0
    ws.column_dimensions[layout.col_letter(layout.tariff_qty_col)].width = 9
    ws.column_dimensions[layout.col_letter(layout.tariff_price_col)].width = 12


def _metric_bag(source: Mapping[str, Any], field: str) -> Mapping[str, Any]:
    bag = source.get(field)
    return bag if isinstance(bag, Mapping) else {}


def _row_displays(analysis: Mapping[str, Any], key: str) -> dict[str, str]:
    """The shared comparison group, shown in whole units for counted metrics."""
    if key in _WHOLE_COUNT_METRICS:
        return counted_comparison_display(analysis, key)
    return comparison_display(analysis, key)


def _summary_floor(key: str, summary_format: str) -> int:
    if key in _WHOLE_COUNT_METRICS:
        return 0
    return 2 if summary_format == "#,##0.00" else 0


def _summary_column(
    key: str,
    field: str,
    column: str,
    reference_columns: Mapping[str, str] | None,
) -> str:
    """Where the signed arithmetic mean goes for this row.

    On a row the median governs it moves out of the primary pair into the
    reference pair, so the reader meets the median first.
    """
    if reference_columns is None or key not in _MEDIAN_BENCHMARK_METRICS:
        return column
    return reference_columns[field]


def _write_metric_rows(
    ws: Worksheet,
    analysis: Mapping[str, Any],
    subject_rows: Sequence[Mapping[str, Any]],
    metric_rows: Sequence[tuple[str, str, bool]],
    *,
    first_row: int,
    summary_columns: Sequence[tuple[str, str]],
    summary_format: str,
    minimum_height: float,
    format_dynamics: bool = False,
    reference_columns: Mapping[str, str] | None = None,
) -> None:
    """Share row mechanics, not the two worksheets' formatting policies."""
    for row, (label, key, has_average) in enumerate(metric_rows, start=first_row):
        cell(ws, f"A{row}", label, bold=True, fill=FILL_LBL, wrap=True)
        ws.row_dimensions[row].height = wrapped_height(
            label, column_width(ws, 1), minimum=minimum_height
        )
        displays = _row_displays(analysis, key)
        for column, subject in enumerate(subject_rows, start=2):
            value = subject_metric(subject.get("metrics") or {}, key)
            numfmt = (
                "0.00%"
                if format_dynamics
                and key.startswith("dynamics_")
                and isinstance(value, (int, float))
                else None
            )
            if numfmt is None and isinstance(value, (int, float)):
                identity = "client" if column == 2 else f"competitor_{column - 3}"
                numfmt = workbook_number_format(displays[identity])
            cell(
                ws,
                f"{get_column_letter(column)}{row}",
                MISSING if value is None else value,
                fill=FILL_DATA,
                align="center",
                numfmt=numfmt,
            )
        # A dynamics share is a fraction on every column; its average and gap
        # must not read as plain numbers next to percent subject cells.
        summary_numfmt = (
            "0.00%" if format_dynamics and key.startswith("dynamics_") else summary_format
        )
        for field, column in summary_columns:
            if has_average:
                if not (format_dynamics and key.startswith("dynamics_")):
                    identity = "average" if field == "averages" else "gap"
                    floor = _summary_floor(key, summary_format)
                    summary_numfmt = workbook_number_format(
                        displays[identity], minimum_decimals=floor
                    )
                value = metric_number(_metric_bag(analysis, field).get(key))
                cell(
                    ws,
                    f"{_summary_column(key, field, column, reference_columns)}{row}",
                    MISSING if value is None else value,
                    fill=FILL_DATA,
                    align="center",
                    numfmt=summary_numfmt,
                )
            else:
                cell(ws, f"{column}{row}", None, fill=FILL_DATA)


def _write_offer_comparison_table(
    ws: Worksheet,
    analysis: Mapping[str, Any],
    layout: OfferLayout,
    client: Mapping[str, Any],
    competitors: Sequence[Mapping[str, Any]],
    domains: Sequence[Mapping[str, Any]],
    avg_l: str,
    t0: str,
) -> None:
    """Write offer banners, subject headers, metric rows, dynamics, and attribution."""
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=layout.average_col)
    cell(
        ws,
        "A1",
        "Первичный анализ ссылочной массы конкурентов",
        bold=True,
        fill=FILL_HDR,
        align="center",
    )
    ws.merge_cells(
        start_row=1,
        start_column=layout.tariff_start_col,
        end_row=1,
        end_column=layout.tariff_price_col,
    )
    cell(
        ws,
        f"{t0}1",
        "Индивидуальные тарифы под ваш проект",
        bold=True,
        fill=FILL_HDR,
        align="center",
    )

    heads = ["Сайт", client["domain"]]
    heads.extend(comp["domain"] for comp in competitors)
    heads.append("Среднее")
    for offset, title in enumerate(heads):
        col_idx = 1 + offset
        col = get_column_letter(col_idx)
        if col_idx == layout.label_col or col_idx == layout.average_col:
            fill = FILL_LBL
            color = None
        elif col_idx == layout.client_col:
            fill = FILL_OUR
            color = "FFFFFF"
        else:
            fill = FILL_DATA
            color = None
        cell(ws, f"{col}2", title, bold=True, fill=fill, color=color, align="center")

    _write_metric_rows(
        ws,
        analysis,
        domains,
        OFFER_METRIC_ROWS,
        first_row=OFFER_FIRST_METRIC_ROW,
        summary_columns=(("averages", avg_l),),
        summary_format="#,##0",
        minimum_height=30.0,
    )

    dynamics_label = "Доля годового прироста в текущем числе доноров"
    cell(ws, f"A{OFFER_DYNAMICS_ROW}", dynamics_label, bold=True, fill=FILL_LBL, wrap=True)
    ws.row_dimensions[OFFER_DYNAMICS_ROW].height = wrapped_height(
        dynamics_label, column_width(ws, 1), minimum=42.0
    )
    for col_idx, subject in zip(layout.domain_cols, domains):
        metrics = subject.get("metrics") or {}
        value = subject_metric(metrics, "dynamics_f")
        cell(
            ws,
            f"{get_column_letter(col_idx)}{OFFER_DYNAMICS_ROW}",
            MISSING if value is None else value,
            fill=FILL_DATA,
            align="center",
            numfmt="0.00%",
        )
    cell(ws, f"{avg_l}{OFFER_DYNAMICS_ROW}", None, fill=FILL_DATA)
    _dr_attribution_cell(ws, "A13")
    ws.merge_cells(start_row=14, start_column=1, end_row=14, end_column=layout.average_col)
    cell(ws, "A14", OFFER_MEAN_REFERENCE_NOTE, border=False, wrap=True, italic=True)
    width = sum(column_width(ws, column) for column in range(1, layout.average_col + 1))
    ws.row_dimensions[14].height = wrapped_height(OFFER_MEAN_REFERENCE_NOTE, width, minimum=42.0)


def _equal_tariff_target_note(tariffs: Mapping[str, Any]) -> str:
    """Explain equal money targets without inferring equal purchased baskets."""
    blocks = tariffs.get("tariffs")
    if not isinstance(blocks, Mapping):
        return ""
    meta = tariff_display_meta(tariffs)
    if len(meta.tier_order) < 2:
        return ""
    targets = []
    for tariff_id in meta.tier_order:
        block = blocks.get(tariff_id)
        raw = block.get("target_amount") if isinstance(block, Mapping) else None
        target = _number(raw) if not isinstance(raw, bool) and isinstance(raw, (int, float)) else None
        if target is None or target < 0:
            return ""
        targets.append(target)
    if len(set(targets)) != 1:
        return ""
    cause = ""
    mapping = tariffs.get("target_mapping")
    diagnostics = tariffs.get("diagnostics")
    if (
        isinstance(mapping, Mapping)
        and mapping.get("mode") == "competitor_proposal"
        and isinstance(diagnostics, (list, tuple))
    ):
        for item in diagnostics:
            if not isinstance(item, Mapping) or item.get("code") != "BUDGET_BELOW_MINIMUM":
                continue
            detail = item.get("detail")
            if not isinstance(detail, str):
                continue
            raised = _re.fullmatch(r"real cost (\S+) raised to geo floor (\S+)", detail)
            zero = _re.fullmatch(r"D=0; real uses geo floor (\S+)", detail)
            floor = _number(raised[2] if raised else zero[1] if zero else None)
            cost = _number(raised[1]) if raised else None
            if floor == targets[0] and (
                zero or (cost is not None and 0 <= cost < floor)
            ):
                cause = " из-за минимального бюджета по региону"
                break
    return (
        f" Целевые бюджеты всех тарифов совпадают{cause}. "
        "Итоговые суммы и состав размещений показаны в таблицах."
    )


def render_offer(
    wb: Workbook,
    analysis: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    settings: Mapping[str, Any],
    conclusions_preview: Sequence[str],
) -> Worksheet:
    """Render the comparison and configured tariff blocks on the active sheet."""
    n = validate_competitor_count(analysis)
    layout = offer_layout(n)
    client, competitors = subjects(analysis)
    domains = [client] + competitors
    currency = currency_symbol(tariffs, settings)
    meta = tariff_display_meta(tariffs)
    header_rows = tariff_header_rows(meta.tier_order)

    ws = wb.active
    ws.title = SHEET_OFFER
    _set_offer_widths(ws, layout)

    avg_l = layout.col_letter(layout.average_col)
    t0 = layout.col_letter(layout.tariff_start_col)
    t2 = layout.col_letter(layout.tariff_price_col)
    qty_l = layout.col_letter(layout.tariff_qty_col)

    _write_offer_comparison_table(ws, analysis, layout, client, competitors, domains, avg_l, t0)

    cell(ws, "A16", "Краткий итог и следующий шаг:", bold=True, border=False)
    text_row = 17
    for text in conclusions_preview:
        ws.merge_cells(
            start_row=text_row,
            start_column=1,
            end_row=text_row,
            end_column=layout.average_col,
        )
        cell(ws, f"A{text_row}", text, border=False, wrap=True, align="left")
        preview_width = sum(column_width(ws, column) for column in range(1, layout.average_col + 1))
        ws.row_dimensions[text_row].height = wrapped_height(text, preview_width, minimum=42.0)
        text_row += 1

    for tariff_id in meta.tier_order:
        write_tariff_block(
            ws,
            header_rows[tariff_id],
            tariff_id,
            tariffs,
            currency,
            label_col=t0,
            qty_col=qty_l,
            price_col=t2,
            label=meta.tier_labels[tariff_id],
        )

    note_row = 2 + len(meta.tier_order) * 9
    note = price_note(tariffs, settings, currency)
    note += _equal_tariff_target_note(tariffs)
    if not layout.client_script_compatible:
        note = f"{note} Оформление отчёта предварительное."
    cell(ws, f"{t0}{note_row}", note, border=False, italic=True, wrap=True)
    note_width = sum(
        column_width(ws, column)
        for column in range(layout.tariff_start_col, layout.tariff_price_col + 1)
    )
    ws.row_dimensions[note_row].height = max(
        0.0, wrapped_height(note, note_width, minimum=45.0) - 2 * 15.0
    )
    ws.merge_cells(
        start_row=note_row,
        start_column=layout.tariff_start_col,
        end_row=note_row + 2,
        end_column=layout.tariff_price_col,
    )
    options_last_col = max(layout.tariff_price_col, 4 + len(meta.tier_order))
    render_tariff_options(
        ws, analysis, tariffs, currency,
        last_column=options_last_col, start_row=max(note_row + 4, text_row + 2),
    )
    return ws


def _write_analysis_metric_table(
    ws: Worksheet,
    analysis: Mapping[str, Any],
    client: Mapping[str, Any],
    competitors: Sequence[Mapping[str, Any]],
    subject_rows: Sequence[Mapping[str, Any]],
    avg_col: int,
    gap_col: int,
) -> None:
    """Write the 13-metric header and body before any DR validation."""
    cell(ws, "A1", "Показатель", bold=True, fill=FILL_HDR)
    cell(ws, "B1", client["domain"], bold=True, fill=FILL_OUR, color="FFFFFF", align="center")
    for i, competitor in enumerate(competitors):
        cell(
            ws,
            f"{get_column_letter(3 + i)}1",
            competitor["domain"],
            bold=True,
            fill=FILL_DATA,
            align="center",
        )
    avg_l = get_column_letter(avg_col)
    gap_l = get_column_letter(gap_col)
    reference = {
        "averages": get_column_letter(gap_col + 1),
        "gaps": get_column_letter(gap_col + 2),
    }
    for column, title in (
        (avg_l, ANALYSIS_AVERAGE_HEADER),
        (gap_l, ANALYSIS_GAP_HEADER),
        (reference["averages"], ANALYSIS_MEAN_REFERENCE_HEADER),
        (reference["gaps"], ANALYSIS_MEAN_REFERENCE_GAP_HEADER),
    ):
        cell(ws, f"{column}1", title, bold=True, fill=FILL_LBL, align="center", wrap=True)
        ws.row_dimensions[1].height = max(
            ws.row_dimensions[1].height or 0.0,
            wrapped_height(title, column_width(ws, avg_col), minimum=15.0),
        )

    _write_metric_rows(
        ws,
        analysis,
        subject_rows,
        ANALYSIS_METRIC_ROWS,
        first_row=2,
        summary_columns=(("averages", avg_l), ("gaps", gap_l)),
        summary_format="#,##0.00",
        minimum_height=32.0,
        format_dynamics=True,
        reference_columns=reference,
    )
    _write_median_benchmark(ws, analysis, client, first_row=2, median_col=avg_col)


def _competitor_values(analysis: Mapping[str, Any], key: str) -> list[float]:
    """Every available competitor observation for one metric, nothing dropped."""
    competitors = analysis.get("competitors")
    values: list[float] = []
    if not isinstance(competitors, (list, tuple)):
        return values
    for subject in competitors:
        value = subject_metric(_metric_bag(subject, "metrics"), key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            values.append(float(value))
    return values


def _benchmark_format(key: str, value: float) -> str:
    """A share stays a share; counted rows keep the whole-unit display."""
    if key.startswith("dynamics_"):
        return "0.00%"
    if key in _WHOLE_COUNT_METRICS or key in ("url_traffic", "keywords"):
        return workbook_number_format(display_counts({"v": value})["v"])
    return workbook_number_format(display_numbers({"v": value})["v"], minimum_decimals=2)


def _write_median_benchmark(
    ws: Worksheet,
    analysis: Mapping[str, Any],
    client: Mapping[str, Any],
    *,
    first_row: int,
    median_col: int,
) -> None:
    """Write the median and its gap into the primary pair of the governed rows."""
    median_l = get_column_letter(median_col)
    median_gap_l = get_column_letter(median_col + 1)
    client_metrics = _metric_bag(client, "metrics")
    for row, (_label, key, _has_average) in enumerate(ANALYSIS_METRIC_ROWS, start=first_row):
        if key not in _MEDIAN_BENCHMARK_METRICS:
            continue
        median = competitor_median(_competitor_values(analysis, key))
        ours = subject_metric(client_metrics, key)
        gap = (
            median - float(ours)
            if median is not None and isinstance(ours, (int, float))
            and not isinstance(ours, bool) and math.isfinite(ours)
            else None
        )
        for column, value in ((median_l, median), (median_gap_l, gap)):
            cell(
                ws,
                f"{column}{row}",
                MISSING if value is None else value,
                fill=FILL_DATA,
                align="center",
                numfmt=None if value is None else _benchmark_format(key, value),
            )
    note_row = first_row + len(ANALYSIS_METRIC_ROWS)
    ws.merge_cells(
        start_row=note_row, start_column=1, end_row=note_row, end_column=median_col + 3
    )
    cell(ws, f"A{note_row}", GROWTH_MEDIAN_NOTE, border=False, wrap=True, align="left")
    note_width = sum(column_width(ws, column) for column in range(1, median_col + 4))
    ws.row_dimensions[note_row].height = wrapped_height(
        GROWTH_MEDIAN_NOTE, note_width, minimum=32.0
    )


def render_analysis(wb: Workbook, analysis: Mapping[str, Any]) -> Worksheet:
    """Render all 13 metrics, averages, gaps, and the DR distribution."""
    n = validate_competitor_count(analysis)
    client, competitors = subjects(analysis)
    subject_rows = [client] + competitors
    avg_col = 3 + n
    gap_col = 4 + n
    ws = wb.create_sheet(SHEET_ANALYSIS)
    ws.column_dimensions["A"].width = 32
    for col in range(2, gap_col + 3):
        ws.column_dimensions[get_column_letter(col)].width = 16
    _write_analysis_metric_table(ws, analysis, client, competitors, subject_rows, avg_col, gap_col)
    _write_analysis_dr_section(ws, analysis)
    return ws
