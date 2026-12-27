"""Read-only design prototypes extracted from the real reference workbook.

The shipped asset contains no cell values, formulas, client URLs or chart series.
Its coordinates describe design, never calculation or classification authority.
"""

from __future__ import annotations

from copy import copy, deepcopy
from functools import lru_cache
from importlib.resources import files
from io import BytesIO

import openpyxl
from openpyxl.utils import get_column_letter

from linkscope.reporting.errors import ReportError

REFERENCE_SHA256 = "acf9f3f73db543cea350686b5f8794a73a6df46af7f1bd6dc80fe0d1745ae00e"


@lru_cache(maxsize=1)
def design():
    """An immutable style donor; callers only copy properties from it."""
    try:
        payload = files("linkscope.reporting").joinpath("assets/client_reference.xlsx").read_bytes()
        return openpyxl.load_workbook(BytesIO(payload), keep_links=False)
    except (OSError, ValueError) as exc:
        raise ReportError("client reference template is unavailable") from exc


def paint(target, coordinate: str, *, sheet: str | None = None, number: bool = False):
    source = design()[sheet or target.parent.title][coordinate]
    for attribute in ("font", "fill", "border", "alignment", "protection"):
        setattr(target, attribute, copy(getattr(source, attribute)))
    if number:
        target.number_format = source.number_format
    return target


def geometry(ws, end: int) -> None:
    source = design()[ws.title]
    ws.sheet_format = copy(source.sheet_format)
    ws.sheet_view.showGridLines = source.sheet_view.showGridLines
    ws.sheet_view.zoomScale = source.sheet_view.zoomScale
    ws.page_setup = copy(source.page_setup)
    ws.page_margins = copy(source.page_margins)
    ws.sheet_properties.pageSetUpPr = copy(source.sheet_properties.pageSetUpPr)
    for col in range(1, end + 1):
        key = get_column_letter(col)
        ws.column_dimensions[key].width = (source.column_dimensions[key].width
            if key in source.column_dimensions else source.sheet_format.defaultColWidth or 13)


def chart_prototype(sheet: str, index: int = 0):
    return deepcopy(design()[sheet]._charts[index])


def row_height(ws, row: int, prototype: int) -> None:
    source = design()[ws.title]
    ws.row_dimensions[row].height = (source.row_dimensions[prototype].height
                                    or source.sheet_format.defaultRowHeight or 15)
