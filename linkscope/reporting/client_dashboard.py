"""Reference dashboard populated only from the current canonical workbook."""

from __future__ import annotations

from copy import copy
from math import ceil
from numbers import Real

from openpyxl.chart import Reference
from openpyxl.chart.series import SeriesLabel
from openpyxl.styles import Alignment
from openpyxl.utils import get_column_letter

from linkscope.modules._client_numbers import display_numbers, workbook_number_format
from linkscope.reporting import contracts as C
from linkscope.reporting.client_charts import configure_chart
from linkscope.reporting.client_styles import BLUE, MUTED, compact_money, section, write
from linkscope.reporting.client_template import chart_prototype, paint, row_height
from linkscope.reporting.styles import wrapped_height


def offer_tariff_layout(offer) -> tuple[int, list[int], list[str]]:
    """Discover tariff start column, header rows, and display labels from the offer sheet."""
    qty_col = next(c.column for c in offer[2] if c.value == "Ссылки")
    start = qty_col - 1
    header_rows = [
        r for r in range(2, offer.max_row + 1)
        if offer.cell(r, qty_col).value == "Ссылки"
    ]
    labels = [str(offer.cell(r, start).value or "") for r in header_rows]
    return start, header_rows, labels


def offer_currency_symbol(offer, header_row: int, start: int) -> str:
    """Extract currency symbol from the canonical 'Цена в <sym>' header."""
    raw = str(offer.cell(header_row, start + 2).value or "").strip()
    if raw.startswith("Цена в "):
        sym = raw.removeprefix("Цена в ").strip()
        if sym:
            return sym
    for sym in ("$", "€", "£", "¥"):
        if sym in raw:
            return sym
    return "$"


def benchmark_realistic_row(ws_forecast) -> int:
    """Find the realistic-scenario row of the last (benchmark) tier on the forecast sheet."""
    rows = [
        r for r in range(4, ws_forecast.max_row + 1)
        if ws_forecast.cell(r, 2).value == "Реалистичный"
    ]
    return rows[-1] if rows else 22


def repeated(source, ws, row, col, prototype, *, sheet=None, number=False):
    target = write(ws, row, col, source.value)
    target.number_format = source.number_format
    return paint(target, prototype, sheet=sheet, number=number)


def cards(p):
    ws, analysis = p.output["Дашборд"], p.source[C.SHEET_ANALYSIS]
    section(ws, 3, "Где сайт сейчас относительно конкурентов", 11)
    avg = next(c.column for c in analysis[1] if c.value == "Ориентир по конкурентам")
    labels = ("Домены-доноры", "Доноры без спама", "Domain Rating",
              "Трафик из поиска / мес", "Поисковые запросы", "Рост доноров за год")
    for index, old_row in enumerate((3, 4, 6, 7, 8, 11)):
        col = 1 if index == 0 else index * 2
        end = col if index == 0 else col + 1
        key = get_column_letter(col)
        benchmark, gap = analysis.cell(old_row, avg).value, analysis.cell(old_row, avg + 1).value
        shown = display_numbers({"benchmark": benchmark, "gap": gap})
        hint = _compact_hint(benchmark, shown["benchmark"])
        signed = ("+" if isinstance(gap, Real) and gap > 0 else "") + _compact_hint(gap, shown["gap"])
        values = (labels[index], analysis.cell(old_row, 2).value,
                  f"Ориентир: {hint}", f"{signed} к ориентиру")
        for row, value in enumerate(values, 4):
            target = write(ws, row, col, value)
            paint(target, f"{key}{row}", number=row == 5)
            if row == 5:
                target.number_format = analysis.cell(old_row, 2).number_format
                if isinstance(value, Real) and abs(value) >= 1e9:
                    target.number_format = "0.00E+00"
            if row == 7:
                font = copy(target.font)
                font.color = "FF0037" if isinstance(gap, Real) and gap > 0 else "2E7D32" if isinstance(gap, Real) and gap < 0 else MUTED
                target.font = font
            if col != end:
                ws.merge_cells(start_row=row, start_column=col, end_row=row, end_column=end)
    for row in range(4, 8):
        row_height(ws, row, row)
    target = write(ws, 8, 4, C.DR_ATTRIBUTION_TEXT)
    target.hyperlink = C.DR_ATTRIBUTION_URL
    paint(target, "D6")
    target.fill = copy(paint(ws.cell(8, 6), "A2").fill)
    target.border = copy(ws.cell(8, 6).border)
    ws.merge_cells("D8:E8")


