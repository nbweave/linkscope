# -*- coding: utf-8 -*-
"""Wave 10 client-copy and geometry regressions on the assembled workbook.

The stakeholder feedback that opened Wave 10 was about what the reader sees, so
these tests read the saved book rather than the renderer helpers:

D2  a measured zero keeps absolute monthly scenarios and says so on both
    forecast sheets, while missing, negative and positive baselines are untouched.
D3  the showcase basis shows every donor under its own primary category and
    marks spam as an independent overlay; the tariff basis is unchanged.
C   client copy carries no raw variable name, no decision identifier, no price
    catalogue, no unsupported cause or timeframe, and uses agency punctuation.
G   every wrapped label reserves enough row height for the text actually written.
"""

from __future__ import annotations

import math
import re
import textwrap
from pathlib import Path
from typing import Any

import openpyxl
import pytest

from linkscope.modules.report import (
    SHEET_ANALYSIS,
    SHEET_CONCLUSIONS,
    SHEET_FORECAST,
    SHEET_FORECAST_LINKS,
    SHEET_NAMES,
    SHEET_OFFER,
    SHEET_STRATEGY,
    SHEET_TYPE_SHARES_SHOWCASE,
    SHEET_TYPE_SHARES_TARIFF,
    build_workbook,
)
from linkscope.reporting.contracts import (
    ANALYSIS_METRIC_ROWS,
    DR_ATTRIBUTION_TEXT,
    OFFER_METRIC_ROWS,
    TYPE_SHARE_KEYS,
)
from linkscope.reporting.styles import LINE_HEIGHT, wrapped_lines
from tests.test_report import make_contracts

ZERO_START_NOTE = (
    "Прогноз показан в абсолютных месячных значениях и начинается с этого уровня."
)


def _share_cell(count: int, share: float) -> dict[str, Any]:
    return {"count": count, "share": share}


def _write(tmp_path: Path, analysis, tariffs, forecast, plan, name="report.xlsx"):
    path = tmp_path / name
    build_workbook(analysis, tariffs, forecast, plan, path)
    return openpyxl.load_workbook(path)


def _sheet_strings(ws) -> list[tuple[int, int, str]]:
    return [
        (row, column, value)
        for row in range(1, ws.max_row + 1)
        for column in range(1, ws.max_column + 1)
        if isinstance(value := ws.cell(row, column).value, str)
    ]


# ---------------------------------------------------------------------------
# D2: zero-start forecast rendering
# ---------------------------------------------------------------------------


def _zero_start_contracts(n: int = 3):
    analysis, tariffs, forecast, plan = make_contracts(n)
    forecast["current_organic_traffic"] = 0
    forecast["potential_ratio"] = None
    return analysis, tariffs, forecast, plan


def test_zero_current_full_mode_renders_monthly_tables_on_both_sheets(
    tmp_path: Path,
) -> None:
    """Falsifier: a zero baseline used to withhold every monthly number."""
    wb = _write(tmp_path, *_zero_start_contracts())
    for name in (SHEET_FORECAST, SHEET_FORECAST_LINKS):
        ws = wb[name]
        numbers = [
            ws.cell(row, column).value
            for row, column, _ in [(r, c, None) for r in range(1, ws.max_row + 1) for c in range(2, 6)]
            if isinstance(ws.cell(row, column).value, (int, float))
        ]
        assert numbers, name
        blob = " ".join(text for _row, _col, text in _sheet_strings(ws))
        # A withheld potential block would announce itself; it must not be here.
        assert "Помесячные числа" not in blob
        assert "расчёт потенциала" not in blob


@pytest.mark.parametrize("sheet", [SHEET_FORECAST, SHEET_FORECAST_LINKS])
def test_zero_start_note_states_the_measured_zero_without_claiming_infinity(
    tmp_path: Path, sheet: str
) -> None:
    wb = _write(tmp_path, *_zero_start_contracts())
    ws = wb[sheet]
    notes = [text for _row, _col, text in _sheet_strings(ws) if ZERO_START_NOTE in text]
    assert len(notes) == 1
    note = notes[0]
    assert "Текущий трафик: 0 переходов из поиска в месяц." in note
    assert "Относительный рост от нулевого значения не рассчитывается." in note
    assert "бесконечно" not in note
    assert "гарант" not in note.lower()
    row = next(r for r, _c, text in _sheet_strings(ws) if ZERO_START_NOTE in text)
    assert ws.cell(row, 1).alignment.wrap_text is True
    assert ws.row_dimensions[row].height is not None


