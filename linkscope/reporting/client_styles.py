"""Reference design styles with content-aware expansion of compact rows."""

from __future__ import annotations

from copy import copy
from decimal import Decimal
from math import ceil
from numbers import Real
import textwrap
from typing import Any

from openpyxl.cell.cell import MergedCell
from openpyxl.styles import Alignment, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from linkscope.reporting.styles import wrapped_lines
from linkscope.reporting.client_template import geometry, paint

NAVY = "0C142A"
BLUE = "0055F8"
LAVENDER = "EAE9FF"
MUTED = "757E95"
STRIPE = "F7F7F8"
EDGE = Side(style="thin", color="C2CAE0")


def write(ws: Worksheet, row: int, col: int, value: Any, *, heading: bool = False):
    target = ws.cell(row, col, value)
    # Report text is always a literal, including untrusted strings beginning '='.
    if isinstance(value, str):
        target.data_type = "s"
    prototype = "A5" if heading else ("A6" if isinstance(value, str) else "G6")
    paint(target, prototype, sheet="Конкуренты")
    return target


def section(ws: Worksheet, row: int, title: str, end: int = 10) -> None:
    target = write(ws, row, 1, title)
    for col in range(1, end + 1):
        paint(ws.cell(row, col), "A3", sheet="Конкуренты")
    target.alignment = Alignment(vertical="center", wrap_text=False)
    width = sum(ws.column_dimensions[get_column_letter(col)].width for col in range(1, end + 1))
    if wrapped_lines(title, width * 10 / 12) > 1:
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=end)
        target.alignment = Alignment(vertical="center", wrap_text=True)
    ws.row_dimensions[row].height = 24


def setup(ws: Worksheet, title: str, widths: tuple[float, ...]) -> None:
    geometry(ws, len(widths))
    write(ws, 1, 1, title)
    paint(ws["A1"], "A1")
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(widths))
    ws["A1"].font = Font(name="Arial", size=18 if ws.title == "Дашборд" else 14,
                          bold=True, color=NAVY)
    ws.row_dimensions[1].height = 33.75 if ws.title == "Дашборд" else 26.25
    width = sum(ws.column_dimensions[get_column_letter(col)].width for col in range(1, len(widths) + 1))
    if wrapped_lines(title, width * 10 / ws["A1"].font.sz) > 1:
        ws["A1"].alignment = Alignment(vertical="center", horizontal="left", wrap_text=True)
    ws.sheet_properties.outlinePr.summaryRight = False


def restyle(source, target) -> None:
    """Preserve the source's precision and emphasis while replacing its palette."""
    target.number_format = source.number_format
    target.alignment = copy(source.alignment)
    target.alignment = Alignment(horizontal=source.alignment.horizontal,
                                 vertical="center", wrap_text=True)
    old_fill = source.fill.fgColor.rgb if source.fill.fgColor.type == "rgb" else ""
    color = NAVY
    fill = "FFFFFF"
    if old_fill in ("00A4C2F4", "000000FF"):
        fill, color = (BLUE if old_fill == "000000FF" else NAVY), "FFFFFF"
    elif old_fill in ("00D9EAD3", "0000FF00", "00FFF2CC"):
        fill = LAVENDER
    target.fill = PatternFill("solid", fgColor=fill)
    target.font = Font(name="Arial", size=10, bold=source.font.bold,
                       italic=source.font.italic, color=color)


def money_precision(target) -> None:
    """Show fractional money already present in the source instead of rounding it away."""
    value = target.value
    if isinstance(value, Real) and not isinstance(value, bool) and value != int(value):
        places = max(0, -Decimal(str(value)).as_tuple().exponent)
        target.number_format = "#,##0." + "0" * places


