"""Independent content/association checks for the opt-in six-sheet projection."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json

import openpyxl
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import range_to_tuple
import pytest

from linkscope.reporting import client_export
from linkscope.reporting.client_projection import CLIENT_SHEETS, client_text
from linkscope.reporting.errors import ReportError
from linkscope.reporting.styles import wrapped_lines
from linkscope.reporting.workbook import build_workbook_with_diagnostics, validate_saved_report_workbook
from tests.test_report import make_contracts


def _all_values(wb):
    return {(ws.title, item.coordinate): item.value
            for ws in wb for row in ws for item in row if item.value is not None}


def _mapping(wb):
    return json.loads(wb.custom_doc_props["CellProjectionMap"].value)


@pytest.mark.parametrize("n", range(3, 7))
@pytest.mark.parametrize("currency", ["USD", "EUR"])
def test_every_original_literal_survives_with_its_association(tmp_path, n, currency):
    docs = make_contracts(n, currency=currency)
    before = deepcopy(docs)
    source, candidate = tmp_path / "internal.xlsx", tmp_path / "client.xlsx"
    build_workbook_with_diagnostics(*docs, source, diagnostics=[])
    source_bytes = source.read_bytes()
    client_export.export_client_workbook(source, candidate)
    assert source.read_bytes() == source_bytes
    assert docs == before
    validate_saved_report_workbook(source)
    original = openpyxl.load_workbook(source, keep_links=False)
    original_values = _all_values(original)
    for data_only in (False, True):
        wb = openpyxl.load_workbook(candidate, data_only=data_only, keep_links=False)
        assert tuple(wb.sheetnames) == CLIENT_SHEETS
        assert all(ws.sheet_state == "visible" for ws in wb)
        assert wb.custom_doc_props["SourceWorkbookSHA256"].value == hashlib.sha256(source_bytes).hexdigest()
        mapping = _mapping(wb)
        assert {(sheet, coord) for sheet, coord, *_ in mapping} == set(original_values)
        for sheet, coord, dest_sheet, dest_coord in mapping:
            expected = client_text(original_values[sheet, coord])
            actual = wb[dest_sheet][dest_coord].value
            assert actual == expected, (sheet, coord, dest_sheet, dest_coord)
            assert wb[dest_sheet][dest_coord].data_type != "f"
        assert not any(cell.data_type == "f" for ws in wb for row in ws for cell in row)
        assert sum(len(ws._charts) for ws in wb) == 4
        wb.close()
    original.close()


def test_all_260_forecast_values_keep_month_tariff_scenario_and_precision(tmp_path):
    analysis, tariffs, forecast, plan = make_contracts(6)
    # Distinguishable fractional series prevent swaps being hidden by equal fixtures.
    variants = [forecast["baseline"]] + [forecast["by_tariff"][key] for key in
                                         ("starter", "standard", "growth", "scale")]
    for variant_index, variant in enumerate(variants):
        for scenario_index, scenario in enumerate(variant.values()):
            scenario["monthly_organic_traffic"] = [10000 * variant_index + 100 * scenario_index + month + .123456789
                                   for month in range(13)]
    path = tmp_path / "client.xlsx"
    client_export.build_client_workbook(analysis, tariffs, forecast, plan, path)
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb["Прогноз"]
    for variant_index, variant in enumerate(variants):
        for scenario_index, scenario in enumerate(variant.values()):
            for month, wanted in enumerate(scenario["monthly_organic_traffic"]):
                assert ws.cell(4 + variant_index * 4 + scenario_index, month + 4).value == wanted
    dashboard = wb["Дашборд"]
    header = next(c.row for row in dashboard for c in row if c.value == "Горизонт")
    assert dashboard.cell(header + 5, 2).value == variants[0]["realistic"]["monthly_organic_traffic"][12]
    assert dashboard.cell(header + 5, 3).value == variants[4]["realistic"]["monthly_organic_traffic"][12]
    wb.close()


def _reference_values(wb, raw):
    sheet, (c1, r1, c2, r2) = range_to_tuple(raw)
    return [wb[sheet].cell(row, col).value for row in range(r1, r2 + 1)
            for col in range(c1, c2 + 1)]


def test_donor_chart_has_domain_categories_and_both_populations(tmp_path):
    docs = make_contracts(5)
    path = client_export.build_client_workbook(*docs, tmp_path / "client.xlsx")
    wb = openpyxl.load_workbook(path)
    chart = wb["Дашборд"]._charts[1]
    assert len(chart.series) == 2
    expected_subjects = [docs[0]["client"], *docs[0]["competitors"]]
    for index, key in enumerate(("referring_domains", "referring_domains_non_spam")):
        series = chart.series[index]
        assert _reference_values(wb, series.cat.strRef.f) == [s["domain"] for s in expected_subjects]
        assert _reference_values(wb, series.val.numRef.f) == [s["metrics"][key]["value"] for s in expected_subjects]
    wb.close()


def test_reorganized_internal_hyperlinks_point_to_their_original_fact(tmp_path):
    source, candidate = tmp_path / "canonical.xlsx", tmp_path / "client.xlsx"
    build_workbook_with_diagnostics(*make_contracts(3), source, diagnostics=[])
    client_export.export_client_workbook(source, candidate)
    wb = openpyxl.load_workbook(candidate)
    mapping = {(sheet, coord): (dest_sheet, dest_coord)
               for sheet, coord, dest_sheet, dest_coord in _mapping(wb)}
    origin = mapping["Предложение по ссылкам", "C44"]
    destination = mapping["Предложение по ссылкам", "A58"]
    link = wb[origin[0]][origin[1]].hyperlink
    assert link.target is None
    assert _reference_values(wb, link.location) == [wb[destination[0]][destination[1]].value]
    assert range_to_tuple(link.location)[0] == "Типы доноров"
    wb.close()


@pytest.mark.parametrize("mode", ["full", "potential_only"])
def test_forecast_modes_and_complete_diagnostics_remain_visible(tmp_path, mode):
    docs = make_contracts(3, forecast_mode=mode)
    warnings = [{"code": "SAMPLE_INCOMPLETE", "subject": "client.com",
                 "detail": "partial evidence"}]
    source = tmp_path / "canonical.xlsx"
    build_workbook_with_diagnostics(*docs, source, diagnostics=warnings)
    path = client_export.export_client_workbook(source, tmp_path / "client.xlsx")
    wb = openpyxl.load_workbook(path)
    values = list(_all_values(wb).values())
    assert "SAMPLE_INCOMPLETE" in values
    assert "client.com" in values
    assert not any("Предупреждения" == name for name in wb.sheetnames)
    if mode == "potential_only":
        assert wb["Прогноз"]["C4"].value is None
        assert len(wb["Прогноз"]._charts) == 0
        assert any("Помесячные числа" in str(value) for value in values)
    wb.close()


def test_unique_page_counts_do_not_count_query_rows(tmp_path):
    docs = make_contracts(3)
    page = docs[3]["strategy"]["months"][0]["pages"][0]
    page["queries"].append({"keyword": "second query", "position": 7, "volume": 91})
    path = client_export.build_client_workbook(*docs, tmp_path / "client.xlsx")
    wb = openpyxl.load_workbook(path)
    ws = wb["Стратегия"]
    row = next(c.row for cells in ws for c in cells if c.value == "Уникальных страниц в работе")
    assert ws.cell(row, 5).value == 4
    wb.close()


def test_delayed_start_annotations_do_not_shift_months_or_lose_month_twelve(tmp_path):
    from tests.test_forecast_delayed_start import _zero_start_contracts, _DELAYED
    path = client_export.build_client_workbook(*_zero_start_contracts(), tmp_path / "client.xlsx")
    wb = openpyxl.load_workbook(path)
    ws = wb["Прогноз"]
    assert ws["D3"].value == "Сейчас"
    assert ws["A55"].value == "0 (текущее)"
    assert ws["P3"].value == "12"
    for variant in range(5):
        for index, expected in enumerate(_DELAYED.values()):
            assert [ws.cell(4 + variant * 4 + index, month + 4).value
                    for month in range(13)] == expected
    dashboard = wb["Дашборд"]
    header = next(c.row for row in dashboard for c in row if c.value == "Горизонт")
    assert dashboard.cell(header + 5, 2).value == _DELAYED["realistic"][12]
    assert sum(c.value == "Первый месяц с ненулевым значением" for row in ws for c in row) == 5
    wb.close()


def _assert_text_fits(wb):
    for ws in wb:
        merges = {(m.min_row, m.min_col): m for m in ws.merged_cells.ranges}
        for cells in ws:
            for cell in cells:
                if cell.value is None:
                    continue
                area = merges.get((cell.row, cell.column))
                last_col = area.max_col if area else cell.column
                width = sum(ws.column_dimensions[get_column_letter(col)].width or 13
                            for col in range(cell.column, last_col + 1))
                last_row = area.max_row if area else cell.row
                height = sum(ws.row_dimensions[row].height or 15
                             for row in range(cell.row, last_row + 1))
                # Reference section labels deliberately overflow across empty cells.
                if cell.alignment.wrap_text:
                    size = cell.font.sz or 10
                    required = max(15, 1.2 * size * wrapped_lines(cell.value, width * 10 / size) + 3)
                    assert required <= height + .1, (ws.title, cell.coordinate)
                assert all((ws.row_dimensions[row].height or 26) <= 409
                           for row in range(cell.row, last_row + 1))


def test_long_notes_urls_and_comments_have_visible_space(tmp_path):
    docs = make_contracts(3)
    docs[3]["strategy"]["final_comment"] = "Long final disclosure. " * 300
    docs[3]["strategy"]["months"][0]["comment"] = "Long month commentary. " * 200
    for block in docs[3]["first_month"].values():
        block["rows"][0]["url"] = "https://client.com/" + "a" * 1800
    path = client_export.build_client_workbook(*docs, tmp_path / "client.xlsx")
    wb = openpyxl.load_workbook(path)
    _assert_text_fits(wb)
    wb.close()


def test_maximum_narrative_and_long_warning_are_visible(tmp_path):
    from linkscope.reporting.workbook import build_conclusion_blocks
    docs = make_contracts(3)
    blocks = build_conclusion_blocks(*docs[:3], {}, docs[3])
    blocks["resume"] = "Длинное заключение. " * 200  # exactly the 4000-character limit
    source = tmp_path / "canonical.xlsx"
    build_workbook_with_diagnostics(*docs, source, diagnostics=[
        {"code": "UNKNOWN_DETAIL", "subject": "client.com", "detail": "Long warning detail. " * 500}],
        narrative_blocks=blocks)
    path = client_export.export_client_workbook(source, tmp_path / "client.xlsx")
    wb = openpyxl.load_workbook(path)
    _assert_text_fits(wb)
    assert blocks["resume"] in _all_values(wb).values()
    wb.close()


def test_legacy_benchmark_does_not_become_a_claimed_median(tmp_path):
    source = tmp_path / "canonical.xlsx"
    build_workbook_with_diagnostics(*make_contracts(3), source, diagnostics=[])
    wb = openpyxl.load_workbook(source)
    # Earlier saved reports used arithmetic means outside annual-growth rows.
    wb["Анализ конкурентов"]["F3"] = 1014.166666666667
    wb["Анализ конкурентов"]["A15"] = "Ориентир в этой строке - среднее арифметическое."
    wb.save(source)
    path = client_export.export_client_workbook(source, tmp_path / "client.xlsx")
    output = openpyxl.load_workbook(path)
    assert output["Дашборд"]["A6"].value.startswith("Ориентир:")
    assert "Медиана" not in output["Дашборд"]["A6"].value
    assert output["Конкуренты"]["C7"].value == 1014.166666666667
    output.close()


def test_partial_forecast_matrix_fails_without_replacing_candidate(tmp_path):
    source, candidate = tmp_path / "canonical.xlsx", tmp_path / "client.xlsx"
    build_workbook_with_diagnostics(*make_contracts(3), source, diagnostics=[])
    wb = openpyxl.load_workbook(source)
    wb["Прогноз с учётом ссылок"]["A53"] = "broken month header"
    wb.save(source)
    candidate.write_bytes(b"previous candidate")
    with pytest.raises(ReportError):
        client_export.export_client_workbook(source, candidate)
    assert candidate.read_bytes() == b"previous candidate"


def test_source_hash_and_projection_use_one_immutable_snapshot(tmp_path, monkeypatch):
    source, replacement = tmp_path / "canonical.xlsx", tmp_path / "replacement.xlsx"
    build_workbook_with_diagnostics(*make_contracts(3), source, diagnostics=[])
    build_workbook_with_diagnostics(*make_contracts(4), replacement, diagnostics=[])
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    original_load = client_export.openpyxl.load_workbook
    def race(*args, **kwargs):
        source.write_bytes(replacement.read_bytes())
        return original_load(*args, **kwargs)
    monkeypatch.setattr(client_export.openpyxl, "load_workbook", race)
    output = client_export.export_client_workbook(source, tmp_path / "client.xlsx")
    wb = original_load(output)
    assert wb.custom_doc_props["SourceWorkbookSHA256"].value == digest
    assert "c4.com" not in _all_values(wb).values()
    wb.close()


def test_dashboard_attribution_and_gap_colors_follow_the_value_sign(tmp_path):
    path = client_export.build_client_workbook(*make_contracts(3), tmp_path / "client.xlsx")
    wb = openpyxl.load_workbook(path)
    ws = wb["Дашборд"]
    assert ws["D8"].value == "Domain Rating by Ahrefs"
    assert ws["D8"].hyperlink.target == "https://ahrefs.com/"
    rules = [rule for area, rules in wb["Конкуренты"].conditional_formatting._cf_rules.items()
             if str(area.sqref) == "D6:D18" for rule in rules]
    assert {(rule.type, rule.operator, tuple(rule.formula)) for rule in rules} == {
        ("cellIs", "greaterThan", ("0",)), ("cellIs", "lessThan", ("0",))}
    wb.close()


def test_output_is_atomic_and_source_cannot_be_overwritten(tmp_path, monkeypatch):
    source, candidate = tmp_path / "canonical.xlsx", tmp_path / "client.xlsx"
    build_workbook_with_diagnostics(*make_contracts(3), source, diagnostics=[])
    with pytest.raises(ReportError, match="overwrite"):
        client_export.export_client_workbook(source, source)
    candidate.write_bytes(b"previous review candidate")
    def fail(*args):
        raise ReportError("injected validation failure")
    monkeypatch.setattr(client_export, "_validate_projection", fail)
    with pytest.raises(ReportError, match="injected"):
        client_export.export_client_workbook(source, candidate)
    assert candidate.read_bytes() == b"previous review candidate"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["canonical.xlsx", "client.xlsx"]


def test_corrupt_or_formula_source_fails_before_replacing_candidate(tmp_path):
    source = tmp_path / "canonical.xlsx"
    build_workbook_with_diagnostics(*make_contracts(3), source, diagnostics=[])
    wb = openpyxl.load_workbook(source)
    wb.worksheets[0]["B3"] = "=1+1"
    wb.save(source)
    candidate = tmp_path / "client.xlsx"
    candidate.write_bytes(b"prior")
    with pytest.raises(ReportError, match="формул"):
        client_export.export_client_workbook(source, candidate)
    assert candidate.read_bytes() == b"prior"


def test_cli_reports_candidate_without_creating_delivery_binding(tmp_path, capsys):
    from tools.render_report import main
    source, candidate = tmp_path / "canonical.xlsx", tmp_path / "client.xlsx"
    build_workbook_with_diagnostics(*make_contracts(3), source, diagnostics=[])
    assert main([str(source), str(candidate)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["candidate"] == str(candidate.resolve())
    assert result["delivery_status"] == "offline_review_candidate"
    assert not (tmp_path / "report-binding.json").exists()