@pytest.mark.parametrize("current", [200, 1, None, -5])
def test_zero_start_note_is_absent_for_any_non_zero_or_unusable_baseline(
    tmp_path: Path, current: object
) -> None:
    """Anti-regression: the note is keyed on a measured zero, nothing else."""
    analysis, tariffs, forecast, plan = make_contracts(3)
    if current is None:
        forecast.pop("current_organic_traffic")
    else:
        forecast["current_organic_traffic"] = current
    wb = _write(tmp_path, analysis, tariffs, forecast, plan)
    for name in (SHEET_FORECAST, SHEET_FORECAST_LINKS):
        blob = " ".join(text for _r, _c, text in _sheet_strings(wb[name]))
        assert ZERO_START_NOTE not in blob


def test_potential_only_zero_current_names_the_zero_without_promising_a_series(
    tmp_path: Path,
) -> None:
    """No monthly numbers are written, so the absolute-series note must stay away."""
    analysis, tariffs, forecast, plan = make_contracts(3, forecast_mode="potential_only")
    forecast["current_organic_traffic"] = 0
    forecast["potential_ratio"] = None
    wb = _write(tmp_path, analysis, tariffs, forecast, plan)
    blob = " ".join(text for _r, _c, text in _sheet_strings(wb[SHEET_FORECAST]))
    assert "Относительный рост от нулевого текущего трафика не рассчитывается." in blob
    assert "Текущий трафик: 0 переходов из поиска в месяц." in blob
    assert ZERO_START_NOTE not in blob
    assert "бесконечно" not in blob


# ---------------------------------------------------------------------------
# D3: the showcase basis on the saved sheet
# ---------------------------------------------------------------------------


def _showcase_contracts(n: int = 3):
    """A sample where one articles donor is also marked spam."""
    analysis, tariffs, forecast, plan = make_contracts(n)
    categories = {
        "crowd": _share_cell(2, 0.2),
        "articles": _share_cell(5, 0.5),
        "submits": _share_cell(3, 0.3),
        "pbn": _share_cell(0, 0.0),
        "web3": _share_cell(0, 0.0),
        "regional_directory": _share_cell(0, 0.0),
        "other": _share_cell(0, 0.0),
    }
    average = {key: {"count": 3.5, "share": value["share"]} for key, value in categories.items()}
    showcase = analysis["type_shares"]["with_spam"]
    for subject in (showcase["client"], *showcase["competitors"]):
        subject["categories"] = {key: dict(value) for key, value in categories.items()}
        subject["spam"] = _share_cell(1, 0.1)
    showcase["competitor_average"] = average
    # the spam-marked donor is an articles donor: without spam the articles are 4, the sample stays 10
    nonspam_categories = {**categories, "articles": _share_cell(4, 0.4444)}
    nonspam = analysis["type_shares"]["without_spam"]
    for subject in (nonspam["client"], *nonspam["competitors"]):
        subject["categories"] = {key: dict(value) for key, value in nonspam_categories.items()}
    return analysis, tariffs, forecast, plan


def test_showcase_categories_sum_to_one_and_spam_is_a_separate_row(
    tmp_path: Path,
) -> None:
    """Contract section 3: spam is a row of the one exclusive table, so spam and the types sum to the sample."""
    wb = _write(tmp_path, *_showcase_contracts())
    ws = wb[SHEET_TYPE_SHARES_SHOWCASE]
    labels = {ws.cell(row, 1).value: row for row in range(3, 12)}
    for _key, label in TYPE_SHARE_KEYS:
        assert label in labels
    spam_row = labels["Спам"]
    assert ws.cell(spam_row, 2).value == 1
    assert ws.cell(spam_row, 3).value == pytest.approx(0.1)
    # the spam-marked articles donor appears only under Спам: Статьи keep the 4 donors without spam
    assert ws.cell(labels["Статьи"], 2).value == 4
    total = ws.cell(spam_row, 3).value + sum(ws.cell(labels[label], 3).value for _key, label in TYPE_SHARE_KEYS)
    assert total == pytest.approx(1.0)
    assert "Спам (отдельная отметка)" not in labels


