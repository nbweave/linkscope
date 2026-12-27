"""Literal editorial acceptance and contextual many-to-one binding boundaries."""

from __future__ import annotations

import openpyxl
from openpyxl.comments import Comment
from openpyxl.worksheet.hyperlink import Hyperlink
import pytest

from linkscope.reporting.client_projection import (
    Projection, _dashboard_disclosures, _forecast_annotations, client_text,
)


@pytest.mark.parametrize(("before", "after"), [
    ('на листе "Предложение по ссылкам" и на листе "План первого месяца".',
     'на листе "Тарифы и план".'),
    ('На листе "План первого месяца" и на листе "Предложение по ссылкам".',
     'На листе "Тарифы и план".'),
    ('на листе "Прогноз" и на листе "Прогноз с учётом ссылок".',
     'на листе "Прогноз".'),
    ('на листе "Предложение по ссылкам" и на листе "Анализ конкурентов".',
     'на листе "Тарифы и план" и на листе "Конкуренты".'),
    ('на листе "План первого месяца" и на листе "План первого месяца".',
     'на листе "Тарифы и план" и на листе "Тарифы и план".'),
    ('на листе "Тарифы и план" и на листе "Тарифы и план".',
     'на листе "Тарифы и план" и на листе "Тарифы и план".'),
    ('на листе "Unknown" и на листе "План первого месяца".',
     'на листе "Unknown" и на листе "Тарифы и план".'),
    ('"Предложение по ссылкам" и "План первого месяца"; 123.45 https://x.invalid/a#b',
     '"Тарифы и план" и "Тарифы и план"; 123.45 https://x.invalid/a#b'),
    ('на листе "Предложение по ссылкам"!A1 и на листе "План первого месяца"!B2',
     'на листе "Тарифы и план"!A1 и на листе "Тарифы и план"!B2'),
    ('на листе "Предложение по ссылкам" и на листе "План первого месяца"#anchor',
     'на листе "Тарифы и план" и на листе "Тарифы и план"#anchor'),
    ('на листе "Предложение по ссылкам" либо на листе "План первого месяца".',
     'на листе "Тарифы и план" либо на листе "Тарифы и план".'),
])
def test_only_distinct_coordinated_source_sheet_references_collapse(before, after):
    assert client_text(before) == after
    assert client_text(after) == after


def _values(ws):
    return [c.value for row in ws for c in row if c.value is not None]


def test_nontext_values_do_not_change():
    for value in (None, False, 0, 123.456789):
        assert client_text(value) is value


@pytest.mark.parametrize("prefix", ["https://x.invalid/#", "https://x.invalid/", "#"])
def test_reference_shaped_url_or_anchor_payload_is_not_collapsed(prefix):
    before = prefix + 'на листе "Предложение по ссылкам" и на листе "План первого месяца"'
    after = prefix + 'на листе "Тарифы и план" и на листе "Тарифы и план"'
    assert client_text(before) == after


@pytest.mark.parametrize("suffix", ["/A1", "?range=B2", "'!A1", ":A1", " A1", " $A$1"])
def test_reference_with_nonprose_cell_or_url_suffix_is_not_collapsed(suffix):
    before = 'на листе "Предложение по ссылкам" и на листе "План первого месяца"' + suffix
    after = 'на листе "Тарифы и план" и на листе "Тарифы и план"' + suffix
    assert client_text(before) == after


def test_source_disclosure_titles_are_single_styled_sections_with_metadata():
    source = openpyxl.Workbook()
    conclusions = source.active
    conclusions.title = "Выводы и рекомендации"
    warnings = source.create_sheet("Предупреждения")
    conclusions["A1"] = "Unique conclusions and limitations"
    conclusions["A1"].comment = Comment("Heading evidence", "Reviewer")
    conclusions["A1"].hyperlink = Hyperlink(ref="A1", location="'Предупреждения'!C3")
    conclusions["A3"], conclusions["B3"] = "Recommendation", "All unique prose stays."
    warnings["A1"] = "Unique warnings and context"
    warnings["A3"], warnings["B3"], warnings["C3"] = "CODE", "Subject", "Exact warning 3.14."
    p = Projection(source)
    _dashboard_disclosures(p, 77)
    p.complete()
    ws = p.output["Дашборд"]
    assert _values(ws).count("Unique conclusions and limitations") == 1
    assert "Unique warnings and context" not in _values(ws)
    assert _values(p.output["Стратегия"]).count("Unique warnings and context") == 1
    assert "Выводы, рекомендации и ограничения" not in _values(ws)
    assert "Предупреждения и ограничения исходных данных" not in _values(ws)
    for sheet in source:
        for row in sheet:
            for cell in row:
                if cell.value is not None:
                    ds, dc = p.bindings[sheet.title, cell.coordinate]
                    assert p.output[ds][dc].value == cell.value
    heading = p.output["Дашборд"][p.bindings[conclusions.title, "A1"][1]]
    assert heading.row == 77
    assert heading.comment.text == "Heading evidence"
    assert heading.font.bold
    target = p.bindings[warnings.title, "C3"][1]
    assert heading.hyperlink.location == f"'Стратегия'!{target}:{target}"
    assert not p.output["Стратегия"].row_dimensions[p.output["Стратегия"][target].row].hidden
    code_sheet, code_coord = p.bindings[warnings.title, "A3"]
    assert p.output[code_sheet].row_dimensions[p.output[code_sheet][code_coord].row].hidden


