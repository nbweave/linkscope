# -*- coding: utf-8 -*-
"""Plan, strategy, forecast, and conclusion worksheet renderers."""

from __future__ import annotations

import math
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Mapping

from openpyxl.workbook import Workbook
from openpyxl.worksheet.worksheet import Worksheet

from linkscope.modules.texts import (
    TextRenderError,
    render_conclusion_blocks as render_text_blocks,
    render_offer_lead as render_text_offer_lead,
)
from linkscope.plan.constants import _BAND_OVERFLOW_CLASS, EXACT_PER_PAGE_CAP
from linkscope.plan.month import band_overflow, exact_band_shortfall
from linkscope.plan.support import _brand_from_host, _formulated_query, _host_of
from linkscope.reporting._delivery_forecast import (
    DELAYED_START_ABSENT as DELAYED_START_ABSENT,
    DELAYED_START_LABEL as DELAYED_START_LABEL,
    DELAYED_START_NOTE as DELAYED_START_NOTE,
    SCENARIO_SHARE_NOTE as SCENARIO_SHARE_NOTE,
    SCENARIO_SHARE_NOUN as SCENARIO_SHARE_NOUN,
    SCENARIO_SHARE_NOUN_PLURAL as SCENARIO_SHARE_NOUN_PLURAL,
    _potential_only_text as _potential_only_text,
    _scenario_weights as _scenario_weights,
    render_forecast as render_forecast,
    render_forecast_links as render_forecast_links,
)
from linkscope.reporting.contracts import (
    LINK_TYPES,
    MAX_SHEET_NAME,
    SHEET_CONCLUSIONS,
    SHEET_PLAN,
    SHEET_STRATEGY,
    TARIFF_LABELS,
    currency_symbol,
    geo_label,
    subjects,
    tariff_display_meta,
    write_tariff_block,
)
from linkscope.reporting.errors import ReportError
from linkscope.reporting.styles import (
    FILL_DATA,
    FILL_HDR,
    FILL_LBL,
    FILL_MON,
    cell,
    column_width,
    wrapped_height,
)

# Qualified names of these four callables stay on this module.
render_forecast.__module__ = __name__
render_forecast_links.__module__ = __name__
_potential_only_text.__module__ = __name__
_scenario_weights.__module__ = __name__


def _type_label(key: str) -> str:
    for contract_key, ru in LINK_TYPES:
        if contract_key == key:
            return ru
    return key


def _home_has_measured_query(plan: Mapping[str, Any], home: str | None) -> bool:
    if not home:
        return False
    months = (plan.get("strategy") or {}).get("months") or []
    return any(
        "position" in query
        for month in months
        for page in month.get("pages") or []
        if page.get("url") == home
        for query in page.get("queries") or []
    )


def _comma(value: Any) -> str:
    return str(value).replace(".", ",")


def _exact_share_disclosure(
    tariff_id: str,
    block: Mapping[str, Any],
    home: str | None = None,
    *,
    home_measured: bool = False,
    label: str | None = None,
) -> str | None:
    """One client sentence when a tariff's anchor shares miss their active bands."""
    shortfall = exact_band_shortfall(block, home=home)
    overflow = band_overflow(block)
    if shortfall is None and not overflow:
        return None
    parts: list[str] = []
    if shortfall is not None:
        minimum = Decimal(shortfall["floor"]).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        parts.append(
            f"доля точных анкоров {_comma(shortfall['share'])} процента "
            f"при целевом минимуме {minimum} процентов"
        )
    for cls, item in overflow.items():
        maximum = Decimal(item["ceiling"]).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        parts.append(
            f"доля {_BAND_OVERFLOW_CLASS[cls]} {_comma(item['share'])} процента "
            f"при целевом максимуме {maximum} процентов"
        )
    display_label = label or TARIFF_LABELS.get(tariff_id, tariff_id)
    figures = f"Тариф {display_label}: {', '.join(parts)}."
    pointer = f' Причина указана в примечании на листе "{SHEET_STRATEGY}".'
    if shortfall is None or not shortfall["saturated"] or home_measured:
        return figures + pointer
    text = (
        f"{figures} На одну страницу мы ставим не более {EXACT_PER_PAGE_CAP} точных "
        "анкоров в месяц, это ограничение срабатывает раньше целевой доли, "
        "и мы его сохраняем."
    )
    if overflow:
        text += (
            f' Почему другие доли выше целевых, сказано в примечании на листе "{SHEET_STRATEGY}".'
        )
    return text