def test_showcase_sheet_names_the_sample_and_the_segment_in_client_words(
    tmp_path: Path,
) -> None:
    wb = _write(tmp_path, *_showcase_contracts())
    ws = wb[SHEET_TYPE_SHARES_SHOWCASE]
    assert ws["A11"].value == "Размер выборки, доноров"
    assert ws["B11"].value == 10
    assert ws["A12"].value == "Доноров без спама" and ws["B12"].value == 9
    strings = [str(item.value) for row in ws.iter_rows() for item in row if isinstance(item.value, str)]
    note = max(strings, key=len)  # the explanatory note is the longest text of the sheet
    assert all(stem in note.lower() for stem in ("один раз", "не тип", "распознавани", "без спама", "главн",
                                         "предупрежден", "выборк"))
    assert not any(ch in text for text in strings for ch in "«»—–")
    note_cell = next(item for row in ws.iter_rows() for item in row if item.value == note)
    assert note_cell.alignment.wrap_text is True


def test_tariff_basis_keeps_its_own_basis_and_wording_under_the_tariffs(tmp_path: Path) -> None:
    """The non-spam basis kept its meaning when it moved into the offer sheet."""
    wb = _write(tmp_path, *_showcase_contracts())
    ws = wb[SHEET_OFFER]
    labels = [ws.cell(row, 1).value for row in range(40, ws.max_row + 1)]
    assert "Основа состава тарифов: выборка доноров без спама" in labels
    assert "Доноров в выборке после исключения спама" in labels
    note = ws.cell(ws.max_row, 1).value
    assert "после исключения спама" in note
    assert "основой состава тарифов" in note
    # No spam row on the tariff basis: spam donors are excluded, not overlaid.
    assert not any(label and str(label).startswith("Спам") for label in labels)
    assert SHEET_TYPE_SHARES_TARIFF not in wb.sheetnames


def test_empty_sample_says_so_without_claiming_the_site_has_no_links(
    tmp_path: Path,
) -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    analysis["type_shares"]["with_spam"] = {}
    wb = _write(tmp_path, analysis, tariffs, forecast, plan)
    ws = wb[SHEET_TYPE_SHARES_SHOWCASE]
    assert ws["A2"].value == (
        "Нет данных о классифицированной выборке доноров. Это не означает, "
        "что у сайта нет ссылок."
    )
    assert ws["A2"].alignment.wrap_text is True
    assert "A2:D2" in {str(item) for item in ws.merged_cells.ranges}
    # No table is drawn at all, so nothing can be read as a measured zero.
    assert ws["A11"].value is None


def test_average_counts_render_with_stable_human_precision(tmp_path: Path) -> None:
    """A mean of donor counts is fractional; it must not be shown as an integer."""
    wb = _write(tmp_path, *_showcase_contracts())
    ws = wb[SHEET_TYPE_SHARES_SHOWCASE]
    average_count_col = 2 + 2 * 4
    for row in range(3, 4 + len(TYPE_SHARE_KEYS)):  # the spam row and the seven types
        cell = ws.cell(row, average_count_col)
        assert cell.number_format == "#,##0.00"
    assert ws.cell(3, average_count_col).value == pytest.approx(1.0)
    assert ws.cell(4, average_count_col).value == pytest.approx(2.0)
    assert ws.cell(11, average_count_col).number_format == "#,##0.00"


# ---------------------------------------------------------------------------
# C: client copy across every sheet
# ---------------------------------------------------------------------------

