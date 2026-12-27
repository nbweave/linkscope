# -*- coding: utf-8 -*-
"""Shared type-share basis, cell, and whole-site helpers."""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from linkscope.reporting.styles import (
    FILL_DATA,
    FILL_HDR,
    FILL_LBL,
    cell,
    column_width,
    wrapped_height,
)


def _type_share_basis(analysis: Mapping[str, Any], basis_key: str) -> Mapping[str, Any]:
    bag = analysis.get("type_shares")
    if not isinstance(bag, Mapping):
        return {}
    basis = bag.get(basis_key)
    return basis if isinstance(basis, Mapping) else {}


def _share_cell(raw: Any) -> tuple[Any, Any]:
    if not isinstance(raw, Mapping):
        return None, None
    return raw.get("count"), raw.get("share")


def _subject_metrics(analysis: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    subjects = [analysis.get("client"), *(analysis.get("competitors") or [])]
    out: dict[str, Mapping[str, Any]] = {}
    for subject in subjects:
        if isinstance(subject, Mapping) and isinstance(subject.get("metrics"), Mapping):
            out[str(subject.get("domain") or "")] = subject["metrics"]
    return out


def _whole_site_count(metrics: Mapping[str, Any] | None, basis_key: str) -> int | float | None:
    """Independent Ahrefs count for the whole site; never derived from the sample.

    The showcase compares with ordinary referring domains, the same one-row-per-
    donor-domain unit as the sample. The tariff basis compares only with the
    non-spam count, which analysis.schema.json defines as exact full-population
    evidence (available=false otherwise). A row that still names another basis,
    such as sample, stays blank rather than being shown as a whole-site count.
    """
    key = "referring_domains" if basis_key == "with_spam" else "referring_domains_non_spam"
    raw = (metrics or {}).get(key)
    if not isinstance(raw, Mapping) or raw.get("available") is False:
        return None
    if basis_key != "with_spam" and (
        raw.get("available") is not True or raw.get("basis") not in (None, "exact_population")
    ):
        return None
    value = raw.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


def _write_whole_site_row(
    ws: Worksheet,
    analysis: Mapping[str, Any],
    basis_key: str,
    subject_rows: Sequence[Mapping[str, Any]],
    *,
    row: int = 13,
) -> bool:
    metrics_by_domain = _subject_metrics(analysis)
    values = [
        _whole_site_count(metrics_by_domain.get(str(subject.get("domain") or "")), basis_key)
        for subject in subject_rows
    ]
    if all(value is None for value in values):
        return False
    label = (
        "Доменов-доноров у сайта всего по Ahrefs"
        if basis_key == "with_spam"
        else "Доменов-доноров без спама у сайта всего по Ahrefs"
    )
    cell(ws, f"A{row}", label, bold=True, fill=FILL_LBL, wrap=True)
    ws.row_dimensions[row].height = wrapped_height(label, column_width(ws, 1), minimum=42.0)
    for index, value in enumerate(values):
        cell(
            ws,
            f"{get_column_letter(2 + 2 * index)}{row}",
            value,
            fill=FILL_DATA,
            align="center",
            numfmt="#,##0",
        )
    return True


UNDEFINED_SHARE = "доля не определена"


def _subject_rows(analysis: Mapping[str, Any], basis_key: str) -> list[Mapping[str, Any]]:
    basis = _type_share_basis(analysis, basis_key)
    client = basis.get("client") if isinstance(basis.get("client"), Mapping) else None
    rows = [client] if client else []
    rows.extend(item for item in (basis.get("competitors") or []) if isinstance(item, Mapping))
    return rows


def _basis_cell(
    ws: Worksheet, row: int, column: int, value: Any, *, numfmt: str | None = None,
    bold: bool = False,
) -> None:
    cell(
        ws, f"{get_column_letter(column)}{row}", value, bold=bold,
        fill=FILL_HDR if bold else FILL_DATA, align="center", wrap=True, numfmt=numfmt,
    )


def _fit_rows(ws: Worksheet, first: int, last_row: int, last_column: int) -> None:
    """Grow every table row of the block until its own widest cell fits."""
    for row in range(first, last_row + 1):
        height = max(
            wrapped_height(
                str(ws.cell(row, column).value or ""), column_width(ws, column), minimum=15.0
            )
            for column in range(1, last_column + 1)
        )
        ws.row_dimensions[row].height = max(ws.row_dimensions[row].height or 0, height)


def _basis_text(
    ws: Worksheet, row: int, text: str, last_column: int, *, bold: bool = False
) -> None:
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=last_column)
    cell(ws, f"A{row}", text, bold=bold, fill=FILL_HDR if bold else None,
         border=bold, wrap=True, italic=not bold)
    width = sum(column_width(ws, column) for column in range(1, last_column + 1))
    ws.row_dimensions[row].height = max(
        ws.row_dimensions[row].height or 0, wrapped_height(text, width, minimum=22.0)
    )
