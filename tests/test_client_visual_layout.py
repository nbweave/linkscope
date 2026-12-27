"""Regressions for defects confirmed in native Excel16 visual review."""

from __future__ import annotations

import json

import openpyxl
from openpyxl.cell.cell import MergedCell
import pytest

from linkscope.reporting.client_export import build_client_workbook, export_client_workbook
from linkscope.reporting.client_styles import NAVY
from linkscope.reporting.workbook import build_workbook_with_diagnostics
from tests.test_client_report_format import _reference_values
from tests.test_report import make_contracts


@pytest.mark.parametrize("n", [3, 6])
def test_every_chart_has_quantitative_axes_and_automatic_nonoverlay_layout(tmp_path, n):
    path = build_client_workbook(*make_contracts(n), tmp_path / "client.xlsx")
    wb = openpyxl.load_workbook(path)
    for ws in wb:
        for chart in ws._charts:
            assert chart.x_axis.axPos == "b" and chart.y_axis.axPos == "l"
            assert chart.x_axis.delete is False and chart.y_axis.delete is False
            assert chart.x_axis.tickLblPos == chart.y_axis.tickLblPos == "nextTo"
            assert chart.x_axis.title and chart.y_axis.title
            assert chart.y_axis.numFmt.formatCode == ("0%" if ws.title == "Конкуренты" else "#,##0")
            assert chart.title.overlay is False and chart.legend.overlay is False
            assert chart.layout is None and chart.legend.layout is None
            assert chart.graphical_properties.solidFill.srgbClr == "FFFFFF"
            for series in chart.series:
                assert series.cat.numRef is None
                reference = series.cat.strRef
                values = _reference_values(wb, reference.f)
                assert [p.v for p in reference.strCache.pt] == [str(v) for v in values]
                assert reference.strCache.ptCount == len(values)
    assert len(wb["Дашборд"]._charts[1].series[0].cat.strRef.strCache.pt) == n + 1
    months = wb["Прогноз"]._charts[0].series[0].cat.strRef.strCache.pt
    assert [p.v for p in months] == ["Сейчас", *map(str, range(1, 13))]
    assert wb["Конкуренты"]._charts[0].anchor._from.col == 0
    wb.close()


@pytest.mark.parametrize("currency", ["USD", "EUR"])
@pytest.mark.parametrize("amount,expected_format", [
    (1234.05678912345, "#,##0.00"),
    (3.0587209684377, "#,##0.00"),
    (0.0, "#,##0.00"),
    (1e-12, "0.00E+00"),
    (1e15, "0.00E+00"),
])
def test_currency_display_never_replaces_the_stored_target_or_residual(tmp_path, currency, amount, expected_format):
    source = tmp_path / "canonical.xlsx"
    build_workbook_with_diagnostics(*make_contracts(3, currency=currency), source, diagnostics=[])
    original = openpyxl.load_workbook(source)
    symbol = "$" if currency == "USD" else "€"
    ws = original["Предложение по ссылкам"]
    for area in list(ws.merged_cells.ranges):
        if area.min_row <= 56 and area.max_row >= 55:
            ws.unmerge_cells(str(area))
    for row, label in ((55, "Денежная цель"), (56, "Неизрасходовано до цели")):
        original["Предложение по ссылкам"].cell(row, 1, f"{label}, {symbol}")
        cell = original["Предложение по ссылкам"].cell(row, 2, amount)
        cell.number_format = "#,##0.0000000000000" if row == 55 else "General"
    original.save(source)
    original.close()
    before = source.read_bytes()
    path = export_client_workbook(source, tmp_path / "client.xlsx")
    assert source.read_bytes() == before
    original, output = openpyxl.load_workbook(source), openpyxl.load_workbook(path)
    bindings = {(s, c): (ds, dc) for s, c, ds, dc in json.loads(output.custom_doc_props["CellProjectionMap"].value)}
    for row in (55, 56):
        sheet, coord = bindings["Предложение по ссылкам", f"B{row}"]
        target = output[sheet][coord]
        assert target.value == original["Предложение по ссылкам"].cell(row, 2).value
        assert target.number_format == expected_format
    original.close()
    output.close()


def test_dashboard_and_offer_tariffs_use_unified_navy_group_headers(tmp_path):
    path = build_client_workbook(*make_contracts(3), tmp_path / "client.xlsx")
    wb = openpyxl.load_workbook(path)
    for title, row in (("Дашборд", 10), ("Тарифы и план", 4)):
        ws = wb[title]
        pairs = (("B:C", "D:E", "F:G", "H:I") if title == "Дашборд"
                 else ("C:D", "E:F", "G:H", "I:J"))
        for pair in pairs:
            left, right = pair.split(":")
            assert f"{left}{row}:{right}{row}" in {str(m) for m in ws.merged_cells.ranges}
        for cells in ws.iter_rows(min_row=row, max_row=row, max_col=9):
            for target in cells:
                if isinstance(target, MergedCell):
                    continue  # Excel paints the merged region from its anchor cell.
                assert target.fill.fgColor.rgb[-6:] == NAVY
                if target.value is not None:
                    assert target.font.color.rgb[-6:] == "FFFFFF"
    wb.close()


def test_subunit_forecasts_do_not_render_an_all_zero_integer_scale(tmp_path):
    docs = make_contracts(3)
    forecast = docs[2]
    for variants in [forecast["baseline"], *forecast["by_tariff"].values()]:
        for scenario in variants.values():
            scenario["monthly_organic_traffic"] = [(month + 1) / 10000 for month in range(13)]
    path = build_client_workbook(*docs, tmp_path / "client.xlsx")
    wb = openpyxl.load_workbook(path)
    assert wb["Дашборд"]._charts[0].y_axis.numFmt.formatCode == "0.00E+00"
    assert wb["Прогноз"]._charts[0].y_axis.numFmt.formatCode == "0.00E+00"
    wb.close()