# Ahrefs metric names are the vendor's own, and the attribution is required.
ALLOWED_LATIN = {
    "Ahrefs",
    "by",
    "Domain",
    "Rating",
    "URL",
    "PBN",
    "WEB",
    "Starter",
    "Standard",
    "Growth",
    "Scale",
    "Tier",
    "USD",
    "EUR",
    "GBP",
}
# ISO country codes come from the settings and identify the geography.
_COUNTRY_CODE = re.compile(r"^[A-Z]{2}$")
_LATIN_RUN = re.compile(r"[A-Za-z][A-Za-z0-9]*")
_HOST_LIKE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-]*\.[A-Za-z]{2,}")
_WEB_ADDRESS = re.compile(r"https?://\S+")
_DECISION_ID = re.compile(r"\b(?:[БВ]-?\d|TZ\s*\d|ТЗ\s*\d|O-\d|OPEN\b)")
_RAW_VARIABLE = re.compile(
    r"\b(?:referring_domains|domain_rating|url_traffic|is_spam|macro_f1|pbn_precision"
    r"|classified_not_other|page_checks|coverage|K_[A-Za-zА-Яа-я]+|T_max|potential_ratio"
    r"|forecast_mode|withheld_reason|unit_prices|price_list)\b"
)


def _all_client_text(wb) -> list[tuple[str, int, int, str]]:
    return [
        (name, row, column, text)
        for name in SHEET_NAMES
        for row, column, text in _sheet_strings(wb[name])
    ]


@pytest.mark.parametrize("forecast_mode", ["full", "potential_only"])
def test_client_copy_uses_agency_punctuation_on_every_sheet(
    tmp_path: Path, forecast_mode: str
) -> None:
    wb = _write(tmp_path, *make_contracts(3, forecast_mode=forecast_mode))
    for name, row, column, text in _all_client_text(wb):
        for forbidden in ("«", "»", "—", "–"):
            assert forbidden not in text, (name, row, column, text)


@pytest.mark.parametrize("forecast_mode", ["full", "potential_only"])
def test_client_copy_carries_no_raw_variable_or_decision_identifier(
    tmp_path: Path, forecast_mode: str
) -> None:
    wb = _write(tmp_path, *make_contracts(3, forecast_mode=forecast_mode))
    for name, row, column, text in _all_client_text(wb):
        assert _RAW_VARIABLE.search(text) is None, (name, row, column, text)
        assert _DECISION_ID.search(text) is None, (name, row, column, text)


@pytest.mark.parametrize("forecast_mode", ["full", "potential_only"])
def test_client_copy_latin_runs_are_only_hosts_or_approved_vendor_names(
    tmp_path: Path, forecast_mode: str
) -> None:
    """English prose is not client copy; vendor metric names and hosts are."""
    wb = _write(tmp_path, *make_contracts(3, forecast_mode=forecast_mode))
    for name, row, column, text in _all_client_text(wb):
        cleaned = _HOST_LIKE.sub(" ", _WEB_ADDRESS.sub(" ", text))
        for token in _LATIN_RUN.findall(cleaned):
            if _COUNTRY_CODE.match(token):
                continue
            assert token in ALLOWED_LATIN, (name, row, column, token, text)


def test_offer_price_note_states_geo_and_currency_without_a_price_catalogue(
    tmp_path: Path,
) -> None:
    """Falsifier: the note used to publish a per-link price list beside the tariffs."""
    wb = _write(tmp_path, *make_contracts(3))
    note = wb[SHEET_OFFER]["H38"].value
    assert "Гео:" in note
    assert "Валюта:" in note
    assert "Цены за 1 ссылку" not in note
    assert "состав и суммы показаны в тарифных таблицах" in note
    assert not re.search(r"\d", note.split("Валюта:")[1])


def test_offer_note_never_names_the_client_script_or_a_decision_code(
    tmp_path: Path,
) -> None:
    """The N>3 layout warning was internal engineering copy."""
    wb = _write(tmp_path, *make_contracts(5))
    joined = " ".join(text for _r, _c, text in _sheet_strings(wb[SHEET_OFFER]))
    assert "Скрипт клиента" not in joined
    assert not any(code in joined for code in ("DEC-", "ISSUE-"))
    assert "Раскладка N=" not in joined
    assert "Оформление отчёта предварительное." in joined