def test_multicell_first_row_is_retained_without_reinterpreting_it_as_a_title():
    source = openpyxl.Workbook()
    source.active.title = "Выводы и рекомендации"
    source.create_sheet("Предупреждения")
    source.worksheets[0].append(["Unique label", "Unique text"])
    source.worksheets[1].append(["CODE", "Object", "Detail"])
    p = Projection(source)
    _dashboard_disclosures(p, 77)
    p.complete()
    for sheet in source:
        for cell in sheet[1]:
            ds, dc = p.bindings[sheet.title, cell.coordinate]
            assert p.output[ds][dc].value == cell.value


def _forecast_case(left="Exact note.", right="Exact note."):
    source = openpyxl.Workbook()
    source.active.title = "Прогноз"
    source.create_sheet("Прогноз с учётом ссылок")
    for ws in source:
        ws["A1"] = "Context " + ws.title
        ws.append(["Месяц", "Very pessimistic", "Pessimistic", "Realistic", "Optimistic"])
        for month in range(13):
            ws.append(["0 (текущее)" if month == 0 else month, 11, 22, 33, 44])
    source.worksheets[0]["A20"], source.worksheets[1]["A20"] = left, right
    return Projection(source)


def _annotations(p, rows=None):
    notes = rows or [(s, 20, 2) for s in p.source]
    _forecast_annotations(p, p.output["Прогноз"], notes, 58)
    return p.output["Прогноз"]


def test_exact_shared_forecast_tail_note_has_one_visible_cell_and_both_bindings():
    p = _forecast_case()
    ws = _annotations(p)
    assert _values(ws).count("Exact note.") == 1
    assert p.bindings["Прогноз", "A20"] == p.bindings["Прогноз с учётом ссылок", "A20"]
    row = ws[p.bindings["Прогноз", "A20"][1]].row
    assert not ws.row_dimensions[row].hidden


@pytest.mark.parametrize(("left", "right"), [
    ("Exact note.", "Exact note. "),
    ("Baseline limit: 3.", "Tariff limit: 3."),
    ('See "Предложение по ссылкам".', 'See "План первого месяца".'),
])
def test_raw_distinct_forecast_notes_remain_separately_bound(left, right):
    p = _forecast_case(left, right)
    _annotations(p)
    assert p.bindings["Прогноз", "A20"] != p.bindings["Прогноз с учётом ссылок", "A20"]
    for source, expected in zip(p.source, (client_text(left), client_text(right)), strict=True):
        ds, dc = p.bindings[source.title, "A20"]
        assert p.output[ds][dc].value == expected


@pytest.mark.parametrize("metadata", ["comment", "hyperlink"])
def test_identical_note_text_with_associated_metadata_remains_separate(metadata):
    p = _forecast_case()
    for ws in p.source:
        if metadata == "comment":
            ws["A20"].comment = Comment("Context " + ws.title, "Reviewer")
        else:
            ws["A20"].hyperlink = "https://" + ("baseline" if ws.title == "Прогноз" else "tariff") + ".invalid/"
    _annotations(p)
    assert p.bindings["Прогноз", "A20"] != p.bindings["Прогноз с учётом ссылок", "A20"]
    for source in p.source:
        ds, dc = p.bindings[source.title, "A20"]
        cell = p.output[ds][dc]
        if metadata == "comment":
            assert cell.comment.text == source["A20"].comment.text
        else:
            assert cell.hyperlink.target == source["A20"].hyperlink.target


def test_repeated_notes_within_one_forecast_source_keep_their_context():
    p = _forecast_case()
    source = p.source["Прогноз"]
    source["A22"] = "Exact note."
    ws = _annotations(p, [(source, 20, 2), (source, 22, 2)])
    assert _values(ws).count("Exact note.") == 2
    assert p.bindings[source.title, "A20"] != p.bindings[source.title, "A22"]