def _compact_hint(value, shown):
    if isinstance(value, Real) and len(str(shown)) > 10:
        return f"{value:.2E}".replace(".", ",")
    return str(shown)


def tariff_grid(p, ws, row, *, unit_column=False):
    """Dynamic tariff grid supporting 1..8 tiers by cloning prototype styles."""
    offer = p.source[C.SHEET_OFFER]
    start, header_rows, _labels = offer_tariff_layout(offer)
    tier_count = len(header_rows)
    offset = 1 if unit_column else 0
    sheet = "Тарифы и план" if unit_column else "Дашборд"
    reference_row = 4 if unit_column else 10
    write(ws, row, 1, "Тип размещения")
    ws.merge_cells(start_row=row, start_column=1, end_row=row + 1, end_column=1)
    if unit_column:
        write(ws, row, 2, "Цена/ед.*")
        write(ws, row + 1, 2, "н/д")
    for index, old_row in enumerate(header_rows):
        col = 2 + offset + index * 2
        proto_col = 2 + offset + min(index, 3) * 2
        repeated(offer.cell(old_row, start), ws, row, col,
                 f"{get_column_letter(proto_col)}{reference_row}", sheet=sheet)
        ws.merge_cells(start_row=row, start_column=col, end_row=row, end_column=col + 1)
        symbol = offer_currency_symbol(offer, old_row, start)
        write(ws, row + 1, col, "шт.")
        write(ws, row + 1, col + 1, symbol)
        for item in range(1, 8):
            target_row = row + item + 1
            repeated(offer.cell(old_row + item, start), ws, target_row, 1,
                     f"A{reference_row + item + 1}", sheet=sheet)
            for old_col, dest, p_dest in (
                (start + 1, col, proto_col),
                (start + 2, col + 1, proto_col + 1),
            ):
                target = repeated(
                    offer.cell(old_row + item, old_col),
                    ws,
                    target_row,
                    dest,
                    f"{get_column_letter(p_dest)}{reference_row + item + 1}",
                    sheet=sheet,
                    number=True,
                )
                if old_col == start + 2:
                    compact_money(target)
            if unit_column and item < 7:
                write(ws, target_row, 2, "н/д")
    max_col = 2 + offset + tier_count * 2
    for target_row in (row, row + 1):
        for col in range(1, max_col):
            proto_c = col if col < 10 + offset else (8 + offset + (col - (10 + offset)) % 2)
            paint(ws.cell(target_row, col),
                  f"{get_column_letter(proto_c)}{reference_row + target_row - row}", sheet=sheet)
        row_height(ws, target_row, reference_row + target_row - row)
    total = row + 8
    write(ws, total, 1, "Итого в месяц")
    paint(ws.cell(total, 1), f"A{reference_row + 8}", sheet=sheet)
    for index in range(tier_count):
        col = 2 + offset + index * 2
        proto_col = 2 + offset + min(index, 3) * 2
        target = write(ws, total, col, sum(ws.cell(r, col).value for r in range(row + 2, total)))
        paint(target, f"{get_column_letter(proto_col)}{reference_row + 8}", sheet=sheet, number=True)
    return total + 2


def real_plan_rows(source):
    headers = [r for r in range(1, source.max_row + 1)
               if source.cell(r, 1).value == "Тип ссылки"]
    if not headers:
        return []
    header = headers[-1]
    rows = []
    for row in range(header + 1, source.max_row + 1):
        if not isinstance(source.cell(row, 4).value, Real):
            break
        rows.append(row)
    return rows