def test_forecast_disclaimer_states_no_unsupported_cause_or_timeframe(
    tmp_path: Path,
) -> None:
    wb = _write(tmp_path, *make_contracts(3))
    for name in (SHEET_FORECAST, SHEET_FORECAST_LINKS):
        blob = " ".join(text for _r, _c, text in _sheet_strings(wb[name]))
        assert "Фактический трафик может отличаться" in blob
        for forbidden in ("обычно близок", "в течение полугода", "гарант", "топовых конкурентов"):
            assert forbidden not in blob


def test_potential_only_sheet_names_no_horizon_it_cannot_support(
    tmp_path: Path,
) -> None:
    wb = _write(tmp_path, *make_contracts(3, forecast_mode="potential_only"))
    blob = " ".join(text for _r, _c, text in _sheet_strings(wb[SHEET_FORECAST]))
    assert "Эта оценка не определяет срок достижения результата." in blob
    assert "двенадцати месяцев" not in blob
    assert "Причина:" not in blob


def test_dr_attribution_is_present_exactly_once_per_sheet(tmp_path: Path) -> None:
    wb = _write(tmp_path, *make_contracts(3))
    for name in (SHEET_OFFER, SHEET_ANALYSIS):
        ws = wb[name]
        hits = [
            ws.cell(row, column)
            for row, column, text in _sheet_strings(ws)
            if text == DR_ATTRIBUTION_TEXT
        ]
        assert len(hits) == 1, name
        assert hits[0].hyperlink is not None


def test_metric_labels_are_consistent_between_the_two_metric_tables() -> None:
    """The same metric must not be called two different things in one book."""
    offer = {key: label for label, key, _avg in OFFER_METRIC_ROWS}
    analysis = {key: label for label, key, _avg in ANALYSIS_METRIC_ROWS}
    shared = set(offer) & set(analysis)
    assert shared
    for key in shared:
        assert offer[key] == analysis[key], key


# ---------------------------------------------------------------------------
# G: wrapped labels reserve the height the written text needs
# ---------------------------------------------------------------------------


def _needed_lines(text: str, width: float) -> int:
    capacity = max(1, int(width * 0.85))
    return sum(
        max(1, len(textwrap.wrap(line, width=capacity, break_on_hyphens=False)))
        for line in str(text).split("\n")
    )


def test_offer_and_analysis_metric_labels_are_not_clipped(tmp_path: Path) -> None:
    """Falsifier: the longest labels were written into a single-line row."""
    wb = _write(tmp_path, *make_contracts(3))
    for name, first_row, labels in (
        (SHEET_OFFER, 3, [row[0] for row in OFFER_METRIC_ROWS]),
        (SHEET_ANALYSIS, 2, [row[0] for row in ANALYSIS_METRIC_ROWS]),
    ):
        ws = wb[name]
        width = ws.column_dimensions["A"].width or 28.0
        for offset, label in enumerate(labels):
            row = first_row + offset
            assert ws.cell(row, 1).value == label
            assert ws.cell(row, 1).alignment.wrap_text is True
            height = ws.row_dimensions[row].height
            assert height is not None, (name, label)
            assert height >= _needed_lines(label, width) * 16, (name, label, height)


