"""Visible client limitations and an exact hidden diagnostic source mirror."""

import re

from openpyxl.styles import Alignment

from linkscope.reporting.client_styles import section, write
from linkscope.reporting.errors import ReportError
from linkscope.reporting.warnings import SHEET_WARNINGS

_CODE = re.compile(r"[A-Za-z0-9_.:-]+")
_HEADERS = ("Код", "Объект", "Описание")
_MISSING = "Описание одного из ограничений данных отсутствует. Уточните сведения в карточке запуска."


def _missing(ws, cursor):
    target = write(ws, cursor, 1, _MISSING)
    target.alignment = Alignment(vertical="top", wrap_text=True)
    ws.merge_cells(start_row=cursor, start_column=1, end_row=cursor, end_column=10)
    return cursor + 2


def _visible_row(p, source, ws, row, cursor, visible):
    code, subject, description = row
    for cell in (subject, description):
        if cell.value is not None:
            cursor = p.prose(cell, ws, cursor, 10) - 1
            visible[(source.title, cell.coordinate)] = p.bindings[(source.title, cell.coordinate)]
    if subject.value is None and description.value is None:
        if code.value is not None and not _CODE.fullmatch(str(code.value)):
            cursor = p.prose(code, ws, cursor, 10) - 1
            visible[(source.title, code.coordinate)] = p.bindings[(source.title, code.coordinate)]
        else:
            cursor = _missing(ws, cursor)
    elif description.value is None:
        cursor = _missing(ws, cursor)
    return cursor + 1


def _visible_notes(p, source, ws, cursor):
    visible = {}
    first = 2 if source["A1"].value is not None and all(c.value is None for c in source[1][1:]) else 1
    for row in source.iter_rows(min_row=first, max_col=3):
        values = tuple(cell.value for cell in row)
        if values == _HEADERS or all(value is None for value in values):
            continue
        cursor = _visible_row(p, source, ws, row, cursor, visible)
    return cursor, visible


def _hidden_mirror(p, source, ws, mirror, visible):
    end = mirror
    for old_row in range(1, source.max_row + 1):
        cells = [source.cell(old_row, col) for col in (1, 2, 3)]
        if cells[0].value is not None and all(cell.value is None for cell in cells[1:]):
            end = p.prose(cells[0], ws, end, 10)
        else:
            end = p.table_row(cells, ws, end, ((1, 2), (3, 4), (5, 10)))
    # Only authoritative mapped copies carry links; duplicates must not retain
    # obsolete nine-sheet link targets after the final visible binding wins.
    for key in visible:
        sheet, coord = p.bindings[key]
        p.output[sheet][coord].hyperlink = None
    p.bindings.update(visible)
    for row in range(mirror, end):
        ws.row_dimensions[row].hidden = True
    ws.print_area = f"A1:J{end - 1}"


def project_diagnostics(p) -> None:
    """Keep subjects/descriptions visible without showing the operator code table.

    Separate prose cells avoid concatenating two maximum-size Excel literals.
    Codes, headings and every original cell also survive in hidden rows; the
    ordinary complete-binding gate still checks each original literal exactly.
    """
    source, ws = p.source[SHEET_WARNINGS], p.output["Стратегия"]
    if any(cell.value is not None for row in source.iter_rows(min_col=4) for cell in row):
        raise ReportError("diagnostic worksheet has unsupported columns")
    cursor = ws.max_row + 3
    section(ws, cursor, "Ограничения исходных данных и расчётов", 10)
    cursor, visible = _visible_notes(p, source, ws, cursor + 2)
    _hidden_mirror(p, source, ws, cursor + 2, visible)