def render_plan(
    wb: Workbook,
    plan: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    settings: Mapping[str, Any],
) -> Worksheet:
    """Render one first-month plan block for each configured tariff."""
    ws = wb.create_sheet(SHEET_PLAN)
    for col, width in zip("ABCD", (24, 56, 40, 12)):
        ws.column_dimensions[col].width = width
    currency = currency_symbol(tariffs, settings)
    meta = tariff_display_meta(tariffs)
    first_month = plan.get("first_month") or {}
    row = 1
    for tariff_id in meta.tier_order:
        label = meta.tier_labels[tariff_id]
        row = write_tariff_block(
            ws,
            row,
            tariff_id,
            tariffs,
            currency,
            label_col="A",
            qty_col="B",
            price_col="C",
            label=label,
        )
        for col, header in zip("ABCD", ("Тип ссылки", "Адрес страницы", "Анкор", "Количество")):
            cell(ws, f"{col}{row}", header, bold=True, fill=FILL_HDR, align="center")
        row += 1
        block = first_month.get(tariff_id) or {}
        rows = list(block.get("rows") or [])
        if not rows:
            cell(ws, f"A{row}", "нет строк плана", italic=True, border=False)
            row += 2
            continue
        for item in rows:
            link_type = item.get("link_type")
            cell(ws, f"A{row}", _type_label(str(link_type)), fill=FILL_LBL)
            cell(ws, f"B{row}", item.get("url"), fill=FILL_DATA)
            cell(ws, f"C{row}", item.get("anchor"), fill=FILL_DATA)
            cell(ws, f"D{row}", item.get("quantity"), fill=FILL_DATA, align="center")
            row += 1
        home = (plan.get("settings") or {}).get("client_homepage_url")
        disclosure = _exact_share_disclosure(
            tariff_id,
            block,
            home=home,
            home_measured=_home_has_measured_query(plan, home),
            label=label,
        )
        if disclosure:
            ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=4)
            cell(ws, f"A{row}", disclosure, border=False, wrap=True, align="left")
            merged_width = sum(column_width(ws, column) for column in range(1, 5))
            ws.row_dimensions[row].height = wrapped_height(
                disclosure, merged_width, minimum=32.0
            )
            row += 1
        row += 2
    cell(ws, f"A{row}", f"Гео: {geo_label(settings)}", bold=True, border=False)
    return ws


def _format_query(item: Mapping[str, Any], url: Any = None) -> str:
    keyword = item.get("keyword") or ""
    position = item.get("position")
    volume = item.get("volume")
    if position is None and volume is None:
        page_url = str(url or "").strip()
        if page_url:
            brand = _brand_from_host(_host_of(page_url) or "site")
            if keyword == _formulated_query(page_url, brand):
                return f"формулировка по адресу страницы: {keyword}"
        return f"{keyword} (нет измеренной позиции и частотности)"
    pos_text = str(position) if position is not None else "нет"
    vol_text = str(volume) if volume is not None else "н/д"
    return f"{keyword} (позиция {pos_text} / частотность {vol_text})"


def _fit_month_comment(ws: Worksheet, start: int, end: int, comment: str) -> None:
    """Give a month's rows any height its column-D comment still lacks.

    The comment sits in one merged block that never grows to fit its text, and the
    rows were sized from URLs and queries only. Spread the missing height over the
    month's rows; never take any away. Each share is rounded up to a quarter point,
    so the saved heights still add up to the need (a third of a point does not).
    """
    needed = wrapped_height(comment, column_width(ws, 4), minimum=0.0)
    reserved = sum(ws.row_dimensions[r].height for r in range(start, end + 1))
    if needed > reserved:
        extra = math.ceil((needed - reserved) / (end - start + 1) * 4) / 4
        for r in range(start, end + 1):
            ws.row_dimensions[r].height += extra