def test_conclusions_rows_reserve_height_for_the_written_block(tmp_path: Path) -> None:
    wb = _write(tmp_path, *make_contracts(3))
    ws = wb[SHEET_CONCLUSIONS]
    for row in range(3, 10, 2):
        text = ws.cell(row, 2).value
        assert isinstance(text, str) and text
        height = ws.row_dimensions[row].height
        assert height is not None
        assert height >= 16 * (len(text) // 90 + 1)
        assert math.isfinite(height)


def _clipped_cells(wb) -> list[tuple[str, int, int, float, float]]:
    """Every wrapped cell whose reserved height cannot hold its own text, on the pipeline's sheets."""
    from tools.workbook_layout_audit import clipped_cells

    return clipped_cells(wb, SHEET_NAMES)


@pytest.mark.parametrize("n", [3, 4, 5, 6])
@pytest.mark.parametrize("forecast_mode", ["full", "potential_only"])
def test_no_wrapped_cell_is_clipped_in_any_supported_layout(
    tmp_path: Path, n: int, forecast_mode: str
) -> None:
    """Falsifier: fixed row heights clipped notes, disclaimers and long labels."""
    wb = _write(tmp_path, *make_contracts(n, forecast_mode=forecast_mode))
    assert _clipped_cells(wb) == []


def test_no_wrapped_cell_is_clipped_with_a_zero_baseline(tmp_path: Path) -> None:
    wb = _write(tmp_path, *_zero_start_contracts())
    assert _clipped_cells(wb) == []


def test_the_longest_strategy_note_is_not_clipped(tmp_path: Path) -> None:
    """Falsifier: the closing strategy note sits in a merged block that never grows.

    The fixture note is two short sentences, so build a note close to the
    longest the plan stage can emit, with every optional sentence and a long
    list of unlisted pages, and require the sheet to reserve room for all of it.
    """
    from linkscope.plan.constants import (
        _EXACT_SHORTFALL_ALLOCATION,
        _EXACT_SHORTFALL_CAP,
        _EXACT_SHORTFALL_HEAD,
        _EXACT_SHORTFALL_POINTER,
        _EXACT_SHORTFALL_SOME_TARIFFS,
        _EXACT_SHORTFALL_WORDING_AND_CAP,
        _PLURAL_EXACT_ANCHOR_GENITIVE,
        _STRATEGY_FINAL,
        _STRATEGY_FINAL_AUTHORED_ANCHORS,
        _STRATEGY_FINAL_PACING,
        _STRATEGY_FINAL_PACING_STAYS,
        _STRATEGY_FINAL_PLAN_WIDER,
        _STRATEGY_FINAL_REPEATS,
        _STRATEGY_FINAL_UNLISTED_MANY,
    )
    from linkscope.plan.pages import _band_overflow_text

    # Both overflowing classes, scoped to some tariffs: the longest overflow text.
    overflow = _band_overflow_text(
        [("real", {"unanchored": {}, "partial": {}})], tariffs=4
    )
    analysis, tariffs, forecast, plan = make_contracts(3)
    plan["strategy"]["final_comment"] = (
        _STRATEGY_FINAL
        + _STRATEGY_FINAL_PACING
        + _STRATEGY_FINAL_PACING_STAYS
        + _STRATEGY_FINAL_PLAN_WIDER
        + _STRATEGY_FINAL_UNLISTED_MANY.format(
            urls=", ".join(f"https://client.example/section-{index}" for index in range(8))
        )
        + "."
        + _STRATEGY_FINAL_REPEATS
        + _STRATEGY_FINAL_AUTHORED_ANCHORS
        + _EXACT_SHORTFALL_HEAD
        + _EXACT_SHORTFALL_CAP.format(
            cap=2, cap_noun=_PLURAL_EXACT_ANCHOR_GENITIVE[1], where="в части тарифов "
        )
        + _EXACT_SHORTFALL_WORDING_AND_CAP.format(
            scope=_EXACT_SHORTFALL_SOME_TARIFFS, worded=2, pages=6, pages_noun="страниц",
            each="каждую из них", cap=2, cap_noun=_PLURAL_EXACT_ANCHOR_GENITIVE[1],
        )
        + _EXACT_SHORTFALL_ALLOCATION.format(scope=_EXACT_SHORTFALL_SOME_TARIFFS)
        + overflow
        + _EXACT_SHORTFALL_POINTER
    )
    wb = _write(tmp_path, analysis, tariffs, forecast, plan)
    assert _clipped_cells(wb) == []


# A month comment as long as the plan stage writes for a measured page pair: about
# 530 characters with a full section URL, as in a real AdvisoryCo strategy.
LONG_MONTH_COMMENT = (
    "Месяц 2: продолжаем 4 страницы прошлого месяца. Усиливаем запросы на позициях 4-10. "
    'Главная страница: продолжаем усиливать запрос "открытие компании в дубае"; текущие '
    "показатели: позиция 6, частотность 30. Страница "
    "https://client.example/en/mainland-company-formation-dubai: продолжаем усиливать запрос "
    '"dubai mainland company formation"; текущие показатели: позиция 7, частотность 250. '
    "В фокусе первичное усиление выбранных запросов; внутри группы выше стоят запросы с "
    "большей известной частотностью. Основа текущего фокуса: позиции 4-10."
)


def _strategy_build(tmp_path: Path, name: str, pages: list[int], comments: list[str],
                    queries: int = 1):
    """The strategy sheet for months of the given page counts and comments."""
    analysis, tariffs, forecast, plan = make_contracts(3)
    months = plan["strategy"]["months"]
    template = months[0]["pages"][0]
    for month, count, comment in zip(months, pages, comments):
        month["pages"] = [
            {**template, "url": f"https://client.example/section-{index}",
             "queries": list(template["queries"]) * queries}
            for index in range(count)
        ]
        month["comment"] = comment
    wb = _write(tmp_path, analysis, tariffs, forecast, plan, name=name)
    return wb, wb[SHEET_STRATEGY]


def _strategy_cells(ws) -> list[tuple[int, int, Any, str]]:
    return [
        (cell.row, cell.column, cell.value, cell.style_id)
        for row in ws.iter_rows()
        for cell in row
    ]


@pytest.mark.parametrize("pages", [[1, 2, 3, 4, 0, 4], [4, 4, 4, 4, 4, 1]])
def test_a_long_month_comment_is_not_clipped(tmp_path: Path, pages: list[int]) -> None:
    """Falsifier: month rows were sized from the URL and query columns only.

    The merged comment in column D never grows, so a long comment beside one to four
    short pages had 34 to 136 points for about ten lines of text.
    """
    comments = [LONG_MONTH_COMMENT] * len(pages)
    wb, ws = _strategy_build(tmp_path, "long.xlsx", pages, comments)
    assert _clipped_cells(wb) == []
    base_wb, base = _strategy_build(tmp_path, "empty.xlsx", pages, [""] * len(pages))
    # Only row heights change: values, styles, merges and the sheet's rows stay put,
    # and no URL/query row is given less room than without the comment.
    assert ws.max_row == base.max_row
    assert sorted(map(str, ws.merged_cells.ranges)) == sorted(map(str, base.merged_cells.ranges))
    cells, base_cells = _strategy_cells(ws), _strategy_cells(base)
    assert [cell[:2] + cell[3:] for cell in cells] == [cell[:2] + cell[3:] for cell in base_cells]
    changed = [(new, old) for new, old in zip(cells, base_cells) if new != old]
    assert len(changed) == sum(1 for count in pages if count)
    assert all(
        new[1] == 4 and new[2] == LONG_MONTH_COMMENT and old[2] in ("", None)
        for new, old in changed
    )
    grown = [
        row for row in range(5, ws.max_row + 1)
        if (ws.row_dimensions[row].height or 0) > (base.row_dimensions[row].height or 0)
    ]
    assert grown
    for row in range(1, ws.max_row + 1):
        assert (ws.row_dimensions[row].height or 0) >= (base.row_dimensions[row].height or 0)
    # Growth is the missing height only, give or take the quarter-point rounding.
    needed = LINE_HEIGHT * wrapped_lines(LONG_MONTH_COMMENT, ws.column_dimensions["D"].width)
    row = 5
    for count in filter(None, pages):  # a month without pages has no rows
        rows = range(row, row + count)
        before = sum(base.row_dimensions[r].height for r in rows)
        after = sum(ws.row_dimensions[r].height for r in rows)
        assert max(before, needed) <= after <= max(before, needed + 0.25 * count)
        row += count


def test_month_rows_keep_their_height_when_the_comment_already_fits(tmp_path: Path) -> None:
    """Controls: short, empty and query-heavy months keep exactly their earlier heights."""
    pages = [4, 1, 2, 3, 4, 2]
    comments = ["Месяц 1.", "", LONG_MONTH_COMMENT[:60], "", "Месяц 5.", LONG_MONTH_COMMENT]
    wb, ws = _strategy_build(tmp_path, "mixed.xlsx", pages, comments, queries=12)
    assert _clipped_cells(wb) == []
    _, base = _strategy_build(tmp_path, "base.xlsx", pages, [""] * len(pages), queries=12)
    for row in range(1, ws.max_row + 1):
        assert ws.row_dimensions[row].height == base.row_dimensions[row].height


def test_the_empty_warnings_placeholder_reserves_its_own_row(tmp_path: Path) -> None:
    from linkscope.reporting.warnings import SHEET_WARNINGS, sheet_warnings

    book = openpyxl.Workbook()
    ws = sheet_warnings(book, [])
    assert ws["A4"].value == "Предупреждений нет"
    assert ws.title == SHEET_WARNINGS
    assert ws.row_dimensions[4].height is not None
    assert ws.row_dimensions[4].height >= 32.0


# ---------------------------------------------------------------------------
# Safe degradation: malformed upstream must not read as a measured zero
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "categories",
    [
        None,
        "not a mapping",
        {"crowd": {"count": None, "share": 0.0}},
        {"crowd": {"count": True, "share": 0.0}},
        {"crowd": {"count": -1, "share": 0.0}},
        {"crowd": {"count": float("nan"), "share": 0.0}},
        {"crowd": {"count": float("inf"), "share": 0.0}},
        {"crowd": {"count": "12", "share": 0.0}},
    ],
)
def test_sample_size_is_withheld_rather_than_shown_as_zero(categories: Any) -> None:
    """A count the renderer cannot read is unknown, not a measured empty sample."""
    from linkscope.reporting.comparison import _category_sample_size

    assert _category_sample_size(categories) is None