@pytest.mark.parametrize(("left_count", "right_count"), [(1, 2), (2, 1), (2, 2), (1, 3), (3, 1)])
def test_cross_source_pairing_preserves_each_original_source_multiplicity(left_count, right_count):
    p = _forecast_case()
    notes = []
    for source, count in zip(p.source, (left_count, right_count), strict=True):
        for index in range(count):
            row = 20 + index * 2
            source.cell(row, 1, "Exact note.")
            notes.append((source, row, 2))
    ws = _annotations(p, notes)
    assert _values(ws).count("Exact note.") == max(left_count, right_count)
    for source, count in zip(p.source, (left_count, right_count), strict=True):
        destinations = [p.bindings[source.title, f"A{20 + index * 2}"] for index in range(count)]
        assert len(set(destinations)) == count
    left = {p.bindings["Прогноз", f"A{20 + index * 2}"] for index in range(left_count)}
    right = {p.bindings["Прогноз с учётом ссылок", f"A{20 + index * 2}"] for index in range(right_count)}
    assert len(left & right) == min(left_count, right_count)


def test_emphasized_tail_headers_keep_their_own_following_note_context():
    from openpyxl.styles import Font
    p = _forecast_case("Important assumptions", "Important assumptions")
    notes = []
    for source in p.source:
        source["A20"].font = Font(bold=True)
        source["A21"] = "Unique limitation " + source.title
        notes.extend([(source, 20, 2), (source, 21, 2)])
    ws = _annotations(p, notes)
    assert _values(ws).count("Important assumptions") == 2
    assert p.bindings["Прогноз", "A20"] != p.bindings["Прогноз с учётом ссылок", "A20"]
    for source in p.source:
        heading = ws[p.bindings[source.title, "A20"][1]]
        note = ws[p.bindings[source.title, "A21"][1]]
        assert heading.row < note.row
        assert heading.font.bold


@pytest.mark.parametrize("context", ["heading", "table", "plain"])
def test_identical_notes_after_local_tail_headers_or_tables_remain_separate(context):
    from openpyxl.styles import Font
    p = _forecast_case()
    notes = []
    for source in p.source:
        source["A18"] = "Local context " + source.title
        if context == "heading":
            source["A18"].font = Font(bold=True)
        elif context == "table":
            source["B18"] = "Specific basis " + source.title
        notes.extend([(source, 18, 2), (source, 20, 2)])
    ws = _annotations(p, notes)
    assert _values(ws).count("Exact note.") == 2
    assert p.bindings["Прогноз", "A20"] != p.bindings["Прогноз с учётом ссылок", "A20"]
    for source in p.source:
        heading = ws[p.bindings[source.title, "A18"][1]]
        note = ws[p.bindings[source.title, "A20"][1]]
        assert heading.row < note.row


def test_identical_tail_notes_after_reordered_prose_keep_original_associations():
    p = _forecast_case("First note.", "Second note.")
    p.source["Прогноз"]["A22"] = "Second note."
    p.source["Прогноз с учётом ссылок"]["A22"] = "First note."
    notes = [(s, row, 2) for s in p.source for row in (20, 22)]
    ws = _annotations(p, notes)
    assert _values(ws).count("First note.") == _values(ws).count("Second note.") == 2
    assert len(set(p.bindings.values())) == 4
    for source in p.source:
        assert ws[p.bindings[source.title, "A20"][1]].row < ws[p.bindings[source.title, "A22"][1]].row


def test_very_long_disclosure_title_retains_visible_vertical_prose_span():
    from tests.test_client_report_format import _assert_text_fits
    source = openpyxl.Workbook()
    source.active.title = "Выводы и рекомендации"
    source.create_sheet("Предупреждения")["A1"] = "Warnings"
    title = "Long unique title with limitations. " * 750
    source.active["A1"] = title
    p = Projection(source)
    _dashboard_disclosures(p, 77)
    p.complete()
    ds, dc = p.bindings[source.active.title, "A1"]
    assert p.output[ds][dc].value == title
    assert _values(p.output[ds]).count(title) == 1
    assert any(m.min_row <= p.output[ds][dc].row < m.max_row
               for m in p.output[ds].merged_cells.ranges)
    _assert_text_fits(p.output)


def test_single_column_notes_inside_or_between_tariff_blocks_are_not_global_notes():
    p = _forecast_case()
    source = p.source["Прогноз с учётом ссылок"]
    source["A25"] = "Another tariff"
    source["A26"] = "Месяц"
    for month in range(13):
        for col, value in enumerate(["0 (текущее)" if month == 0 else month, 11, 22, 33, 44], 1):
            source.cell(27 + month, col, value)
    ws = _annotations(p)
    assert _values(ws).count("Exact note.") == 2
    assert p.bindings["Прогноз", "A20"] != p.bindings[source.title, "A20"]


def test_multicolumn_scenario_annotations_keep_all_values_and_context():
    p = _forecast_case()
    for source in p.source:
        source["B20"], source["C20"], source["D20"], source["E20"] = 2, 4, 6, 8
    _annotations(p)
    assert p.bindings["Прогноз", "A20"] != p.bindings["Прогноз с учётом ссылок", "A20"]
    for source in p.source:
        for cell in source[20][:5]:
            ds, dc = p.bindings[source.title, cell.coordinate]
            assert p.output[ds][dc].value == cell.value