def compact_money(target) -> None:
    """Select a valid display format without optional trailing decimal separators."""
    value = target.value
    if not isinstance(value, Real) or isinstance(value, bool):
        return
    magnitude = abs(value)
    if magnitude >= 1e9 or 0 < magnitude < .005:
        target.number_format = '0.00E+00;-0.00E+00;"-"'
    else:
        places = min(2, max(0, -Decimal(str(value)).normalize().as_tuple().exponent))
        pattern = "#,##0" + ("." + "0" * places if places else "")
        target.number_format = pattern + ";-" + pattern + ';"-"'


def fit_header(ws: Worksheet, row: int, last: int) -> None:
    """Reserve each header's actual word/hyphen breaks, including long domains."""
    lines = max(_header_lines(ws.cell(row, col).value,
                ws.column_dimensions[get_column_letter(col)].width) for col in range(1, last + 1))
    ws.row_dimensions[row].height = max(ws.row_dimensions[row].height or 15, 13 * lines + 4)


def _header_lines(value, width):
    capacity = max(1, int(width * .85))
    lines = 0
    for part in str(value or "").split("\n"):
        count = max(1, len(textwrap.wrap(part, width=capacity, break_on_hyphens=True)))
        # Excel can break a domain at punctuation before wrapping its remaining
        # long token; textwrap packs that first line more tightly than Excel.
        if len(part) > capacity and any(c in part for c in ".-"):
            count = max(count, ceil(len(part) / capacity) + 1)
        lines += count
    return lines


def monetary_summary(ws: Worksheet, first: int, last: int) -> None:
    """Display capped-option currency rows compactly without rounding stored values."""
    prefixes = ("Итог исходного тарифа,", "Итог варианта,", "Денежная цель,",
                "Высвобождено ограничением,", "Переложено в другие типы,",
                "Остаток после перераспределения,", "Неизрасходовано до цели,")
    for row in ws.iter_rows(min_row=first, max_row=last):
        if not isinstance(row[0].value, str) or not row[0].value.startswith(prefixes):
            continue
        for target in row[1:]:
            if isinstance(target.value, Real) and not isinstance(target.value, bool):
                amount = abs(target.value)
                # Keep very small nonzero residuals visibly distinct from zero.
                target.number_format = ("0.00E+00" if 0 < amount < .005 or amount >= 1e10
                                        else "#,##0.00")


def tariff_headers(ws: Worksheet, row: int) -> None:
    """A continuous navy band with one merged heading per tariff pair."""
    for col in (2, 4, 6, 8):
        ws.merge_cells(start_row=row, start_column=col, end_row=row, end_column=col + 1)
    for cells in ws.iter_rows(min_row=row, max_row=row + 1, max_col=9):
        for target in cells:
            paint(target, f"{get_column_letter(target.column)}{10 if target.row == row else 11}",
                  sheet="Дашборд")


def fit_rows(ws: Worksheet) -> None:
    """Split long prose in the projection; reserve height for every table cell.

    Excel caps row heights at 409 points. Projection prose is split before this
    pass; a long table token is spread over a vertical merge rather than clipped.
    """
    merged = { (area.min_row, area.min_col): area for area in ws.merged_cells.ranges }
    for row in list(ws.iter_rows()):
        for target in row:
            if isinstance(target, MergedCell) or target.value is None:
                continue
            area = merged.get((target.row, target.column))
            last_col = area.max_col if area else target.column
            width = sum(ws.column_dimensions[get_column_letter(col)].width or 13
                        for col in range(target.column, last_col + 1))
            line_height = (target.font.sz or 10) * 1.2
            lines = (wrapped_lines(target.value, width * 10 / (target.font.sz or 10))
                     if target.alignment.wrap_text else 1)
            height = max(15, line_height * lines + 3)
            span = area.max_row - area.min_row + 1 if area else 1
            # Reserved rows for large merged source notes retain their total height.
            for index in range(target.row, target.row + span):
                ws.row_dimensions[index].height = max(ws.row_dimensions[index].height or 15,
                                                      min(409, height / span))