def test_sample_size_sums_only_the_primary_categories() -> None:
    from linkscope.reporting.comparison import _category_sample_size

    categories = {key: {"count": 2, "share": 0.0} for key, _label in TYPE_SHARE_KEYS}
    categories["spam"] = {"count": 99, "share": 1.0}
    assert _category_sample_size(categories) == 2 * len(TYPE_SHARE_KEYS)


@pytest.mark.parametrize("payload", [None, "not a mapping", {"with_spam": "wrong"}])
def test_missing_type_shares_render_the_no_sample_note(
    tmp_path: Path, payload: Any
) -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    if payload is None or isinstance(payload, str):
        analysis["type_shares"] = payload
    else:
        analysis["type_shares"] = {**analysis["type_shares"], **payload}
    wb = _write(tmp_path, analysis, tariffs, forecast, plan)
    ws = wb[SHEET_TYPE_SHARES_SHOWCASE]
    assert "Нет данных о классифицированной выборке доноров." in ws["A2"].value
    assert "Это не означает, что у сайта нет ссылок." in ws["A2"].value


def test_a_malformed_dr_bucket_fails_closed_rather_than_rendering_a_gap(
    tmp_path: Path,
) -> None:
    """The renamed DR headers did not loosen the chart admission guard."""
    from linkscope.reporting.errors import ReportError

    analysis, tariffs, forecast, plan = make_contracts(3)
    analysis["dr_distribution"]["client"]["buckets"].insert(0, "not a bucket")
    with pytest.raises(ReportError, match="корзина должна быть объектом"):
        _write(tmp_path, analysis, tariffs, forecast, plan)


def test_the_dr_table_headers_are_written_once_per_subject(tmp_path: Path) -> None:
    from linkscope.reporting.contracts import DR_TABLE_HEADERS

    wb = _write(tmp_path, *make_contracts(3))
    ws = wb[SHEET_ANALYSIS]
    headers = [
        row
        for row, column, text in _sheet_strings(ws)
        if column == 2 and text == DR_TABLE_HEADERS[0]
    ]
    assert len(headers) == 4
    for row in headers:
        assert ws.row_dimensions[row].height is not None