def inline_plan(p, ws, row, *, end=9):
    source = p.source[C.SHEET_PLAN]
    _start, _rows, labels = offer_tariff_layout(p.source[C.SHEET_OFFER])
    benchmark_label = labels[-1] if labels else "Benchmark"
    section(ws, row, f'Первый месяц: что и куда размещаем - тариф "{benchmark_label}"', end + 2)
    cursor = row + 1
    spans = ((1, 1), (2, 5), (6, end - 1), (end, end))
    for index, label in enumerate(("Тип ссылки", "Страница клиента", "Анкор", "Кол-во")):
        col, last = spans[index]
        write(ws, cursor, col, label)
        paint(ws.cell(cursor, col), ("A21", "B21", "F21", "I21")[index], sheet="Дашборд")
        ws.merge_cells(start_row=cursor, start_column=col, end_row=cursor, end_column=last)
    cursor += 1
    rows = real_plan_rows(source)
    for old_row in rows:
        items = [source.cell(old_row, c) for c in range(1, 5)]
        height = max(wrapped_height(item.value, sum(ws.column_dimensions[get_column_letter(c)].width
                     for c in range(first, last + 1)), minimum=15)
                     for item, (first, last) in zip(items, spans, strict=True))
        count = max(1, ceil(height / 350))
        for index, (item, (col, last)) in enumerate(zip(items, spans, strict=True)):
            target = repeated(item, ws, cursor, col, ("A22", "B22", "F22", "I22")[index],
                              sheet="Дашборд")
            ws.merge_cells(start_row=cursor, start_column=col,
                           end_row=cursor + count - 1, end_column=last)
            target.alignment = Alignment(horizontal="center" if index == 3 else "left",
                                         vertical="center", wrap_text=True)
        cursor += count
    write(ws, cursor, 1, "Всего ссылок")
    write(ws, cursor, end, sum(source.cell(r, 4).value for r in rows))
    for col in (1, end):
        paint(ws.cell(cursor, col), "A30" if col == 1 else "I30", sheet="Дашборд")
    return cursor + 2


def traffic_chart(p, *, dashboard=False):
    ws = p.output["Прогноз"]
    _start, _rows, labels = offer_tariff_layout(p.source[C.SHEET_OFFER])
    benchmark_label = labels[-1] if labels else "Benchmark"
    bench_row = benchmark_realistic_row(ws)
    chart = chart_prototype("Дашборд" if dashboard else "Прогноз")
    chart.anchor = None
    chart.title = "Трафик по месяцам" if dashboard else "Реалистичный сценарий"
    chart.width, chart.height = (11.43, 6.746875) if dashboard else (18.9177, 8.38729)
    for row, label, color in ((6, "Без закупки", MUTED), (bench_row, f"С закупкой: {benchmark_label}", BLUE)):
        chart.add_data(Reference(ws, min_col=4, max_col=16, min_row=row), from_rows=True)
        chart.series[-1].tx = SeriesLabel(v=label)
        chart.series[-1].graphicalProperties.line.solidFill = color
        chart.series[-1].graphicalProperties.line.width = 19050
    chart.set_categories(Reference(ws, min_col=4, max_col=16, min_row=3))
    configure_chart(chart, p.output, category_title="Месяц",
                    value_title="Переходы из поиска / месяц", value_format="#,##0")
    return chart


def forecast_summary(p, row):
    ws, source = p.output["Дашборд"], p.output["Прогноз"]
    _start, _rows, labels = offer_tariff_layout(p.source[C.SHEET_OFFER])
    benchmark_label = labels[-1] if labels else "Benchmark"
    bench_row = benchmark_realistic_row(source)
    section(ws, row, f'Ожидаемая динамика трафика, реалистичный сценарий - тариф "{benchmark_label}"', 11)
    if source["D4"].value is None:
        write(ws, row + 1, 1, 'Помесячные числа не выводятся в сохранённом расчёте. См. лист "Прогноз".')
        ws.merge_cells(start_row=row + 1, start_column=1, end_row=row + 1, end_column=11)
        return row + 4
    for col, label in enumerate(("Горизонт", "Без закупки", "С закупкой", "Прирост"), 1):
        write(ws, row + 1, col, label)
        paint(ws.cell(row + 1, col), f"{get_column_letter(col)}33")
    for offset, month in enumerate((0, 3, 6, 9, 12), 2):
        baseline, bought = source.cell(6, 4 + month), source.cell(bench_row, 4 + month)
        for col, value in enumerate(("Сейчас" if month == 0 else month,
                                     baseline.value, bought.value, bought.value - baseline.value), 1):
            write(ws, row + offset, col, value)
            target = paint(ws.cell(row + offset, col), f"{get_column_letter(col)}34", number=True)
            if col in (2, 3):
                target.number_format = (baseline if col == 2 else bought).number_format
            elif col == 4:
                patterns = (baseline.number_format, bought.number_format)
                pattern = ("#,##0" if patterns == ("#,##0", "#,##0") else
                           workbook_number_format(display_numbers({"delta": value})["delta"]))
                if len(pattern) > 14 or abs(value) >= 1e9:
                    pattern = "0.00E+00"
                target.number_format = "+" + pattern + ";-" + pattern + ';"-"'
    ws.add_chart(traffic_chart(p, dashboard=True), f"F{row + 1}")
    return row + 15
