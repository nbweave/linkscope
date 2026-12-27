# -*- coding: utf-8 -*-
"""Offline tests for tools.workbook_layout_audit on disposable local workbooks."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment
import pytest

import tools.workbook_layout_audit as la

LONG = "Это длинное пояснение, которое не помещается в одну строку узкой колонки и переносится. " * 3


def _book(tmp_path: Path, *, height: float | None, wrap: bool = True, merged: bool = False,
          extra_sheet: bool = False, name: str = "book.xlsx") -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "Анализ"
    ws["A1"] = LONG
    ws["A1"].alignment = Alignment(wrap_text=wrap)
    ws.column_dimensions["A"].width = 30
    if merged:
        ws.merge_cells("A1:A4")
        for row in range(1, 5):
            ws.row_dimensions[row].height = 60
    elif height is not None:
        ws.row_dimensions[1].height = height
    if extra_sheet:
        extra = wb.create_sheet("Запросы и варианты анкоров")
        extra["B2"] = LONG
        extra["B2"].alignment = Alignment(wrap_text=True)
    path = tmp_path / name
    wb.save(path)
    return path


def test_a_wrapped_cell_without_room_is_clipped_and_one_with_room_is_not(tmp_path: Path) -> None:
    need = la.wrapped_lines(LONG, 30) * la.LINE_HEIGHT
    clipped = la.audit(_book(tmp_path, height=need - 1, name="short.xlsx"))
    assert [(c["sheet"], c["row"], c["column"]) for c in clipped["clipped"]] == [("Анализ", 1, 1)]
    assert clipped["clipped"][0]["need_pt"] == need
    assert la.audit(_book(tmp_path, height=need, name="fits.xlsx"))["clipped"] == []


def test_unwrapped_text_is_not_measured_and_an_unset_height_is_the_default(tmp_path: Path) -> None:
    assert la.audit(_book(tmp_path, height=None, wrap=False, name="plain.xlsx"))["clipped"] == []
    unset = la.audit(_book(tmp_path, height=None, name="unset.xlsx"))["clipped"]
    assert unset and unset[0]["available_pt"] == la.DEFAULT_ROW_HEIGHT


def test_a_merged_range_counts_its_summed_heights(tmp_path: Path) -> None:
    assert la.audit(_book(tmp_path, height=None, merged=True))["clipped"] == []  # 4 rows x 60 pt hold the 192 pt the text needs; one row would not


def test_every_sheet_is_audited_unless_one_is_named(tmp_path: Path) -> None:
    path = _book(tmp_path, height=500, extra_sheet=True)
    report = la.audit(path)
    assert report["sheets"] == ["Анализ", "Запросы и варианты анкоров"]
    assert [c["sheet"] for c in report["clipped"]] == ["Запросы и варианты анкоров"]
    assert la.audit(path, ["Анализ"])["clipped"] == []
    with pytest.raises(KeyError):
        la.audit(path, ["Нет такого листа"])


def test_the_book_is_never_written(tmp_path: Path) -> None:
    path = _book(tmp_path, height=10)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    report = la.audit(path)
    assert report["sha256"] == before == hashlib.sha256(path.read_bytes()).hexdigest()


def test_the_command_exits_by_outcome(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fits = _book(tmp_path, height=500, name="fits.xlsx")
    short = _book(tmp_path, height=10, name="short.xlsx")
    assert la.main([str(fits)]) == 0
    assert json.loads(capsys.readouterr().out)[0]["clipped"] == []
    assert la.main([str(fits), str(short)]) == 3
    garbage = tmp_path / "not.xlsx"
    garbage.write_bytes(b"not a workbook")
    capsys.readouterr()
    assert la.main([str(garbage)]) == 1
    assert "could not be audited" in capsys.readouterr().err
    assert la.main([]) == 1


def test_a_grouped_column_range_keeps_its_width(tmp_path: Path) -> None:
    """Excel saves equal adjacent widths as one <col min max> range; every column in it keeps the width."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Стратегия"
    ws["D5"] = LONG
    ws["D5"].alignment = Alignment(wrap_text=True)
    ws.column_dimensions.group("C", "D", hidden=False)  # one dimension covering C:D
    ws.column_dimensions["C"].width = 58
    ws.row_dimensions[5].height = la.wrapped_lines(LONG, 58) * la.LINE_HEIGHT
    path = tmp_path / "grouped.xlsx"
    wb.save(path)
    from openpyxl import load_workbook

    reopened = load_workbook(path)
    dims = {k: (d.min, d.max) for k, d in reopened["Стратегия"].column_dimensions.items()}
    assert dims.get("C") == (3, 4) and "D" not in dims  # the range really is grouped in the file
    assert la.audit(path)["clipped"] == []  # D is 58 wide, not openpyxl's default 13


def test_a_deficit_below_half_a_point_is_rounding_not_clipping(tmp_path: Path) -> None:
    need = la.wrapped_lines(LONG, 30) * la.LINE_HEIGHT
    report = la.audit(_book(tmp_path, height=need - 0.05, name="rounded.xlsx"))
    assert report["clipped"] == [] and [e["deficit_pt"] for e in report["rounding_only"]] == [0.05]
    real = la.audit(_book(tmp_path, height=need - 0.5, name="real.xlsx"))
    assert [e["deficit_pt"] for e in real["clipped"]] == [0.5] and real["rounding_only"] == []


def test_an_unsaved_book_uses_its_set_widths() -> None:
    wb = Workbook()
    ws = wb.active
    ws["A1"] = LONG
    ws["A1"].alignment = Alignment(wrap_text=True)
    ws.column_dimensions["A"].width = 30
    ws.row_dimensions[1].height = la.wrapped_lines(LONG, 30) * la.LINE_HEIGHT
    assert la.clipped_cells(wb) == []  # before save, dimensions carry no min/max yet
