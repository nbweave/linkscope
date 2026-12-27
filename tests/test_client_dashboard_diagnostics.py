"""Client Dashboard omits the technical table without losing limitations or source cells."""

from io import BytesIO
import hashlib
import json

import openpyxl
from openpyxl.xml.functions import tostring
from openpyxl.utils.cell import range_to_tuple
import pytest

from linkscope.reporting.client_export import export_client_workbook
from linkscope.reporting.client_projection import CLIENT_SHEETS, client_text
from linkscope.reporting.warnings import SHEET_WARNINGS
from linkscope.reporting.workbook import build_workbook_with_diagnostics
from tests.test_client_report_format import _assert_text_fits
from tests.test_report import make_contracts


def _visible(ws):
    return [(cell.coordinate, cell.value) for row in ws for cell in row
            if cell.value is not None and not ws.row_dimensions[cell.row].hidden
            and not ws.column_dimensions[cell.column_letter].hidden]


def _values(wb):
    return {(ws.title, cell.coordinate): cell.value for ws in wb for row in ws for cell in row if cell.value is not None}


def _build(tmp_path, diagnostics, *, n=3, currency="USD"):
    source, target = tmp_path / "canonical.xlsx", tmp_path / "client.xlsx"
    build_workbook_with_diagnostics(*make_contracts(n, currency=currency), source, diagnostics=diagnostics)
    before = source.read_bytes()
    export_client_workbook(source, target)
    assert source.read_bytes() == before
    return before, target.read_bytes()


@pytest.mark.parametrize("n,currency", [(3, "USD"), (6, "EUR")])
def test_no_dashboard_technical_table_and_every_original_literal_still_has_an_exact_binding(tmp_path, n, currency):
    diagnostics = [{"code": "MISSING_DOMAIN_AGE", "subject": "diagnostic-only.example"},
                   {"code": "FORECAST_POTENTIAL_ONLY", "subject": "diagnostic-only.example"},
                   {"code": "UNKNOWN_WARNING", "subject": "unknown-subject.example",
                    "detail": "Неизвестное ограничение требует проверки исходных данных."}]
    canonical, client = _build(tmp_path, diagnostics, n=n, currency=currency)
    original = openpyxl.load_workbook(BytesIO(canonical), keep_links=False)
    output = openpyxl.load_workbook(BytesIO(client), keep_links=False)
    try:
        assert tuple(output.sheetnames) == CLIENT_SHEETS
        assert all(ws.sheet_state == "visible" for ws in output)
        assert output.custom_doc_props["SourceWorkbookSHA256"].value == hashlib.sha256(canonical).hexdigest()
        bindings = json.loads(output.custom_doc_props["CellProjectionMap"].value)
        assert {(sheet, coord) for sheet, coord, *_ in bindings} == set(_values(original))
        for sheet, coord, target_sheet, target_coord in bindings:
            assert output[target_sheet][target_coord].value == client_text(original[sheet][coord].value)
        dashboard = [value for _, value in _visible(output["Дашборд"])]
        assert not any(item["code"] in dashboard for item in diagnostics)
        assert "Код" not in dashboard and "Предупреждения и ограничения исходных данных" not in dashboard
        strategy = [value for _, value in _visible(output["Стратегия"])]
        for row in original[SHEET_WARNINGS].iter_rows(min_row=4, max_col=3):
            assert row[1].value in strategy and row[2].value in strategy
            assert row[0].value not in strategy
        code_map = [(s, c, ds, dc) for s, c, ds, dc in bindings if s == SHEET_WARNINGS and c.startswith("A")]
        assert code_map
        for _, _, ds, dc in code_map:
            assert ds == "Стратегия" and output[ds].row_dimensions[output[ds][dc].row].hidden
        assert sum(len(ws._charts) for ws in output) == 4
        assert not any(cell.data_type == "f" for ws in output for row in ws for cell in row)
        assert range_to_tuple(str(output["Стратегия"].print_area))[1][2] == 10
        assert output["Стратегия"].max_column <= 10
    finally:
        original.close()
        output.close()


def test_identical_warnings_keep_order_multiplicity_and_subject_association(tmp_path):
    duplicate = {"code": "UNKNOWN_DUPLICATE", "subject": "same-diagnostic.example",
                 "detail": "Одинаковое ограничение для этого объекта."}
    canonical, client = _build(tmp_path, [duplicate, duplicate,
        {"code": "UNKNOWN_LAST", "subject": "last-diagnostic.example", "detail": "Последнее ограничение."}])
    source = openpyxl.load_workbook(BytesIO(canonical), keep_links=False)
    output = openpyxl.load_workbook(BytesIO(client), keep_links=False)
    try:
        visible = [value for _, value in _visible(output["Стратегия"])]
        message = source[SHEET_WARNINGS]["C4"].value
        assert visible.count(message) == 2
        indices = [index for index, value in enumerate(visible) if value == message]
        assert all(visible[index - 1] == "same-diagnostic.example" for index in indices)
        assert indices[0] < indices[1] < visible.index("Последнее ограничение.")
    finally:
        source.close()
        output.close()


def test_maximum_combined_subject_description_are_separate_complete_visible_literals(tmp_path):
    subject, description = "Длинный объект " * 1400, "Длинное ограничение " * 1200
    assert len(subject) + len(description) > 32767
    canonical, client = _build(tmp_path, [{"code": "UNKNOWN_LONG", "subject": subject, "detail": description}])
    source = openpyxl.load_workbook(BytesIO(canonical), keep_links=False)
    output = openpyxl.load_workbook(BytesIO(client), keep_links=False)
    try:
        visible = [value for _, value in _visible(output["Стратегия"])]
        assert source[SHEET_WARNINGS]["B4"].value == subject and source[SHEET_WARNINGS]["C4"].value == description.strip()
        assert subject in visible and description.strip() in visible
        _assert_text_fits(output)
    finally:
        source.close()
        output.close()


def test_diagnostic_changes_leave_other_business_values_and_charts_unchanged(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    _, control_bytes = _build(empty, [])
    _, candidate_bytes = _build(tmp_path, [{"code": "MISSING_DOMAIN_AGE", "subject": "diagnostic-only.example"}])
    control = openpyxl.load_workbook(BytesIO(control_bytes), keep_links=False)
    candidate = openpyxl.load_workbook(BytesIO(candidate_bytes), keep_links=False)
    try:
        for name in CLIENT_SHEETS:
            assert [tostring(chart.to_tree()) for chart in candidate[name]._charts] == [tostring(chart.to_tree()) for chart in control[name]._charts]
            if name != "Стратегия":
                assert _values_for_sheet(candidate[name]) == _values_for_sheet(control[name])
    finally:
        control.close()
        candidate.close()


def _values_for_sheet(ws):
    return {cell.coordinate: cell.value for row in ws for cell in row if cell.value is not None}
