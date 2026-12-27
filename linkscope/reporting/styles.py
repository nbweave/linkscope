"""Shared workbook styles and the low-level styled-cell writer."""

from __future__ import annotations

import textwrap
from typing import Any

from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.worksheet import Worksheet

FILL_HDR = PatternFill("solid", start_color="A4C2F4")
FILL_LBL = PatternFill("solid", start_color="D9EAD3")
FILL_DATA = PatternFill("solid", start_color="EFEFEF")
FILL_OUR = PatternFill("solid", start_color="0000FF")
FILL_TOT = PatternFill("solid", start_color="00FF00")
FILL_MON = PatternFill("solid", start_color="FFF2CC")
_THIN = Side(style="thin", color="000000")
BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)

# Excel column width is measured in "0" glyphs, which run slightly narrower than
# the Cyrillic copy this report writes. Reserve a margin rather than clip.
WRAP_WIDTH_RATIO = 0.85
LINE_HEIGHT = 16.0


def wrapped_lines(text: Any, width: float) -> int:
    """Lines a wrapped cell of this column width needs for the written text.

    Long unbroken tokens are broken the way Excel breaks them, and explicit line
    boundaries are preserved, so the count matches what the reader sees.
    """
    capacity = max(1, int(width * WRAP_WIDTH_RATIO))
    return sum(
        max(1, len(textwrap.wrap(line, width=capacity, break_on_hyphens=False)))
        for line in str(text if text is not None else "").split("\n")
    )


def wrapped_height(text: Any, width: float, *, minimum: float = 32.0) -> float:
    """Row height that fits the written text, never below the table minimum."""
    return max(minimum, wrapped_lines(text, width) * LINE_HEIGHT)


def column_width(ws: Worksheet, column: int, default: float = 8.43) -> float:
    """The width actually assigned to a column, or Excel's default."""
    from openpyxl.utils import get_column_letter

    return ws.column_dimensions[get_column_letter(column)].width or default


def cell(
    ws: Worksheet,
    coord: str,
    value: Any,
    *,
    bold: bool = False,
    fill: PatternFill | None = None,
    border: bool = True,
    color: str | None = None,
    align: str | None = None,
    wrap: bool = False,
    numfmt: str | None = None,
    italic: bool = False,
) -> Any:
    """Write one value and apply the report's standard cell styling."""
    target = ws[coord]
    target.value = value
    target.font = Font(
        name="Arial",
        size=10,
        bold=bold,
        color=color,
        italic=italic,
    )
    if fill is not None:
        target.fill = fill
    if border:
        target.border = BORDER
    target.alignment = Alignment(
        horizontal=align,
        vertical="center",
        wrap_text=wrap,
    )
    if numfmt:
        target.number_format = numfmt
    return target
