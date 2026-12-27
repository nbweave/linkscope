#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline layout audit: wrapped cells whose reserved height cannot hold their text.

  python tools/workbook_layout_audit.py BOOK.xlsx [BOOK.xlsx ...] [--sheet NAME ...]

Each book is opened and never saved: its sha256 is taken before and after, and a
changed file stops the audit. By default every sheet is audited, so a sheet an
editorial derivative added is included. The measurement is the one the workbook
tests use (tests/test_wave10_client_workbook.py): a wrapped cell needs
wrapped_lines(text, width) x LINE_HEIGHT points (linkscope/reporting/styles.py), a
merged range counts its summed widths and heights, and an unset height is Excel's
default of 15 points. The line model is conservative: Excel rendered a
cell flagged at 8 lines x 16 points in 7 lines and autofit it to 89.25 points
(post-pilot-findings-20260925.md), so a flagged cell is a candidate to render,
not a verdict. Column widths are read from each <col> range (min..max), because
Excel groups equal adjacent widths into one range when it saves a book; an unset
column takes the sheet's default width, or Excel's 8.43. It estimates what a reader sees, and nothing is rendered;
a pass here does not replace looking at the file.

A deficit under ROUNDING_PT (0.5 point) is reported apart as rounding: Excel stores
a row height on its pixel grid when it saves a book (64 points come back as 63.95),
which hides no text. The pipeline tests keep the strict measure.

Exit codes: 0 no clipped cell, 3 clipped cells found, 1 a book could not be read
or changed while being read.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
from typing import Any, Iterable, Sequence

from linkscope.reporting.styles import LINE_HEIGHT, wrapped_lines

DEFAULT_ROW_HEIGHT = 15.0
DEFAULT_COLUMN_WIDTH = 8.43
ROUNDING_PT = 0.5


def _strings(ws: Any) -> Iterable[tuple[int, int, str]]:
    for row in range(1, ws.max_row + 1):
        for column in range(1, ws.max_column + 1):
            value = ws.cell(row, column).value
            if isinstance(value, str):
                yield row, column, value


def column_widths(ws: Any) -> tuple[dict[int, float], float]:
    """Explicit widths by column index, from every <col> range, and the width of any other column.

    Read before any lookup by letter: indexing column_dimensions by a letter that sits
    inside a grouped range creates a new default entry and hides the range's width.
    """
    from openpyxl.utils import column_index_from_string

    widths: dict[int, float] = {}
    for dim in list(ws.column_dimensions.values()):
        if not dim.width:
            continue
        # A loaded book carries min/max; an unsaved one has them only after save, so fall back to the key.
        first = dim.min or column_index_from_string(dim.index)
        for index in range(first, (dim.max or first) + 1):
            widths[index] = float(dim.width)
    default = ws.sheet_format.defaultColWidth
    return widths, float(default) if default else DEFAULT_COLUMN_WIDTH


def clipped_cells(wb: Any, sheet_names: Sequence[str] | None = None) -> list[tuple[str, int, int, float, float]]:
    """Every wrapped cell whose reserved height cannot hold its own text: (sheet, row, column, need, available)."""
    found: list[tuple[str, int, int, float, float]] = []
    for name in (wb.sheetnames if sheet_names is None else sheet_names):
        ws = wb[name]
        anchors = {(rng.min_row, rng.min_col): rng for rng in ws.merged_cells.ranges}
        widths, default_width = column_widths(ws)

        def width_of(col: int, widths: dict[int, float] = widths, default_width: float = default_width) -> float:
            return widths.get(col, default_width)

        def height_of(row: int, ws: Any = ws) -> float:
            return ws.row_dimensions[row].height or DEFAULT_ROW_HEIGHT

        for row, column, text in _strings(ws):
            cell = ws.cell(row, column)
            if not (cell.alignment and cell.alignment.wrap_text):
                continue
            merged = anchors.get((row, column))
            if merged is not None:
                width = sum(width_of(c) for c in range(merged.min_col, merged.max_col + 1))
                available = sum(height_of(r) for r in range(merged.min_row, merged.max_row + 1))
            else:
                width = width_of(column)
                available = height_of(row)
            need = wrapped_lines(text, width) * LINE_HEIGHT
            if need > available:
                found.append((name, row, column, need, available))
    return found


def audit(path: Path, sheet_names: Sequence[str] | None = None) -> dict[str, Any]:
    """The clipped cells of one book, read without writing it."""
    from openpyxl import load_workbook

    before = hashlib.sha256(path.read_bytes()).hexdigest()
    wb = load_workbook(path)
    try:
        missing = [name for name in (sheet_names if sheet_names is not None else []) if name not in wb.sheetnames]
        if missing:
            raise KeyError(f"no sheet named {missing[0]!r}")
        found = clipped_cells(wb, sheet_names)
    finally:
        wb.close()
    after = hashlib.sha256(path.read_bytes()).hexdigest()
    if after != before:
        raise RuntimeError("the book changed while it was being read")
    entries = [{"sheet": s, "row": r, "column": c, "need_pt": n, "available_pt": a, "deficit_pt": round(n - a, 2)}
               for s, r, c, n, a in found]
    return {"book": str(path), "sha256": before,
            "sheets": list(wb.sheetnames if sheet_names is None else sheet_names),
            "clipped": [e for e in entries if e["deficit_pt"] >= ROUNDING_PT],
            "rounding_only": [e for e in entries if e["deficit_pt"] < ROUNDING_PT]}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="workbook_layout_audit", description=__doc__.splitlines()[0])
    parser.add_argument("books", type=Path, nargs="+")
    parser.add_argument("--sheet", action="append", help="Audit only this sheet; repeat for several.")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 1
    reports = []
    for book in args.books:
        try:
            reports.append(audit(book, args.sheet))
        except Exception as exc:  # noqa: BLE001 - any unreadable book is reported by kind, never half-audited
            print(f"refused: {book.name} could not be audited ({type(exc).__name__}: {exc})", file=sys.stderr)
            return 1
    print(json.dumps(reports, ensure_ascii=False, indent=1))
    return 3 if any(r["clipped"] for r in reports) else 0


if __name__ == "__main__":
    raise SystemExit(main())