def render_strategy(
    wb: Workbook, analysis: Mapping[str, Any], plan: Mapping[str, Any]
) -> Worksheet:
    """Render the six-month strategy."""
    if len(SHEET_STRATEGY) > MAX_SHEET_NAME:
        raise ReportError(f"имя листа длиннее {MAX_SHEET_NAME}")
    ws = wb.create_sheet(SHEET_STRATEGY)
    for col, width in zip("ABCD", (12, 62, 58, 58)):
        ws.column_dimensions[col].width = width
    strategy = plan.get("strategy") or {}
    domain = (analysis.get("client") or {}).get("domain") or ""
    ws.merge_cells("A1:D1")
    cell(
        ws,
        "A1",
        f"Стратегия ссылочного продвижения {domain} на ближайшие 6 месяцев",
        bold=True,
        fill=FILL_HDR,
        align="center",
    )
    ws.merge_cells("A2:D2")
    intro = strategy.get("intro") or ""
    cell(ws, "A2", intro, border=False, wrap=True, align="left")
    ws.row_dimensions[2].height = wrapped_height(
        intro, sum(column_width(ws, column) for column in range(1, 5)), minimum=55.0
    )
    ws.row_dimensions[4].height = 40.0
    for col, header in zip(
        "ABCD",
        (
            "Месяц",
            "Страница",
            "Рекомендуемые запросы для усиления (позиция / частотность)",
            "Комментарий",
        ),
    ):
        cell(ws, f"{col}4", header, bold=True, fill=FILL_LBL, align="center", wrap=True)

    row = 5
    for month in strategy.get("months") or []:
        pages = list(month.get("pages") or [])
        if not pages:
            continue
        start = row
        for page in pages:
            queries = page.get("queries") or []
            joined = ", ".join(
                _format_query(query, page.get("url")) for query in queries
            )
            cell(ws, f"B{row}", page.get("url"), fill=FILL_DATA, wrap=True)
            cell(ws, f"C{row}", joined, fill=FILL_DATA, wrap=True)
            ws.row_dimensions[row].height = max(
                34.0,
                wrapped_height(joined, column_width(ws, 3)),
                wrapped_height(str(page.get("url") or ""), column_width(ws, 2)),
            )
            row += 1
        end = row - 1
        name = month.get("name") or f"Месяц {month.get('month_index', '')}"
        if end >= start:
            _fit_month_comment(ws, start, end, month.get("comment") or "")
            if end > start:
                ws.merge_cells(start_row=start, start_column=1, end_row=end, end_column=1)
                ws.merge_cells(start_row=start, start_column=4, end_row=end, end_column=4)
            cell(ws, f"A{start}", name, bold=True, fill=FILL_MON, align="center")
            cell(ws, f"D{start}", month.get("comment") or "", wrap=True, align="left")
    comment_row = row + 1
    ws.merge_cells(
        start_row=comment_row,
        start_column=1,
        end_row=comment_row + 2,
        end_column=4,
    )
    final_comment = strategy.get("final_comment") or ""
    cell(
        ws,
        f"A{comment_row}",
        final_comment,
        border=False,
        wrap=True,
        align="left",
    )
    # A merged block never grows to fit its text, and the closing disclosures
    # about authored and exact anchors sit at its end, so size it explicitly.
    merged_width = sum(column_width(ws, column) for column in range(1, 5))
    ws.row_dimensions[comment_row].height = wrapped_height(
        final_comment, merged_width, minimum=16.0
    )
    return ws


def render_conclusion_blocks(
    analysis: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    forecast: Mapping[str, Any],
    settings: Mapping[str, Any],
    plan: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Render four conclusion blocks using identifier substitution."""
    subjects(analysis)
    try:
        return render_text_blocks(analysis, tariffs, forecast, plan or {}, settings)
    except TextRenderError as exc:
        raise ReportError(str(exc)) from exc


def render_offer_lead(
    analysis: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    forecast: Mapping[str, Any],
    settings: Mapping[str, Any],
    plan: Mapping[str, Any] | None = None,
) -> str:
    """Lead paragraph of the offer sheet. Always code-owned, never a narrative block."""
    subjects(analysis)
    try:
        return render_text_offer_lead(analysis, tariffs, forecast, plan or {}, settings)
    except TextRenderError as exc:
        raise ReportError(str(exc)) from exc


_CONCLUSION_TITLES: tuple[tuple[str, str], ...] = (
    ("resume", "Резюме анализа"),
    ("budget", "Варианты бюджета"),
    ("gap", "Сравнение с конкурентами"),
    ("risk", "Ограничения прогноза"),
    ("recommendations", "Рекомендации"),
)


def render_conclusions_from_blocks(
    wb: Workbook,
    blocks: Mapping[str, str],
) -> tuple[Worksheet, dict[str, str]]:
    """Write already-validated conclusion blocks, including optional recommendations."""
    ws = wb.create_sheet(SHEET_CONCLUSIONS)
    ws.column_dimensions["A"].width = 28
    ws.column_dimensions["B"].width = 100
    rendered = {key: str(blocks[key]) for key in ("resume", "budget", "gap", "risk")}
    if blocks.get("recommendations"):
        rendered["recommendations"] = str(blocks["recommendations"])
    cell(ws, "A1", "Выводы и рекомендации", bold=True, fill=FILL_HDR)
    ws.merge_cells("A1:B1")
    row = 3
    for key, title in _CONCLUSION_TITLES:
        if key not in rendered:
            continue
        cell(ws, f"A{row}", title, bold=True, fill=FILL_LBL, wrap=True)
        cell(ws, f"B{row}", rendered[key], wrap=True, align="left")
        ws.row_dimensions[row].height = max(
            wrapped_height(title, column_width(ws, 1), minimum=64.0),
            wrapped_height(rendered[key], column_width(ws, 2), minimum=64.0),
        )
        row += 2
    return ws, rendered


def render_conclusions(
    wb: Workbook,
    analysis: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    forecast: Mapping[str, Any],
    settings: Mapping[str, Any],
    plan: Mapping[str, Any] | None = None,
) -> tuple[Worksheet, dict[str, str]]:
    blocks = render_conclusion_blocks(analysis, tariffs, forecast, settings, plan)
    return render_conclusions_from_blocks(wb, blocks)
