"""Pre-implementation falsifier for the offer-sheet copy consistency change.

Contract: docs/agent-runs/SPAM-SEGMENT-REPORTING-20261005/contract.md, 7.1 and 7.2.
The composition column averaging the with_spam shares must not be called a share
"in the showcase" and must not link to the showcase sheet, because its figure is
not on that sheet. Offer numeric snapshots remain frozen from code at 826e95f.
Non-offer cell snapshots were refreshed on 2026-10-07 for the authorized all-row
median comparison, clean population estimate, and four approved first-month
exact-anchor minimum disclosures (10 to 20), after an independent cell audit
against 22008bd4 and the report-only candidate. The audit preserved all unaffected
cells and original sample rows; complete non-offer assertions apply without exclusions.

The report-copy 3.1 migration was audited against the exact approved Oct7 build
8098700abbf378f835162cdd12546a890aaf3bd6. In both cases only conclusions B9 changes:
the ratio is explicitly labelled initial/base potential, with the value 1.4 and
all other text unchanged. Current hashes, exact old/new B9 values, reconstruction
of both prior full-sheet hashes and unchanged cell metadata pin that exception.

The 2026-10-08 arithmetic-reference copy migration was independently compared
with the exact 9d7eaaa base in both cases: only conclusions B3 and B7 changed,
with all numeric cells and metadata unchanged. Exact old/new values restore the
complete 3.1 hashes before the existing B9 migration restores earlier hashes.
No cell is excluded from any whole-sheet or metadata comparison.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sys
from copy import deepcopy

import pytest

from linkscope.reporting.contracts import SHEET_OFFER, SHEET_TYPE_SHARES_SHOWCASE
from linkscope.reporting.tariff_options import LINK_TYPES, sample_type_note
from tests import test_spam_segment_showcase_falsifier as showcase_falsifier
from tests.test_spam_segment_showcase_falsifier import (
    _build,
    _numbers,
    _texts,
    consistent_analysis,
)

FROZEN_OFFER_NUMBERS = {
    "base": json.loads(
        '[["B3", 100], ["C3", 100], ["D3", 200], ["E3", 300], ["F3", 200], ["I3", 20], ["J3", 120], ["B4", 50], ["C4", 50], ["D4", 60], ["E4", 70], ["F4", 60], ["I4", 0], ["J4", 0], ["B5", 10], ["C5", 9], ["D5", 10], ["E5", 11], ["F5", 10], ["I5", 116], ["J5", 290], ["B6", 40], ["C6", 31], ["D6", 32], ["E6", 33], ["F6", 35], ["I6", 0], ["J6", 0], ["B7", 200], ["C7", 300], ["D7", 600], ["E7", 900], ["F7", 600], ["I7", 0], ["J7", 0], ["B8", 100], ["C8", 81], ["D8", 82], ["E8", 83], ["F8", 80], ["I8", 15], ["J8", 90], ["J9", 500], ["B10", 20], ["C10", 10], ["D10", 20], ["E10", 30], ["B11", 10], ["C11", 5], ["D11", 10], ["E11", 15], ["B12", 0.2], ["C12", 0.1], ["D12", 0.1666666666666667], ["E12", 0.2142857142857143], ["I12", 25], ["J12", 150], ["I13", 2], ["J13", 540], ["I14", 100], ["J14", 250], ["I15", 0], ["J15", 0], ["I16", 0], ["J16", 0], ["I17", 10], ["J17", 60], ["J18", 1000], ["I21", 30], ["J21", 180], ["I22", 3], ["J22", 810], ["I23", 120], ["J23", 300], ["I24", 0], ["J24", 0], ["I25", 0], ["J25", 0], ["I26", 35], ["J26", 210], ["J27", 1500], ["I30", 40], ["J30", 240], ["I31", 4], ["J31", 1080], ["I32", 200], ["J32", 500], ["I33", 0], ["J33", 0], ["I34", 0], ["J34", 0], ["I35", 30], ["J35", 180], ["J36", 2000], ["B45", 0.2305033238366572], ["C45", 0.2139886016800367], ["E45", 20], ["F45", 25], ["G45", 30], ["H45", 40], ["B46", 0.3849952516619183], ["C46", 0.3100189971999388], ["E46", 0], ["F46", 2], ["G46", 3], ["H46", 4], ["B47", 0.1154985754985755], ["C47", 0.1429111633309024], ["E47", 116], ["F47", 100], ["G47", 120], ["H47", 200], ["E48", 0], ["F48", 0], ["G48", 0], ["H48", 0], ["B49", 0.03849952516619184], ["C49", 0.04763705444363414], ["E49", 0], ["F49", 0], ["G49", 0], ["H49", 0], ["B50", 0.07699905033238368], ["C50", 0.09527410888726828], ["E50", 15], ["F50", 10], ["G50", 35], ["H50", 30], ["B60", 40], ["C60", 41], ["D60", 42], ["E60", 43], ["F60", 42], ["B61", 45], ["C61", 45], ["D61", 55], ["E61", 65], ["B63", 7], ["C63", 8], ["D63", 9], ["E63", 10], ["F63", 9], ["B64", 15], ["C64", 14], ["D64", 13], ["E64", 12], ["F64", 13], ["B65", 6], ["C65", 6], ["D65", 6], ["E65", 6], ["F65", 6], ["B66", 2], ["C66", 2], ["D66", 2], ["E66", 2], ["F66", 2], ["B67", 1], ["C67", 1], ["D67", 1], ["E67", 1], ["F67", 1], ["B68", 4], ["C68", 4], ["D68", 4], ["E68", 4], ["F68", 4], ["B69", 5], ["C69", 6], ["D69", 7], ["E69", 8], ["F69", 7], ["B71", 0.175], ["C71", 0.1951219512195122], ["D71", 0.2142857142857143], ["E71", 0.2325581395348837], ["F71", 0.2139886016800367], ["B72", 0.375], ["C72", 0.3414634146341464], ["D72", 0.3095238095238095], ["E72", 0.2790697674418605], ["F72", 0.3100189971999388], ["B73", 0.15], ["C73", 0.1463414634146341], ["D73", 0.1428571428571428], ["E73", 0.1395348837209302], ["F73", 0.1429111633309024], ["B74", 0.05], ["C74", 0.04878048780487805], ["D74", 0.04761904761904762], ["E74", 0.04651162790697674], ["F74", 0.04763705444363414], ["B75", 0.025], ["C75", 0.02439024390243903], ["D75", 0.02380952380952381], ["E75", 0.02325581395348837], ["F75", 0.02381852722181707], ["B76", 0.1], ["C76", 0.0975609756097561], ["D76", 0.09523809523809523], ["E76", 0.09302325581395349], ["F76", 0.09527410888726828], ["B77", 0.125], ["C77", 0.1463414634146341], ["D77", 0.1666666666666667], ["E77", 0.186046511627907], ["F77", 0.1663515472364026]]'
    ),
    "spam_only": json.loads(
        '[["B3", 100], ["C3", 100], ["D3", 200], ["E3", 300], ["F3", 200], ["I3", 20], ["J3", 120], ["B4", 50], ["C4", 50], ["D4", 60], ["E4", 70], ["F4", 60], ["I4", 0], ["J4", 0], ["B5", 10], ["C5", 9], ["D5", 10], ["E5", 11], ["F5", 10], ["I5", 116], ["J5", 290], ["B6", 40], ["C6", 31], ["D6", 32], ["E6", 33], ["F6", 35], ["I6", 0], ["J6", 0], ["B7", 200], ["C7", 300], ["D7", 600], ["E7", 900], ["F7", 600], ["I7", 0], ["J7", 0], ["B8", 100], ["C8", 81], ["D8", 82], ["E8", 83], ["F8", 80], ["I8", 15], ["J8", 90], ["J9", 500], ["B10", 20], ["C10", 10], ["D10", 20], ["E10", 30], ["B11", 10], ["C11", 5], ["D11", 10], ["E11", 15], ["B12", 0.2], ["C12", 0.1], ["D12", 0.1666666666666667], ["E12", 0.2142857142857143], ["I12", 25], ["J12", 150], ["I13", 2], ["J13", 540], ["I14", 100], ["J14", 250], ["I15", 0], ["J15", 0], ["I16", 0], ["J16", 0], ["I17", 10], ["J17", 60], ["J18", 1000], ["I21", 30], ["J21", 180], ["I22", 3], ["J22", 810], ["I23", 120], ["J23", 300], ["I24", 0], ["J24", 0], ["I25", 0], ["J25", 0], ["I26", 35], ["J26", 210], ["J27", 1500], ["I30", 40], ["J30", 240], ["I31", 4], ["J31", 1080], ["I32", 200], ["J32", 500], ["I33", 0], ["J33", 0], ["I34", 0], ["J34", 0], ["I35", 30], ["J35", 180], ["J36", 2000], ["B45", 0.2305033238366572], ["C45", 0.2139886016800367], ["E45", 20], ["F45", 25], ["G45", 30], ["H45", 40], ["B46", 0.3849952516619183], ["C46", 0.3100189971999388], ["E46", 0], ["F46", 2], ["G46", 3], ["H46", 4], ["B47", 0.1154985754985755], ["C47", 0.1429111633309024], ["E47", 116], ["F47", 100], ["G47", 120], ["H47", 200], ["E48", 0], ["F48", 0], ["G48", 0], ["H48", 0], ["B49", 0.03849952516619184], ["C49", 0], ["E49", 0], ["F49", 0], ["G49", 0], ["H49", 0], ["B50", 0.07699905033238368], ["C50", 0.09527410888726828], ["E50", 15], ["F50", 10], ["G50", 35], ["H50", 30], ["B60", 38], ["C60", 39], ["D60", 40], ["E60", 41], ["F60", 40], ["B61", 45], ["C61", 45], ["D61", 55], ["E61", 65], ["B63", 7], ["C63", 8], ["D63", 9], ["E63", 10], ["F63", 9], ["B64", 15], ["C64", 14], ["D64", 13], ["E64", 12], ["F64", 13], ["B65", 6], ["C65", 6], ["D65", 6], ["E65", 6], ["F65", 6], ["B66", 0], ["C66", 0], ["D66", 0], ["E66", 0], ["F66", 0], ["B67", 1], ["C67", 1], ["D67", 1], ["E67", 1], ["F67", 1], ["B68", 4], ["C68", 4], ["D68", 4], ["E68", 4], ["F68", 4], ["B69", 5], ["C69", 6], ["D69", 7], ["E69", 8], ["F69", 7], ["B71", 0.175], ["C71", 0.1951219512195122], ["D71", 0.2142857142857143], ["E71", 0.2325581395348837], ["F71", 0.2139886016800367], ["B72", 0.375], ["C72", 0.3414634146341464], ["D72", 0.3095238095238095], ["E72", 0.2790697674418605], ["F72", 0.3100189971999388], ["B73", 0.15], ["C73", 0.1463414634146341], ["D73", 0.1428571428571428], ["E73", 0.1395348837209302], ["F73", 0.1429111633309024], ["B74", 0], ["C74", 0], ["D74", 0], ["E74", 0], ["F74", 0], ["B75", 0.025], ["C75", 0.02439024390243903], ["D75", 0.02380952380952381], ["E75", 0.02325581395348837], ["F75", 0.02381852722181707], ["B76", 0.1], ["C76", 0.0975609756097561], ["D76", 0.09523809523809523], ["E76", 0.09302325581395349], ["F76", 0.09527410888726828], ["B77", 0.125], ["C77", 0.1463414634146341], ["D77", 0.1666666666666667], ["E77", 0.186046511627907], ["F77", 0.1663515472364026]]'
    ),
}
FROZEN_OTHER_SHEETS_PRIOR_SHA256 = {
    # 2026-10-07: independently audited against the prior 22008bd4 snapshots.
    # Both cases change 30 authorized analysis cell values and four approved
    # first-month plan disclosures at A14/A31/A48/A65 (exact minimum 10 to 20).
    # Base also adds
    # the clean population estimate below 15 unchanged showcase sample rows;
    # spam_only retains its identical refusal. The five other non-offer sheets
    # and both frozen offer numeric coordinate/value lists remain unchanged.
    "base": '250749503c90456c71a5e2646111d66f67c50ee4cf856c97ca3282dca2ff8cf6',
    "spam_only": '184630fa5782cf06895f090df1f1b4cab4d45f85c658003aaac886ff08995d75',
}
FROZEN_OTHER_SHEETS_VERSION = "report-copy-mean-reference-20261008"
FROZEN_REFERENCE_PRIOR_SHA256 = {
    "base": "9d8e3dbabd1a5f30ee5e5d4d7825bd47a623a360a261a0f18b58e8e23d776e4a",
    "spam_only": "0ff487c534886a758bbf3ea199f91c67c3760fe41e683541a8e0d02070254030",
}
FROZEN_OTHER_SHEETS_SHA256 = {
    "base": "27149e33486f8cb1ea891efdb571f3f2ea54a316351f2481b3e09413aac46643",
    "spam_only": "bf97c0afd5ce9963ec5e1a6cd644f3148ce1b221f32f80a266139dc529ac9df9",
}
FROZEN_REFERENCE_CELL_MIGRATIONS = {
    ("Выводы и рекомендации", "B3"): (
        "Переходов из поиска за месяц у client.com - 200, у конкурентов в среднем - 600. Сравнение построено на сохранённых показателях отобранных конкурентов и описывает положение внутри этой выборки, а не по всему рынку. Показатели по каждому конкуренту приведены на листе \"Анализ конкурентов\".",
        "Переходов из поиска за месяц у client.com - 200, среднее арифметическое у конкурентов (справочно) - 600. Сравнение построено на сохранённых показателях отобранных конкурентов и описывает положение внутри этой выборки, а не по всему рынку. Показатели по каждому конкуренту приведены на листе \"Анализ конкурентов\".",
    ),
    ("Выводы и рекомендации", "B7"): (
        "Расчётная разница со средним по конкурентам: 20 доменов-доноров и 400 переходов из поиска в месяц. Положительная разница показывает, сколько клиенту не хватает до ориентира по конкурентам, отрицательная - насколько он его опережает. Ориентир считается только по сайтам конкурентов, показатели клиента в него не входят. По доменам-донорам и переходам из поиска ориентир - среднее по конкурентам, а по строкам годового прироста на листе \"Анализ конкурентов\" - медиана, которая уменьшает влияние отдельных крайних значений. Ни один конкурент выборки не выделяется резко отличающимися показателями, поэтому среднее по выборке не смещено отдельным сайтом.",
        "Справочная расчётная разница со средним арифметическим по конкурентам: 20 доменов-доноров и 400 переходов из поиска в месяц. Положительная разница показывает, сколько клиенту не хватает до соответствующего ориентира по конкурентам, отрицательная - насколько он его опережает. Ориентир считается только по сайтам конкурентов, показатели клиента в него не входят. На листе \"Анализ конкурентов\" по всем числовым строкам основной ориентир - медиана, которая уменьшает влияние отдельных крайних значений. Среднее арифметическое и разница с ним приведены справочно; исходные средние сохраняются для расчёта тарифов и прогноза. Ни один конкурент выборки не выделяется резко отличающимися показателями, поэтому среднее по выборке не смещено отдельным сайтом.",
    ),
}
FROZEN_OTHER_CELL_MIGRATIONS = {
    ("Выводы и рекомендации", "B9"): (
        "На основании расчётов прогнозируем возможный трафик при заданных исходных данных. "
        "Отношение расчётного трафика к текущему: 1,4. "
        "Фактический результат может отличаться. "
        "При выборе бюджета учитывайте ограничения исходных данных.",
        "На основании расчётов прогнозируем возможный трафик при заданных исходных данных. "
        "Отношение базового расчётного трафика к текущему по исходной модели: 1,4. "
        "Фактический результат может отличаться. "
        "При выборе бюджета учитывайте ограничения исходных данных.",
    ),
}
# Observed identically in the prior and current build: coordinates, data types,
# number formats and hyperlinks, including the financial/forecast sheets.
FROZEN_OTHER_SHEETS_CELL_METADATA_SHA256 = {
    "base": "a60a28f8b13b787c5d80fd1751c73c3e23b51e274767ae44a481f70632e4e93e",
    "spam_only": "469bd3c21499ffc0427196f725865254b7a2cf468a8179769a92a8a5c6f65ff4",
}
SPAM_ONLY_KEY = "pbn"
FORBIDDEN_TYPOGRAPHY = "«»“”„–—"


# ---------------------------------------------------------------- fixtures


def _spam_only_type(contracts):
    """One type exists only among spam donors: counted in with_spam, zero without."""
    without = contracts[0]["type_shares"]["without_spam"]
    for subject in (without["client"], *without["competitors"]):
        subject["categories"][SPAM_ONLY_KEY] = {"count": 0, "share": 0.0}
    without["competitor_average"][SPAM_ONLY_KEY] = {"count": 0.0, "share": 0.0}
    return contracts


def _conserving_spam_only_type(contracts):
    """pbn exists only among spam donors AND each subject's partition stays valid.

    Each subject's clean pbn donors become spam donors: spam rises by that count,
    the clean types lose it, so spam plus the clean types is still the sample.
    Clean counts and shares are recomputed; the full basis is untouched.
    """
    analysis = contracts[0]
    bag = analysis["type_shares"]
    spam, without = {}, {}
    for subject, clean in zip(
        (bag["with_spam"]["client"], *bag["with_spam"]["competitors"]),
        (bag["without_spam"]["client"], *bag["without_spam"]["competitors"]),
    ):
        counts = {k: v["count"] for k, v in clean["categories"].items()}
        moved = counts[SPAM_ONLY_KEY]
        counts[SPAM_ONLY_KEY] = 0
        spam[subject["domain"]] = subject["spam"]["count"] + moved
        without[subject["domain"]] = counts
    showcase_falsifier._set_type_shares(analysis, spam, without)
    return contracts


CASES = {"base": consistent_analysis, "spam_only": lambda: _spam_only_type(consistent_analysis())}


def _offer(tmp_path, case="base"):
    return _build(tmp_path, CASES[case]())[SHEET_OFFER]


def _composition_header_row(ws):
    rows = [
        r for r in range(1, ws.max_row + 1)
        if ws.cell(r, 1).value == "Тип" and "без спама" in str(ws.cell(r, 3).value or "")
    ]
    assert len(rows) == 1, rows
    return rows[0]


def _with_spam_column(ws, analysis, header):
    """The column whose first type row holds the with_spam average share."""
    key, label = LINK_TYPES[0]
    row = next(r for r in range(header + 1, header + 10) if ws.cell(r, 1).value == label)
    want = analysis["type_shares"]["with_spam"]["competitor_average"][key]["share"]
    columns = [
        c for c in range(2, 5)
        if isinstance(ws.cell(row, c).value, (int, float))
        and math.isclose(ws.cell(row, c).value, want, abs_tol=1e-9)
    ]
    assert len(columns) == 1, columns
    return columns[0]


def _links(ws):
    out = []
    for row in ws.iter_rows():
        for cell in row:
            if cell.hyperlink is not None:
                out.append((cell, cell.hyperlink.location or cell.hyperlink.target or ""))
    return out


def _target_sheet(location):
    if "!" not in location:
        return None
    return location.rsplit("!", 1)[0].strip("'")


def _notes_cell(ws):
    found = [t for t in _texts(ws) if t.startswith(("Есть ", "Нет ", "Тип ")) or "Тип донора определяется" in t]
    notes = [t for t in found if "Тип донора определяется" in t]
    assert len(notes) == 1
    return notes[0]


# ------------------------------------------------- 1 composition header


def test_with_spam_header_names_the_full_sample_with_spam(tmp_path):
    analysis = consistent_analysis()[0]
    ws = _build(tmp_path, consistent_analysis())[SHEET_OFFER]
    header = _composition_header_row(ws)
    column = _with_spam_column(ws, analysis, header)
    text = str(ws.cell(header, column).value).lower()
    assert "полн" in text and "спам" in text
    assert "витрин" not in text


# ------------------------------------------------------------- 2 links


def test_with_spam_header_has_no_showcase_link(tmp_path):
    analysis = consistent_analysis()[0]
    ws = _build(tmp_path, consistent_analysis())[SHEET_OFFER]
    header = _composition_header_row(ws)
    cell = ws.cell(header, _with_spam_column(ws, analysis, header))
    assert cell.hyperlink is None or _target_sheet(cell.hyperlink.location or "") != SHEET_TYPE_SHARES_SHOWCASE


def test_every_remaining_offer_link_points_to_an_existing_sheet_or_cell(tmp_path):
    wb = _build(tmp_path, consistent_analysis())
    ws = wb[SHEET_OFFER]
    links = _links(ws)
    assert links, "the offer sheet keeps its valid internal link"
    for cell, location in links:
        if location.startswith("http"):
            continue
        sheet = _target_sheet(location)
        if sheet is None:
            row = int("".join(ch for ch in location if ch.isdigit()))
            assert 1 <= row <= ws.max_row, (cell.coordinate, location)
        else:
            assert sheet in wb.sheetnames, (cell.coordinate, location)


def test_showcase_links_sit_only_on_cells_whose_figure_is_on_the_showcase(tmp_path):
    wb = _build(tmp_path, consistent_analysis())
    showcase = wb[SHEET_TYPE_SHARES_SHOWCASE]
    texts = set(_texts(showcase))
    numbers = [v for _c, v in _numbers(showcase)]
    for cell, location in _links(wb[SHEET_OFFER]):
        if _target_sheet(location) != SHEET_TYPE_SHARES_SHOWCASE:
            continue
        value = cell.value
        present = value in texts or any(
            isinstance(value, (int, float)) and math.isclose(value, n, abs_tol=1e-9) for n in numbers
        )
        assert present, (cell.coordinate, value)


# ------------------------------------------------------------ 3 lead text


def _lead(ws):
    header = _composition_header_row(ws)
    return str(ws.cell(header - 1, 1).value)


def test_lead_does_not_call_the_with_spam_share_a_showcase_share(tmp_path):
    lead = _lead(_offer(tmp_path)).lower()
    assert "доля в витрине" not in lead


def test_lead_does_not_promise_header_links_that_do_not_exist(tmp_path):
    analysis = consistent_analysis()[0]
    ws = _offer(tmp_path)
    lead = _lead(ws).lower()
    if "ссылки в заголовках" in lead:
        header = _composition_header_row(ws)
        keep = _with_spam_column(ws, analysis, header)
        showcase_links = [
            c for c, loc in _links(ws)
            if c.row == header and c.column != keep and _target_sheet(loc) == SHEET_TYPE_SHARES_SHOWCASE
        ]
        assert showcase_links, "lead promises header links to the showcase but none exist"


def test_lead_states_spam_donors_keep_original_type_and_showcase_shows_only_spam(tmp_path):
    lead = _lead(_offer(tmp_path))
    low = lead.lower()
    assert any(stem in low for stem in ("исходн", "своему типу", "основному типу"))
    assert "только" in low
    assert "Спам" in lead


# --------------------------------------------------- 4 sample_type_note

NOTE_HOMEPAGE = "Размещение на главной странице, а не отдельный основной тип донора."
NOTE_UNKNOWN = "Нет сопоставимых данных о типе; неизвестное не считается нулём."
NOTE_CLEAN = "Есть в выборке без спама; количество в тарифе определяется расчётом."
NOTE_ABSENT = "Тип не распознан в доступной выборке; отсутствие у сайтов не установлено."


def test_note_for_a_type_only_among_spam_describes_the_full_sample(tmp_path):
    analysis = _spam_only_type(consistent_analysis())[0]
    note = sample_type_note(analysis, SPAM_ONLY_KEY).lower()
    assert "витрин" not in note
    assert "полн" in note and "спам" in note


def test_note_branches_other_than_spam_only_keep_their_exact_text():
    analysis = consistent_analysis()[0]
    assert sample_type_note(analysis, "homepage") == NOTE_HOMEPAGE
    assert sample_type_note(analysis, "crowd") == NOTE_CLEAN
    broken = deepcopy(analysis)
    del broken["type_shares"]["without_spam"]
    assert sample_type_note(broken, "crowd") == NOTE_UNKNOWN
    absent = _spam_only_type(consistent_analysis())[0]
    for subject in (absent["type_shares"]["with_spam"]["client"], *absent["type_shares"]["with_spam"]["competitors"]):
        subject["categories"][SPAM_ONLY_KEY] = {"count": 0, "share": 0.0}
    assert sample_type_note(absent, SPAM_ONLY_KEY) == NOTE_ABSENT


def test_offer_notes_cell_for_a_spam_only_type_has_no_showcase_wording(tmp_path):
    notes = _notes_cell(_offer(tmp_path, "spam_only")).lower()
    label = dict(LINK_TYPES)[SPAM_ONLY_KEY]
    sentence = next(p for p in notes.split(". ") if label.lower() in p)
    assert "без спама" not in sentence.split(":")[1], "scenario not effective: type still non-spam-present"
    assert "витрин" not in notes
    assert "полн" in notes and "спам" in notes


# --------------------------------------------- 5 offer numbers unchanged


@pytest.mark.parametrize("case", ["base", "spam_only"])
def test_offer_sheet_numeric_cells_equal_the_frozen_snapshot(tmp_path, case):
    got = [list(item) for item in _numbers(_offer(tmp_path, case))]
    frozen = FROZEN_OFFER_NUMBERS[case]
    assert len(got) == len(frozen)
    assert [c for c, _v in got] == [c for c, _v in frozen]
    for (coordinate, value), (_c, want) in zip(got, frozen):
        assert value == want, coordinate
    assert sorted(v for _c, v in got) == sorted(v for _c, v in frozen)


# ------------------------------------- 6 versioned non-offer cell snapshots


@pytest.mark.parametrize("case", ["base", "spam_only"])
def test_every_other_sheet_is_cell_identical_to_the_frozen_build(tmp_path, case):
    wb = _build(tmp_path, CASES[case]())
    others = {
        ws.title: [[c.value for c in row] for row in ws.iter_rows()]
        for ws in wb.worksheets
        if ws.title != SHEET_OFFER
    }
    digest = hashlib.sha256(json.dumps(others, ensure_ascii=False, default=str).encode()).hexdigest()
    assert digest == FROZEN_OTHER_SHEETS_SHA256[case]
    prior = deepcopy(others)
    for (sheet, coordinate), (before, after) in FROZEN_REFERENCE_CELL_MIGRATIONS.items():
        cell = wb[sheet][coordinate]
        assert cell.value == after, (FROZEN_OTHER_SHEETS_VERSION, sheet, coordinate)
        assert re.findall(r"\d+(?:[.,]\d+)?", before) == re.findall(r"\d+(?:[.,]\d+)?", after)
        prior[sheet][cell.row - 1][cell.column - 1] = before
    reference_digest = hashlib.sha256(json.dumps(prior, ensure_ascii=False, default=str).encode()).hexdigest()
    assert reference_digest == FROZEN_REFERENCE_PRIOR_SHA256[case]
    for (sheet, coordinate), (before, after) in FROZEN_OTHER_CELL_MIGRATIONS.items():
        cell = wb[sheet][coordinate]
        assert cell.value == after, (FROZEN_OTHER_SHEETS_VERSION, sheet, coordinate)
        prior[sheet][cell.row - 1][cell.column - 1] = before
    prior_digest = hashlib.sha256(json.dumps(prior, ensure_ascii=False, default=str).encode()).hexdigest()
    assert prior_digest == FROZEN_OTHER_SHEETS_PRIOR_SHA256[case]
    metadata = {
        ws.title: [
            [c.coordinate, c.data_type, c.number_format,
             (c.hyperlink.location or c.hyperlink.target) if c.hyperlink else None]
            for row in ws.iter_rows() for c in row
        ]
        for ws in wb.worksheets if ws.title != SHEET_OFFER
    }
    metadata_digest = hashlib.sha256(json.dumps(metadata, ensure_ascii=False, default=str).encode()).hexdigest()
    assert metadata_digest == FROZEN_OTHER_SHEETS_CELL_METADATA_SHA256[case]


@pytest.mark.parametrize("case", ["base", "spam_only"])
@pytest.mark.parametrize("mutation", [
    "unrelated_text", "unrelated_number", "approved_copy", "format", "type", "hyperlink",
])
def test_versioned_snapshot_migration_still_rejects_every_unapproved_change(
        tmp_path, monkeypatch, case, mutation):
    wb = _build(tmp_path, CASES[case]())
    numeric = next(
        cell for ws in wb.worksheets if ws.title != SHEET_OFFER
        for row in ws.iter_rows() for cell in row
        if isinstance(cell.value, (int, float)) and not isinstance(cell.value, bool)
    )
    if mutation == "unrelated_text":
        wb["Анализ конкурентов"]["A15"] = "An unauthorized explanation"
    elif mutation == "unrelated_number":
        numeric.value += 1
    elif mutation == "approved_copy":
        wb["Выводы и рекомендации"]["B3"] = "An unauthorized replacement"
    elif mutation == "format":
        numeric.number_format = "0.000000000"
    elif mutation == "type":
        numeric.data_type = "s"
    else:
        numeric.hyperlink = "https://example.invalid/unapproved"
    monkeypatch.setattr(sys.modules[__name__], "_build", lambda *_args, **_kwargs: wb)
    with pytest.raises(AssertionError):
        test_every_other_sheet_is_cell_identical_to_the_frozen_build(tmp_path, case)


# ------------------------------------------- 7 showcase invariants kept


@pytest.mark.parametrize(
    "name",
    [
        "test_conservation_rows_sum_to_sample_and_match_analysis",
        "test_conservation_competitor_average_is_mean_over_competitors",
        "test_exactly_one_table_and_no_overlay_row",
        "test_sheet_names_order_and_no_formulas_on_showcase",
        "test_input_analysis_is_not_mutated",
    ],
)
def test_showcase_invariants_of_the_prior_falsifier_still_hold(tmp_path, name):
    getattr(showcase_falsifier, name)(tmp_path)


# ---------------------------------------------------- 8 typography


@pytest.mark.parametrize("case", ["base", "spam_only"])
def test_changed_cells_use_plain_russian_typography(tmp_path, case):
    analysis = CASES[case]()[0]
    ws = _offer(tmp_path, case)
    header = _composition_header_row(ws)
    cells = [_lead(ws), *(str(ws.cell(header, c).value) for c in range(1, 9)), _notes_cell(ws)]
    cells.append(sample_type_note(analysis, SPAM_ONLY_KEY))
    for text in cells:
        for ch in FORBIDDEN_TYPOGRAPHY:
            assert ch not in text, (repr(ch), text)


# ------------------------------- 9 conservation-valid spam-only companion


def test_a_conservation_valid_spam_only_type_builds_the_showcase_and_a_truthful_note(tmp_path):
    contracts = _conserving_spam_only_type(consistent_analysis())
    analysis = contracts[0]
    bag = analysis["type_shares"]
    for with_spam, clean in zip(
        (bag["with_spam"]["client"], *bag["with_spam"]["competitors"]),
        (bag["without_spam"]["client"], *bag["without_spam"]["competitors"]),
    ):
        sample = sum(v["count"] for v in with_spam["categories"].values())
        assert with_spam["spam"]["count"] + sum(v["count"] for v in clean["categories"].values()) == sample
        assert clean["categories"][SPAM_ONLY_KEY]["count"] == 0
        assert with_spam["categories"][SPAM_ONLY_KEY]["count"] > 0
    wb = _build(tmp_path, contracts)
    showcase = wb[SHEET_TYPE_SHARES_SHOWCASE]
    assert _numbers(showcase), "the showcase refused a conservation-valid fixture"
    assert not any("нельзя построить" in t for t in _texts(showcase))
    header = showcase_falsifier._header_row(showcase)
    columns, _avg = showcase_falsifier._subject_columns(showcase, header)
    rows = [showcase_falsifier._row_of(showcase, label, after=header) for label in showcase_falsifier.ROW_LABELS]
    sample_row = showcase_falsifier._row_of(showcase, showcase_falsifier.SAMPLE_LABEL, after=rows[-1])
    for column in columns:
        assert sum(showcase.cell(r, column).value for r in rows) == showcase.cell(sample_row, column).value
    note = sample_type_note(analysis, SPAM_ONLY_KEY).lower()
    assert "полн" in note and "спам" in note and "витрин" not in note
    notes = _notes_cell(wb[SHEET_OFFER]).lower()
    assert "витрин" not in notes
