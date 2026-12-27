"""Lossless six-sheet projection of the canonical nine-sheet report.

No business calculation is performed here. Each source literal has an exact
destination recorded by the projector; operator codes have hidden source mirrors
while human-readable limitations remain visible. Only known worksheet-reference prose changes.
The old report remains the internal calculation and diagnostics artifact.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from math import ceil, isfinite
from numbers import Real
import re
from typing import Any

from openpyxl.chart import Reference
from openpyxl.formatting.rule import CellIsRule, ColorScaleRule
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import absolute_coordinate, range_to_tuple
from openpyxl.workbook import Workbook

from linkscope.reporting import contracts as C
from linkscope.reporting.client_charts import configure_chart
from linkscope.reporting.client_dashboard import (
    cards,
    forecast_summary,
    inline_plan,
    offer_tariff_layout,
    tariff_grid,
    traffic_chart,
)
from linkscope.reporting.client_template import chart_prototype, paint, row_height
from linkscope.reporting.client_styles import BLUE, fit_header, fit_rows, restyle
from linkscope.reporting.client_styles import monetary_summary, money_precision, section, setup, tariff_headers, write
from linkscope.reporting.errors import ReportError
from linkscope.reporting.warnings import SHEET_WARNINGS

CLIENT_SHEETS = ("Дашборд", "Конкуренты", "Типы доноров", "Прогноз", "Тарифы и план", "Стратегия")
POINTERS = {
    C.SHEET_OFFER: "Тарифы и план", C.SHEET_ANALYSIS: "Конкуренты",
    C.SHEET_TYPE_SHARES_SHOWCASE: "Типы доноров", C.SHEET_FORECAST_LINKS: "Прогноз",
    C.SHEET_PLAN: "Тарифы и план", C.SHEET_STRATEGY: "Стратегия",
    C.SHEET_CONCLUSIONS: "Дашборд", SHEET_WARNINGS: "Стратегия",
}


def client_text(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    # Decide from original names: two mentions of the SAME original sheet are
    # not an editorial duplicate introduced by the nine-to-six projection.
    value = re.sub(r'(?<!\S)(на листе )"([^"\n]+)" и на листе "([^"\n]+)"'
                   r'(?![ \t]+\$?[A-Z]{1,3}\$?\d)(?=$|\s|[.,;:)](?=\s|$))',
                   _coordinated_pointer, value, flags=re.IGNORECASE)
    for old, new in POINTERS.items():
        value = value.replace('"' + old + '"', '"' + new + '"')
    return value


def _coordinated_pointer(match):
    prefix, first, second = match.groups()
    known = {*POINTERS, C.SHEET_FORECAST}
    if (first != second and first in known and second in known
            and POINTERS.get(first, first) == POINTERS.get(second, second)):
        return prefix + '"' + POINTERS.get(first, first) + '"'
    return match.group(0)


@dataclass
class Projection:
    source: Workbook
    output: Workbook = field(default_factory=Workbook)
    bindings: dict[tuple[str, str], tuple[str, str]] = field(default_factory=dict)

    def __post_init__(self):
        self.output.remove(self.output.active)
        for name in CLIENT_SHEETS:
            self.output.create_sheet(name)

    def put(self, source, ws, row: int, col: int):
        target = write(ws, row, col, client_text(source.value))
        restyle(source, target)
        if source.hyperlink:
            target.hyperlink = deepcopy(source.hyperlink)
            target.hyperlink.ref = target.coordinate
        if source.comment:
            target.comment = deepcopy(source.comment)
        if source.value is not None:
            self.bindings[(source.parent.title, source.coordinate)] = (ws.title, target.coordinate)
        return target

    def block(self, source, ws, first: int, last: int, row: int, *, columns=None) -> int:
        columns = columns or {col: col for col in range(1, source.max_column + 1)}
        for old_row in source.iter_rows(min_row=first, max_row=last):
            for item in old_row:
                if item.column in columns and item.value is not None:
                    self.put(item, ws, item.row - first + row, columns[item.column])
        for area in source.merged_cells.ranges:
            if (first <= area.min_row <= area.max_row <= last and
                all(col in columns for col in range(area.min_col, area.max_col + 1))):
                cols = [columns[col] for col in range(area.min_col, area.max_col + 1)]
                if max(cols) - min(cols) + 1 == len(cols):
                    ws.merge_cells(start_row=area.min_row - first + row, start_column=min(cols),
                                   end_row=area.max_row - first + row, end_column=max(cols))
        return row + last - first + 1

    def prose(self, source, ws, row: int, end: int = 10) -> int:
        """Keep one literal across a tall merged region, within Excel row limits."""
        width = sum(ws.column_dimensions[get_column_letter(col)].width or 13
                    for col in range(1, end + 1))
        from linkscope.reporting.styles import wrapped_height
        span = max(1, int(wrapped_height(source.value, width) // 350) + 1)
        self.put(source, ws, row, 1)
        ws.merge_cells(start_row=row, start_column=1, end_row=row + span - 1, end_column=end)
        return row + span + 1

    def table_row(self, items, ws, row: int, spans) -> int:
        from linkscope.reporting.styles import wrapped_height
        height = max(wrapped_height(item.value, sum(
            ws.column_dimensions[get_column_letter(col)].width or 13
            for col in range(first, last + 1))) + 6
            for item, (first, last) in zip(items, spans, strict=True))
        count = max(1, ceil(height / 350))
        for item, (first, last) in zip(items, spans, strict=True):
            if item.value is not None:
                target = self.put(item, ws, row, first)
                if (item.parent.title == C.SHEET_PLAN and item.column == 3
                        and item.parent.cell(item.row, 4).value is None):
                    money_precision(target)
                ws.merge_cells(start_row=row, start_column=first,
                               end_row=row + count - 1, end_column=last)
        return row + count

    def complete(self) -> None:
        missing = [(ws.title, item.coordinate) for ws in self.source
                   for row in ws for item in row
                   if item.value is not None and (ws.title, item.coordinate) not in self.bindings]
        if missing:
            raise ReportError(f"client projection lost source cells: {missing[:8]}")
        self.remap_links()
        for ws in self.output:
            fit_rows(ws)

    def remap_links(self) -> None:
        for (sheet, coord), (dest_sheet, dest_coord) in self.bindings.items():
            link = self.source[sheet][coord].hyperlink
            if link is None:
                continue
            location = link.location or (link.target[1:] if (link.target or "").startswith("#") else None)
            if not location:
                continue
            raw = location if "!" in location else f"'{sheet}'!{location}"
            name, (c1, r1, c2, r2) = range_to_tuple(raw)
            try:
                start = self.bindings[(name, f"{get_column_letter(c1)}{r1}")]
                end = self.bindings[(name, f"{get_column_letter(c2)}{r2}")]
            except KeyError as exc:
                raise ReportError("client hyperlink has no mapped destination") from exc
            if start[0] != end[0]:
                raise ReportError("client hyperlink range crosses projected worksheets")
            target = self.output[dest_sheet][dest_coord].hyperlink
            target.target = None
            target.location = f"'{start[0]}'!{start[1]}:{end[1]}"


def _copy_chart(projection: Projection, source, target) -> None:
    for original in source._charts:
        chart = deepcopy(original)
        for series in chart.series:
            for reference in (getattr(series.tx, "strRef", None),
                              getattr(series.val, "numRef", None),
                              getattr(series.cat, "numRef", None)):
                if reference is not None:
                    name, (c1, r1, c2, r2) = range_to_tuple(reference.f)
                    start = projection.bindings[(name, f"{get_column_letter(c1)}{r1}")]
                    finish = projection.bindings[(name, f"{get_column_letter(c2)}{r2}")]
                    first, last = absolute_coordinate(start[1]), absolute_coordinate(finish[1])
                    reference.f = f"'{target.title}'!{first}" + (f":{last}" if first != last else "")
        chart.width, chart.height = 22, 10
        configure_chart(chart, projection.output, category_title="Диапазон DR",
                        value_title="Доля доноров в выборке", value_format="0%")
        target.add_chart(chart, f"A{target.max_row + 3}")


def competitors(p: Projection) -> None:
    source, ws = p.source[C.SHEET_ANALYSIS], p.output["Конкуренты"]
    # Resolve N from the canonical header, not a sample column count.
    avg = next(col for col in range(1, source.max_column + 1)
               if source.cell(1, col).value == "Ориентир по конкурентам")
    n = avg - 3
    setup(ws, "Анализ конкурентов", (46, 15, 15, 15, 16, 16) + (17,) * n)
    section(ws, 3, "Метрики ссылочного профиля", n + 6)
    columns = {1: 1, 2: 2, avg: 3, avg + 1: 4, avg + 2: 5, avg + 3: 6}
    columns.update({col: col + 4 for col in range(3, avg)})
    p.block(source, ws, 1, 14, 5, columns=columns)
    section(ws, 20, "Распределение доноров по Domain Rating в собранной выборке", 11)
    write(ws, 21, 1, "Чем темнее ячейка, тем больше доля доноров сайта в диапазоне DR.")
    ws.merge_cells("A21:K21")
    write(ws, 22, 1, "Сайт", heading=True)
    _compact_dr_matrix(p, source, ws)
    detail = 26 + n
    detail = p.prose(source["A15"], ws, detail, max(n + 6, 11))
    section(ws, detail, "Подробные границы DR, количества и исходные доли", 11)
    p.block(source, ws, 17, source.max_row, detail + 2)
    for col, dim in source.column_dimensions.items():
        if dim.hidden:
            for index in range(dim.min, dim.max + 1):
                ws.column_dimensions[get_column_letter(index)].hidden = True
    _copy_chart(p, source, ws)
    ws.freeze_panes = "C6"
    ws.print_title_rows = "1:5"
    ws.conditional_formatting.add("D6:D18", CellIsRule(operator="greaterThan", formula=["0"],
                                                     font=Font(color="FF0037")))
    ws.conditional_formatting.add("D6:D18", CellIsRule(operator="lessThan", formula=["0"],
                                                     font=Font(color="2E7D32")))
    _share_heatmap(ws, minimum_row=23)
    for row in range(5, 19):
        for col in range(1, n + 7):
            prototype = min(col, 11)
            paint(ws.cell(row, col), f"{get_column_letter(prototype)}{row}")
    row_height(ws, 5, 5)
    ws.row_dimensions[5].height = max(ws.row_dimensions[5].height, 54)
    for row in range(6, 19):
        ws.cell(row, 1).alignment = Alignment(vertical="center", wrap_text=True)
    write(ws, 4, 1, "Разрыв = ориентир - клиент: положительный - клиент отстаёт, отрицательный - опережает.")
    ws.merge_cells(start_row=4, start_column=1, end_row=4, end_column=n + 6)
    paint(ws["A4"], "A4")
    row_height(ws, 4, 4)


def _reference_cells(workbook, reference):
    name, (c1, r1, c2, r2) = range_to_tuple(reference)
    return [workbook[name].cell(row, col) for row in range(r1, r2 + 1)
            for col in range(c1, c2 + 1)]


def _compact_dr_matrix(p, source, ws):
    if not source._charts:
        return
    series = source._charts[0].series
    if not series:
        return
    reference = series[0].cat.strRef or series[0].cat.numRef
    labels = _reference_cells(p.source, reference.f)
    for col, item in enumerate(labels, 2):
        write(ws, 22, col, item.value, heading=True)
    for index, item in enumerate(series, 23):
        category = item.cat.strRef or item.cat.numRef
        actual_labels = _reference_cells(p.source, category.f)
        values = _reference_cells(p.source, item.val.numRef.f)
        if [c.value for c in actual_labels] != [c.value for c in labels] or len(values) != len(labels):
            raise ReportError("client DR matrix requires matching source categories")
        name = item.tx.v if item.tx.strRef is None else _reference_cells(p.source, item.tx.strRef.f)[0].value
        write(ws, index, 1, name)
        for col, value in enumerate(values, 2):
            target = write(ws, index, col, value.value)
            paint(target, "B23", number=True)


def donor_types(p: Projection) -> None:
    source, ws = p.source[C.SHEET_TYPE_SHARES_SHOWCASE], p.output["Типы доноров"]
    visible = source.max_column
    compact_columns = (visible - 1) // 2 + 1
    setup(ws, "Типы доноров: выборка и оценка всей базы", (40,) + (11,) * (compact_columns - 1))
    offer = p.source[C.SHEET_OFFER]
    basis = next(row for row in range(1, offer.max_row + 1)
                 if str(offer.cell(row, 1).value).startswith("Основа состава тарифов:"))
    counts = next((r for r in range(basis, offer.max_row + 1)
                   if offer.cell(r, 1).value == "Доноров по типам, шт."), None)
    if counts is None or source["A2"].value != "Тип":
        end = p.block(source, ws, 1, source.max_row, 3)
        p.block(offer, ws, basis, offer.max_row, end + 2)
        return
    _compact_donor_grids(source, offer, ws, visible, basis, counts)
    end = _donor_appendix(p, source, ws, count=(visible - 1) // 2)
    section(ws, end + 2, "Доноры без спама: количества, доли и основание тарифов", compact_columns)
    p.block(offer, ws, basis, offer.max_row, end + 4)
    _collapse(ws, end + 4 + counts - basis, end + 4 + counts - basis + 7)
    _bind_donor_counts(p, offer, ws, counts, (visible - 1) // 2)
    _share_heatmap(ws)
    ws.freeze_panes = "B5"


def _compact_donor_grids(source, offer, ws, visible, basis, counts):
    count = (visible - 1) // 2
    names = [str(source.cell(2, 2 + 2 * index).value).split("\n")[0] for index in range(count)]
    names[-1] = "Среднее по конкурентам"
    ws.column_dimensions[get_column_letter(count + 1)].width = 13
    title = ("Полная выборка (спам отдельной строкой), доля в выборке"
             if source["A3"].value == "Спам" else str(source["A1"].value))
    _donor_header(ws, 3, title, names)
    _donor_header(ws, 14, "Доноры без спама в классифицированной выборке", names)
    for index in range(8):
        write(ws, 5 + index, 1, source.cell(3 + index, 1).value)
        for subject in range(count):
            target = write(ws, 5 + index, subject + 2, source.cell(3 + index, 3 + subject * 2).value)
            paint(target, "B5", number=True)
            if isinstance(target.value, Real) and 0 < abs(target.value) < .005:
                target.number_format = "0.0%"
    _donor_sample_rows(offer, ws, count, basis, counts)
    estimate = next((r for r in range(1, source.max_row + 1)
                     if str(source.cell(r, 1).value).startswith("Оценка: ")), None)
    if estimate is None:
        section(ws, 25, "Оценка состава всей базы по типам", count)
        write(ws, 26, 1, "Оценка по типам для всей базы не выделена в сохранённом отчёте; исходная выборка и основание тарифов сохранены.")
        ws.merge_cells(start_row=26, start_column=1, end_row=26, end_column=count + 1)
    else:
        title = next(str(c.value) for cells in source for c in cells[:1]
                     if str(c.value).startswith("Оценка состава всех доноров"))
        _donor_header(ws, 25, title, names[:-1])
        _donor_estimate_rows(source, offer, ws, count, basis, counts, estimate)


def _donor_header(ws, row, title, names):
    section(ws, row, title, len(names) + 1)
    write(ws, row + 1, 1, "Тип", heading=True)
    for col, name in enumerate(names, 2):
        write(ws, row + 1, col, name, heading=True)
    row_height(ws, row + 1, 4)
    fit_header(ws, row + 1, len(names) + 1)


def _donor_sample_rows(offer, ws, count, basis, counts):
    for index in range(7):
        write(ws, 16 + index, 1, offer.cell(counts + index + 1, 1).value)
        for subject in range(count):
            write(ws, 16 + index, subject + 2, offer.cell(counts + index + 1, subject + 2).value)
            paint(ws.cell(16 + index, subject + 2), "H16" if subject == count - 1 else "B16", number=True)
    write(ws, 23, 1, "Доноров без спама в выборке")
    for subject in range(count):
        write(ws, 23, subject + 2, offer.cell(basis + 2, subject + 2).value)
        paint(ws.cell(23, subject + 2), "H23" if subject == count - 1 else "B23", number=True)


def _donor_estimate_rows(source, offer, ws, count, basis, counts, estimate):
    for index in range(7):
        write(ws, 27 + index, 1, offer.cell(counts + index + 1, 1).value)
        for subject in range(count - 1):
            write(ws, 27 + index, subject + 2, source.cell(estimate + index, 2 + subject * 2).value)
    write(ws, 34, 1, "Итого доноров без спама (Ahrefs)")
    write(ws, 35, 1, "Коэффициент пересчёта (всего / выборка без спама)")
    for subject in range(count - 1):
        write(ws, 34, subject + 2, offer.cell(basis + 3, subject + 2).value)
        write(ws, 35, subject + 2, source.cell(estimate - 1, 2 + subject * 2).value)
        ws.cell(35, subject + 2).number_format = "0.0"
    ws["A35"].alignment = Alignment(vertical="center", wrap_text=True)
    status = next((r for r in range(1, source.max_row + 1)
                   if source.cell(r, 1).value == "Основание оценки"), None)
    if status is not None:
        write(ws, 36, 1, source.cell(status, 1).value)
        for subject in range(count - 1):
            target = write(ws, 36, subject + 2, source.cell(status, 2 + subject * 2).value)
            target.alignment = Alignment(vertical="center", wrap_text=True)


def _collapse(ws, first, last):
    ws.row_dimensions.group(first, last, hidden=True)
    ws.row_dimensions[last + 1].collapsed = True


def _bind_donor_counts(p, offer, ws, counts, count):
    for index in range(7):
        for col in range(1, count + 2):
            source, target = offer.cell(counts + index + 1, col), ws.cell(16 + index, col)
            if source.value is not None and source.value == target.value:
                p.bindings[(offer.title, source.coordinate)] = (ws.title, target.coordinate)


def _donor_appendix(p, source, ws, count):
    notes = {}
    start = 37 if any(str(c.value).startswith("Оценка: ") for cells in source for c in cells[:1]) else 29
    section(ws, start, "Основания полной выборки: количества доноров", count + 1)
    for col in range(2, count + 2):
        label = ("Среднее по конкурентам" if col == count + 1 else
                 str(source.cell(2, 2 * col - 2).value).split("\n")[0])
        write(ws, start + 1, col, label, heading=True)
    fit_header(ws, start + 1, count + 1)
    sample = next((c.row for cells in source for c in cells[:1]
                   if c.value == "Размер выборки, доноров"), None)
    spam = next((c.row for cells in source for c in cells[:1]
                 if str(c.value).startswith("Спам")), None)
    for row, source_row in ((start + 2, sample), (start + 3, spam)):
        if source_row is None:
            continue
        write(ws, row, 1, "Размер полной выборки" if row == start + 2 else "Спам в полной выборке")
        for index in range(count):
            p.put(source.cell(source_row, 2 + 2 * index), ws, row, index + 2)
            key = source.title, source.cell(source_row, 2 + 2 * index).coordinate
            if key in p.bindings:
                notes[key] = p.bindings[key]
    cursor = start + 6
    for source_row in range(2, source.max_row + 1):
        item = source.cell(source_row, 1)
        if item.value is not None and all(c.value is None for c in source[source_row][1:]):
            if item.value == ws["A25"].value:
                notes[(source.title, item.coordinate)] = (ws.title, "A25")
            else:
                cursor = p.prose(item, ws, cursor, count + 1)
                notes[(source.title, item.coordinate)] = p.bindings[(source.title, item.coordinate)]
    section(ws, cursor, "Повторные исходные таблицы: разверните сгруппированные строки", count + 1)
    first = cursor + 2
    end = p.block(source, ws, 1, source.max_row, first)
    _collapse(ws, first, end - 1)
    p.bindings.update(notes)
    return end


def _share_heatmap(ws, minimum_row: int = 1) -> None:
    cells = [c.coordinate for row in ws.iter_rows(min_row=minimum_row) for c in row
             if isinstance(c.value, Real) and "%" in c.number_format
             and not ws.column_dimensions[get_column_letter(c.column)].hidden]
    if cells:
        ws.conditional_formatting.add(" ".join(cells), ColorScaleRule(
            start_type="num", start_value=0, start_color="FFFFFF",
            end_type="num", end_value=1, end_color=BLUE))


def tariff_plan(p: Projection) -> None:
    ws, offer = p.output["Тарифы и план"], p.source[C.SHEET_OFFER]
    start, header_rows, _labels = offer_tariff_layout(offer)
    tier_count = len(header_rows)
    grid_cols = max(10, 2 + tier_count * 2)
    setup(ws, "Тарифы и план первого месяца", (22,) + (12,) * (grid_cols - 1))
    section(ws, 3, "Состав тарифов", grid_cols)
    row = tariff_grid(p, ws, 4, unit_column=True)
    row = inline_plan(p, ws, row, end=10)
    section(ws, row, "Все тарифы: подробные исходные планы и ограничения", grid_cols)
    row += 2
    p.put(offer.cell(1, start), ws, row, 1)
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=grid_cols)
    write(ws, row + 1, 1, "Тип размещения", heading=True)
    for index, old_row in enumerate(header_rows):
        col = 2 + index * 2
        p.put(offer.cell(old_row, start), ws, row + 1, col)
        ws.merge_cells(start_row=row + 1, start_column=col, end_row=row + 1, end_column=col + 1)
        for offset in range(2):
            p.put(offer.cell(old_row, start + offset + 1), ws, row + 2, col + offset)
        for offset in range(1, 8):
            for src_col, dest in ((start, 1), (start + 1, col), (start + 2, col + 1)):
                target = p.put(offer.cell(old_row + offset, src_col), ws, row + 2 + offset, dest)
                if src_col == start + 2:
                    money_precision(target)
    tariff_headers(ws, row + 1)
    _collapse(ws, row, row + 9)
    _bind_tariff_grid(p, offer, ws, start, header_rows)
    note_row = header_rows[-1] + 9
    row = p.prose(offer.cell(note_row, start), ws, row + 12, 10)
    write(ws, row, 1, "* Цена единицы не выделена в сохранённом расчёте. Здесь показаны исходные количества и суммы; цена не восстановлена делением.")
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=10)
    section(ws, row + 2, "Первый месяц: отдельный план для каждого тарифа", 10)
    plan = p.source[C.SHEET_PLAN]
    row += 4
    for old_row in range(1, plan.max_row + 1):
        items = [plan.cell(old_row, col) for col in range(1, 5)]
        if items[0].value and all(item.value is None for item in items[1:]):
            row = p.prose(items[0], ws, row, 9)
        else:
            row = p.table_row(items, ws, row, ((1, 1), (2, 5), (6, 8), (9, 9)))
    comp_start = next(
        (r for r in range(1, offer.max_row + 1)
         if offer.cell(r, 1).value == "Как связаны доли типов и состав тарифов"),
        42,
    )
    basis = next(r for r in range(comp_start, offer.max_row + 1)
                 if str(offer.cell(r, 1).value).startswith("Основа состава тарифов:"))
    section(ws, row + 2, "Состав тарифов и отдельные варианты", 9)
    end = p.block(offer, ws, comp_start, basis - 1, row + 4)
    monetary_summary(ws, row + 4, end - 1)
    ws.freeze_panes = "B6"


def _bind_tariff_grid(p, source, ws, start, header_rows):
    for index, header in enumerate(header_rows):
        for offset in range(1, 8):
            for source_col, target_col in ((start, 1), (start + 1, 3 + index * 2),
                                           (start + 2, 4 + index * 2)):
                original = source.cell(header + offset, source_col)
                target = ws.cell(5 + offset, target_col)
                if original.value is not None and original.value == target.value:
                    p.bindings[(source.title, original.coordinate)] = (ws.title, target.coordinate)


def forecasts(p: Projection) -> None:
    ws = p.output["Прогноз"]
    setup(ws, "Прогноз поискового трафика: все тарифы и сценарии", (18, 20) + (8,) * 14)
    for col, label in enumerate(("Вариант", "Сценарий", "Доля*"), 1):
        write(ws, 3, col, label, heading=True)
    _start, _rows, offer_labels = offer_tariff_layout(p.source[C.SHEET_OFFER])
    cursor, notes = 4, []
    expected_counts = []
    month_zero_note_row = max(55, 4 + (1 + len(offer_labels)) * 4 + 31)
    for sheet in (C.SHEET_FORECAST, C.SHEET_FORECAST_LINKS):
        source = p.source[sheet]
        used: set[int] = set()
        headers = [r for r in range(1, source.max_row + 1) if source.cell(r, 1).value == "Месяц"]
        expected_counts.append(len(headers))
        for idx, header in enumerate(headers):
            first_month = _month_zero_row(source, header)
            if sheet == C.SHEET_FORECAST:
                variant = "Без закупки"
            elif idx < len(offer_labels):
                variant = offer_labels[idx]
            else:
                raw_title = str(source.cell(header - 1, 1).value or "")
                variant = raw_title.removeprefix("Прогноз с учётом тарифа ").strip() or f"Тариф {idx + 1}"
            notes.append((source, header - 1, header))
            p.put(source.cell(header, 1), ws, 2, 4)
            for month in range(13):
                p.put(source.cell(first_month + month, 1), ws, 3, 4 + month)
            p.put(source.cell(first_month, 1), ws, month_zero_note_row, 1)
            write(ws, 3, 4, "Сейчас", heading=True)
            _forecast_variant(p, source, header, first_month, ws, cursor, variant)
            notes.append((source, header, header))
            used.update((header - 1, header))
            used.update(range(first_month, first_month + 13))
            cursor += 4
        notes.extend((source, row, max((h for h in headers if h < row), default=None))
                     for row in range(1, source.max_row + 1)
                     if row not in used and any(c.value is not None for c in source[row]))
    if expected_counts not in ([0, 0], [1, len(offer_labels)]):
        raise ReportError("client forecast requires baseline and all configured tariffs")
    last_data_row = cursor - 1
    chart_row = max(33, last_data_row + 5)
    if cursor > 4 and ws["D4"].value is not None:
        ws.add_chart(traffic_chart(p), f"A{chart_row}")
        write(ws, month_zero_note_row, 2, "Обозначение нулевого месяца в исходном расчёте")
        ws.merge_cells(f"B{month_zero_note_row}:P{month_zero_note_row}")
    write(ws, cursor + 2, 1, "* Доля показана текстом из исходной подписи сценария. Точные веса и взвешенные значения не восстановлены из округлённых подписей.")
    ws.merge_cells(start_row=cursor + 2, start_column=1, end_row=cursor + 2, end_column=16)
    notes_head = max(cursor + 5, month_zero_note_row + 1)
    section(ws, notes_head, "Условия расчёта и ограничения", 16)
    _forecast_annotations(p, ws, notes, notes_head + 2)
    ws.freeze_panes = "D4"
    if ws["D4"].value is not None:
        ws.auto_filter.ref = f"A3:P{last_data_row}"
        ws.conditional_formatting.add(f"D4:P{last_data_row}", ColorScaleRule(
            start_type="min", start_color="FFFFFF", end_type="max", end_color=BLUE))


def _forecast_variant(p, source, header, first_month, ws, cursor, variant):
    for index in range(4):
        label = str(source.cell(header, index + 2).value)
        name, share = _scenario_label(label)
        write(ws, cursor + index, 1, variant)
        write(ws, cursor + index, 2, name)
        write(ws, cursor + index, 3, share)
        for col in range(1, 4):
            paint(ws.cell(cursor + index, col), f"{get_column_letter(col)}4")
            if col in (1, 2):
                ws.cell(cursor + index, col).alignment = Alignment(vertical="center", wrap_text=True)
        for month in range(13):
            p.put(source.cell(first_month + month, index + 2), ws,
                  cursor + index, 4 + month)
            paint(ws.cell(cursor + index, 4 + month), "D4")


def _forecast_annotations(p, ws, notes, cursor):
    repeated, shared = [], {}
    tail_starts, tail_ends = {}, {}
    for source, _, _ in notes:
        if source.title not in tail_starts:
            headers = [r for r in range(1, source.max_row + 1)
                       if source.cell(r, 1).value == "Месяц"]
            tail_starts[source.title] = max(
                (_month_zero_row(source, h) + 13 for h in headers), default=1)
            tail_ends[source.title] = _forecast_tail_end(source, tail_starts[source.title])
    for source, row, header in notes:
        if _repeated_forecast_label(source, row, header):
            repeated.append((source, row, header))
        else:
            item = source.cell(row, 1)
            # Only plain explanatory tails shared across the TWO source sheets.
            # Raw text must match: pointer rewrites, whitespace, tariff context,
            # comments and hyperlinks cannot turn distinct evidence into aliases.
            shareable = (tail_starts[source.title] <= row < tail_ends[source.title]
                         and isinstance(item.value, str) and not item.comment and not item.hyperlink
                         and not item.font.bold and not item.font.italic and not item.font.underline
                         and all(c.value is None for c in source[row][1:]))
            # Equal wording below different earlier tail prose can carry a
            # different source-local association. Require the same raw prefix.
            key = (item.value, _forecast_tail_context(source, tail_starts[source.title], row)) if shareable else None
            candidates = shared.setdefault(key, []) if shareable else []
            previous = next((key for key in candidates if key[0] != source.title), None)
            if previous is not None:
                # Consume once: preserve each original sheet's multiplicity even
                # when one source repeats the same tail note more often.
                candidates.remove(previous)
                p.bindings[(source.title, item.coordinate)] = p.bindings[previous]
                continue
            cursor = _forecast_note(p, source, row, header, ws, cursor)
            if shareable:
                candidates.append((source.title, item.coordinate))
    if repeated:
        section(ws, cursor + 1, "Повторные исходные подписи сценариев: разверните строки", 16)
        first = cursor + 3
        cursor = first
        for source, row, header in repeated:
            cursor = _forecast_note(p, source, row, header, ws, cursor)
        _collapse(ws, first, cursor - 1)


def _forecast_tail_end(source, first):
    """A tail heading/table establishes local context for every following note."""
    for row in range(first, source.max_row + 1):
        item = source.cell(row, 1)
        emphasized = item.font.bold or item.font.italic or item.font.underline
        if (isinstance(item.value, str) and (emphasized or item.comment or item.hyperlink)
                or any(c.value is not None for c in source[row][1:])):
            return row
    return source.max_row + 1


def _forecast_tail_context(source, first, row):
    return tuple(tuple((c.column, c.value) for c in source[r] if c.value is not None)
                 for r in range(first, row) if any(c.value is not None for c in source[r]))


def _repeated_forecast_label(source, row, header):
    if header is None:
        return False
    if row == header - 1:
        val = str(source.cell(row, 1).value or "")
        return (
            val == "Исходный прогноз без закупки ссылок"
            or val.startswith("Прогноз с учётом тарифа ")
        )
    if row == header:
        for item in source[row][1:5]:
            if _scenario_label(str(item.value))[1] == "н/д":
                return False
        return True
    return False


def _scenario_label(label):
    name, separator, share = label.partition(" (доля сценария ")
    if name in C.SCENARIO_LABELS.values() and separator and re.fullmatch(r"\d+(?:[.,]\d+)?%\)", share):
        return name, share[:-1]
    return label, "н/д"


def _month_zero_row(source, header: int) -> int:
    candidates = [r for r in range(header + 1, min(header + 6, source.max_row + 1))
                  if source.cell(r, 1).value == "0 (текущее)"]
    if len(candidates) != 1:
        raise ReportError("client forecast requires an unambiguous month zero")
    first = candidates[0]
    for month in range(13):
        expected = ("0 (текущее)",) if month == 0 else (month, str(month))
        if source.cell(first + month, 1).value not in expected:
            raise ReportError("client forecast requires all months 0..12")
        for col in range(2, 6):
            value = source.cell(first + month, col).value
            if isinstance(value, bool) or not isinstance(value, Real) or not isfinite(value):
                raise ReportError("client forecast requires finite monthly values")
    return first


def _forecast_note(p, source, row, header, ws, cursor):
    items = [source.cell(row, col) for col in range(1, 6)]
    if all(item.value is None for item in items[1:]):
        return p.prose(items[0], ws, cursor, 15)
    if header is None:
        raise ReportError("client forecast annotation has no scenario context")
    section(ws, cursor, str(source.cell(header - 1, 1).value), 15)
    if row == header:
        for index in range(4):
            cursor = p.prose(source.cell(row, index + 2), ws, cursor, 16)
        return cursor + 1
    for index in range(4):
        first = 4 + index * 3
        write(ws, cursor + 1, first, source.cell(header, index + 2).value, heading=True)
        ws.merge_cells(start_row=cursor + 1, start_column=first,
                       end_row=cursor + 1, end_column=first + 2)
    return p.table_row(items, ws, cursor + 2, ((1, 3), (4, 6), (7, 9), (10, 12), (13, 15))) + 2


def strategy(p: Projection) -> None:
    ws, source = p.output["Стратегия"], p.source[C.SHEET_STRATEGY]
    setup(ws, "Стратегия на 6 месяцев", (44, 40, 9, 11) + (6,) * 6)
    # Existing rendered query wording preserves measured/formulated distinctions.
    months, current = [], None
    for row in range(5, source.max_row + 1):
        if source.cell(row, 1).value and source.cell(row, 2).value:
            current = {"name": source.cell(row, 1).value, "pages": []}
            months.append(current)
        if current is not None and source.cell(row, 2).value:
            current["pages"].append((source.cell(row, 2).value, source.cell(row, 3).value))
    section(ws, 3, "Страницы и запросы по месяцам", 10)
    for col, label in enumerate(["Страница клиента", "Запросы (позиция / частотность)"] +
                                [None, None] + [f"М{index + 1}" for index in range(len(months))], 1):
        write(ws, 4, col, label, heading=True)
    ws.merge_cells("B4:D4")
    pages = list(dict.fromkeys(pair for month in months for pair in month["pages"]))
    row = 5
    for url, queries in pages:
        row = _strategy_matrix_row(ws, row, url, queries, months)
    write(ws, row, 1, "Уникальных страниц в работе", heading=True)
    for col, month in enumerate(months, 5):
        write(ws, row, col, len({url for url, _ in month["pages"]}))
    section(ws, row + 2, "Комментарий расчёта по месяцам", 10)
    write(ws, row + 3, 1, "Месяц", heading=True)
    write(ws, row + 3, 2, "Комментарий", heading=True)
    ws.merge_cells(start_row=row + 3, start_column=2, end_row=row + 3, end_column=10)
    _strategy_details(p, source, ws, row + 4)
    ws.freeze_panes = "A5"


def _strategy_details(p, source, ws, cursor):
    visible = {}
    for old_row in range(5, source.max_row + 1):
        if source.cell(old_row, 1).value and source.cell(old_row, 4).value:
            cursor = p.table_row([source.cell(old_row, c) for c in (1, 4)], ws, cursor,
                                 ((1, 1), (2, 10)))
            for col in (1, 4):
                key = source.title, source.cell(old_row, col).coordinate
                visible[key] = p.bindings[key]
    for old_row in range(2, source.max_row + 1):
        items = list(source[old_row][:4])
        if items[0].value is not None and all(c.value is None for c in items[1:]):
            cursor = p.prose(items[0], ws, cursor, 10)
            key = source.title, items[0].coordinate
            visible[key] = p.bindings[key]
    section(ws, cursor + 2, "Повторное исходное представление стратегии: разверните строки", 10)
    cursor += 4
    write(ws, cursor, 1, "Запросы сохранены целиком с исходными позициями и частотностью. Свободный текст не разделён на числовые поля, чтобы не исказить формулировки и отсутствие измерений.")
    ws.merge_cells(start_row=cursor, start_column=1, end_row=cursor, end_column=10)
    cursor += 2
    first = cursor
    for old_row in range(1, source.max_row + 1):
        items = [source.cell(old_row, col) for col in range(1, 5)]
        if items[0].value and all(item.value is None for item in items[1:]):
            cursor = p.prose(items[0], ws, cursor, 10)
        else:
            cursor = p.table_row(items, ws, cursor, ((1, 1), (2, 4), (5, 7), (8, 10)))
    _collapse(ws, first, cursor - 1)
    p.bindings.update(visible)


def _strategy_matrix_row(ws, row, url, queries, months):
    from linkscope.reporting.styles import wrapped_height
    count = max(1, ceil(max(wrapped_height(url, 44), wrapped_height(queries, 62)) / 350))
    for col, value in ((1, url), (2, queries)):
        write(ws, row, col, value)
        paint(ws.cell(row, col), "A5" if col == 1 else "B5")
        ws.merge_cells(start_row=row, start_column=col, end_row=row + count - 1, end_column=1 if col == 1 else 4)
    for col, month in enumerate(months, 5):
        target = write(ws, row, col, 1 if (url, queries) in month["pages"] else None)
        target.number_format = '[=1]"●";;'
        paint(target, "E5")
        ws.merge_cells(start_row=row, start_column=col, end_row=row + count - 1, end_column=col)
    return row + count


def dashboard(p: Projection) -> None:
    ws, analysis = p.output["Дашборд"], p.source[C.SHEET_ANALYSIS]
    setup(ws, f"Линкбилдинг стратегия · {analysis['B1'].value}", (26,) + (13,) * 10)
    cards(p)
    section(ws, 9, "Варианты бюджета", 11)
    cursor = tariff_grid(p, ws, 10)
    cursor = inline_plan(p, ws, cursor)
    cursor = forecast_summary(p, cursor)
    _offer_remaining(p)
    _donor_chart(p, f"A{cursor}")
    _dashboard_disclosures(p, cursor + 16)


def _dashboard_disclosures(p: Projection, cursor: int) -> None:
    ws = p.output["Дашборд"]
    conclusions = p.source[C.SHEET_CONCLUSIONS]
    cursor, first = _disclosure_heading(p, conclusions, ws, cursor,
                                        "Выводы, рекомендации и ограничения")
    for row in range(first, conclusions.max_row + 1):
        items = [conclusions.cell(row, col) for col in (1, 2)]
        if items[0].value == ws["A9"].value and items[1].value is not None:
            # This is the original budget narrative label, not a second budget
            # table. Bind its identical heading to the existing template title.
            p.bindings[(conclusions.title, items[0].coordinate)] = (ws.title, "A9")
            cursor = p.prose(items[1], ws, cursor, 11)
        elif items[0].value and items[1].value is None:
            cursor = p.prose(items[0], ws, cursor, 11)
        else:
            cursor = p.table_row(items, ws, cursor, ((1, 2), (3, 11)))
    from linkscope.reporting.client_diagnostics import project_diagnostics

    project_diagnostics(p)


def _disclosure_heading(p, source, ws, row, fallback):
    from linkscope.reporting.styles import wrapped_height
    title = source["A1"]
    standalone = isinstance(title.value, str) and all(c.value is None for c in source[1][1:])
    width = sum(ws.column_dimensions[get_column_letter(col)].width or 13 for col in range(1, 12))
    # Exceptionally long titles retain the original vertically merged prose
    # path rather than being clipped inside Excel's single-row height limit.
    standalone = standalone and wrapped_height(title.value, width * 10 / 12) <= 350
    if standalone:
        # Reuse the source title, binding and associated metadata as the section
        # itself instead of nesting a generated heading above the original.
        p.put(title, ws, row, 1)
    section(ws, row, client_text(title.value) if standalone else fallback, 11)
    return row + 2, 2 if standalone else 1


def _donor_chart(p: Projection, anchor: str) -> None:
    ws, source = p.output["Конкуренты"], p.source[C.SHEET_ANALYSIS]
    start = ws.max_row + 3
    section(ws, start, "Домены-доноры: всего и без спама", 6)
    for col, label in enumerate(("Сайт", "Домены-доноры", "Доноры без спама"), 1):
        write(ws, start + 1, col, label, heading=True)
    avg = next(col for col in range(1, source.max_column + 1)
               if source.cell(1, col).value == "Ориентир по конкурентам")
    for row, col in enumerate(range(2, avg), start + 2):
        for dest, old_row in enumerate((1, 3, 4), 1):
            write(ws, row, dest, source.cell(old_row, col).value)
    chart = chart_prototype("Дашборд", 1)
    chart.anchor = None
    chart.title, chart.type, chart.grouping = "Домены-доноры: всего и без спама", "col", "clustered"
    chart.width, chart.height, chart.legend.position = 11.43, 6.8, "b"
    chart.add_data(Reference(ws, min_col=2, max_col=3, min_row=start + 1, max_row=row),
                   titles_from_data=True)
    chart.set_categories(Reference(ws, min_col=1, min_row=start + 2, max_row=row))
    for index, series in enumerate(chart.series):
        series.graphicalProperties.solidFill = BLUE if index == 0 else "757E95"
    configure_chart(chart, p.output, category_title="Сайт",
                    value_title="Домены-доноры, шт.", value_format="#,##0", domain_labels=True)
    for index in range(start, row + 1):
        ws.row_dimensions[index].hidden = True
    p.output["Дашборд"].add_chart(chart, anchor)


def _offer_remaining(p: Projection) -> None:
    """Retain the original reference means and code-owned lead without duplication loss."""
    source, ws = p.source[C.SHEET_OFFER], p.output["Конкуренты"]
    avg = next(col for col in range(1, source.max_column + 1) if source.cell(2, col).value == "Среднее")
    row = ws.max_row + 30  # leave space for the canonical DR chart
    section(ws, row, "Справочные показатели и пояснения к предложению", avg)
    p.block(source, ws, 1, 18, row + 2, columns={col: col for col in range(1, avg + 1)})
    fit_header(ws, row + 3, avg)


def project(source: Workbook) -> Projection:
    projection = Projection(source)
    competitors(projection)
    donor_types(projection)
    tariff_plan(projection)
    forecasts(projection)
    strategy(projection)
    dashboard(projection)
    projection.complete()
    return projection
