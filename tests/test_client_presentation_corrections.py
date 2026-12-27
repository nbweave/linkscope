# -*- coding: utf-8 -*-
"""Counterexamples from the independent review of the presentation candidate.

B1 the object column carries client and competitor domains, so identifier
localisation must never rewrite a host component.
B2 TZ 11.2 requires "код, объект и описание каждой диагностики прогона", so
every diagnostic keeps its own row.
B3 moves the budget to the remaining types, so an excluded type must
not return through the TZ 7.4/7.5 reference mix on any branch.
B4 decides that the four numbers are shown, not the noun; TZ 8.2 holds
"вероятность" back until the retrospective check.
N1 TZ 12.4 "Неблокирующие предупреждения не блокируют выдачу".
N2 forecast.schema.json sanctions an absent scenario_weights, not a malformed one.
N3 English prose joined by punctuation is still English prose.
"""

from __future__ import annotations

import textwrap
from decimal import Decimal
from typing import Any

import openpyxl
import pytest

from linkscope.reporting.delivery import (
    SCENARIO_SHARE_NOUN,
    SCENARIO_SHARE_NOUN_PLURAL,
    _scenario_weights,
)
from linkscope.reporting.errors import ReportError
from linkscope.reporting.warnings import (
    UNKNOWN_DESCRIPTION,
    _HUMAN_DESCRIPTIONS,
    english_phrase,
    russian_description,
    russian_object,
    sheet_warnings,
)
from linkscope.tariffs.models import TariffsInputError
from linkscope.tariffs.prices import EXAMPLE_NONSPAM_SHARES
from linkscope.tariffs.shares import apply_exclusions

SHEET = "Предупреждения"


def _render(diagnostics: list[dict[str, Any]]) -> Any:
    wb = openpyxl.Workbook()
    sheet_warnings(wb, diagnostics)
    return wb[SHEET]


def _rows(ws: Any) -> list[tuple[Any, Any, Any]]:
    return [
        (ws.cell(row, 1).value, ws.cell(row, 2).value, ws.cell(row, 3).value)
        for row in range(4, ws.max_row + 1)
        if ws.cell(row, 1).value or ws.cell(row, 3).value
    ]


# ---------------------------------------------------------------------------
# B1 domains must survive the object column byte-identical
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "domain",
    [
        "real-estate.example",
        "www.client-fitness.example",
        "minimum-viable.ru",
        "maximum.example.org",
        "shop.real.example",
        "optimistic-tours.co.uk",
        "very_pessimistic.example",
        "basic.example",
    ],
)
def test_domains_are_never_rewritten_in_the_object_column(domain: str) -> None:
    """Falsifier: the reviewed candidate rendered 'Scale-estate.example'."""
    assert russian_object(domain) == domain
    ws = _render([{"code": "ANOMALOUS_COMPETITOR", "subject": domain, "message": "выброс"}])
    assert ws["B4"].value == domain


def test_a_bare_identifier_is_still_localised() -> None:
    """Exact whole-value matches are the only ones translated."""
    assert russian_object("standard") == "Standard"
    assert russian_object(" scale ") == "Scale"
    assert russian_object("pessimistic") == "Пессимистичный"
    assert russian_object(None) == ""


def test_comma_joined_domain_list_is_untouched() -> None:
    subject = "real-estate.example,www.client-fitness.example"
    assert russian_object(subject) == subject


# ---------------------------------------------------------------------------
# B2 one row per diagnostic
# ---------------------------------------------------------------------------


def test_three_distinct_same_code_same_subject_diagnostics_stay_three_rows() -> None:
    """Falsifier: the reviewed candidate rendered one row and dropped two."""
    diagnostics = [
        {
            "code": "FORECAST_SCENARIO_ORDER_BROKEN",
            "subject": "standard",
            "message": "pessimistic >= realistic; first month: 12",
        },
        {
            "code": "FORECAST_SCENARIO_ORDER_BROKEN",
            "subject": "standard",
            "message": "very_pessimistic >= pessimistic; month 7: 340",
        },
        {
            "code": "FORECAST_SCENARIO_ORDER_BROKEN",
            "subject": "standard",
            "message": "optimistic < realistic; month 11: 900",
        },
    ]
    ws = _render(diagnostics)
    rows = _rows(ws)
    assert len(rows) == 3
    assert {row[0] for row in rows} == {"FORECAST_SCENARIO_ORDER_BROKEN"}
    assert {row[1] for row in rows} == {"Standard"}
    assert ws.auto_filter.ref == "A3:C6"


def test_byte_identical_duplicates_also_keep_their_rows() -> None:
    """No merging at all: TZ 11.2 asks for every diagnostic."""
    item = {"code": "TARIFF_MIX_DEVIATES", "subject": "real", "message": "состав тарифа отклонился"}
    ws = _render([dict(item), dict(item)])
    assert len(_rows(ws)) == 2


def test_input_order_is_preserved() -> None:
    ws = _render(
        [
            {"code": "MISSING_DOMAIN_AGE", "message": "возраст недоступен"},
            {"code": "ANOMALOUS_COMPETITOR", "message": "выброс"},
            {"code": "HORIZON_UNREACHABLE", "message": "горизонт недостижим"},
        ]
    )
    assert [row[0] for row in _rows(ws)] == [
        "MISSING_DOMAIN_AGE",
        "ANOMALOUS_COMPETITOR",
        "HORIZON_UNREACHABLE",
    ]


# ---------------------------------------------------------------------------
# B3 an excluded type never returns through the fallback
# ---------------------------------------------------------------------------


def test_all_zero_map_with_every_type_excluded_fails_closed() -> None:
    """Falsifier: the reviewed candidate returned the full reference mix."""
    zeros = {key: Decimal(0) for key in EXAMPLE_NONSPAM_SHARES}
    with pytest.raises(TariffsInputError) as excinfo:
        apply_exclusions(zeros, list(EXAMPLE_NONSPAM_SHARES))
    assert "excluded" in str(excinfo.value)


def test_all_zero_map_with_partial_exclusions_drops_only_the_excluded() -> None:
    zeros = {key: Decimal(0) for key in EXAMPLE_NONSPAM_SHARES}
    result = apply_exclusions(zeros, ["article", "submit"])
    assert "article" not in result
    assert "submit" not in result
    assert result and all(value > 0 for value in result.values())
    assert set(result) <= set(EXAMPLE_NONSPAM_SHARES)


def test_all_zero_map_without_exclusions_keeps_the_reference_default() -> None:
    """The working default is unchanged when nothing was excluded."""
    zeros = {key: Decimal(0) for key in EXAMPLE_NONSPAM_SHARES}
    assert apply_exclusions(zeros, []) == dict(EXAMPLE_NONSPAM_SHARES)


def test_unknown_exclusion_keys_are_inert() -> None:
    zeros = {key: Decimal(0) for key in EXAMPLE_NONSPAM_SHARES}
    assert apply_exclusions(zeros, ["not_a_type", ""]) == dict(EXAMPLE_NONSPAM_SHARES)
    live = {"crowd": Decimal("0.5"), "article": Decimal("0.5")}
    assert apply_exclusions(live, ["not_a_type"]) == live


def test_schema_aliases_are_honoured_on_the_fallback() -> None:
    """articles/submits/regional_directory are the schema spellings."""
    zeros = {key: Decimal(0) for key in EXAMPLE_NONSPAM_SHARES}
    result = apply_exclusions(zeros, ["articles", "submits", "regional_directory"])
    assert set(result) == {"crowd", "main"}


def test_positive_shares_still_win_over_the_fallback() -> None:
    live = {"crowd": Decimal("0.4"), "article": Decimal("0.6")}
    assert apply_exclusions(live, ["article"]) == {"crowd": Decimal("0.4")}


# ---------------------------------------------------------------------------
# B4 one noun, and it is not "вероятность"
# ---------------------------------------------------------------------------


def test_share_noun_is_the_tz_caveat_wording() -> None:
    assert SCENARIO_SHARE_NOUN == "доля сценария"
    assert SCENARIO_SHARE_NOUN_PLURAL == "доли сценариев"
    assert "вероятн" not in SCENARIO_SHARE_NOUN
    assert "вероятн" not in SCENARIO_SHARE_NOUN_PLURAL


# ---------------------------------------------------------------------------
# N1 an unknown code must not destroy the report
# ---------------------------------------------------------------------------


def test_unknown_code_with_english_text_degrades_instead_of_raising() -> None:
    """Falsifier: the reviewed candidate raised ReportError and lost the book."""
    ws = _render(
        [
            {
                "code": "SOME_FUTURE_CODE",
                "subject": "real-estate.example",
                "message": "not russian at all",
            }
        ]
    )
    assert _rows(ws) == [("SOME_FUTURE_CODE", "real-estate.example", UNKNOWN_DESCRIPTION)]


def test_missing_code_and_message_still_render_a_row() -> None:
    ws = _render([{"subject": "client.example"}])
    assert _rows(ws) == [("", "client.example", UNKNOWN_DESCRIPTION)]


# ---------------------------------------------------------------------------
# N2 absent versus malformed weights
# ---------------------------------------------------------------------------


def test_absent_weights_use_the_documented_defaults() -> None:
    assert _scenario_weights({}) == {
        "very_pessimistic": 0.05,
        "pessimistic": 0.20,
        "realistic": 0.55,
        "optimistic": 0.20,
    }


@pytest.mark.parametrize(
    "weights",
    [
        {"very_pessimistic": 0.05, "pessimistic": 0.2, "realistic": 0.55},
        {"very_pessimistic": True, "pessimistic": 0.2, "realistic": 0.55, "optimistic": 0.2},
        {"very_pessimistic": "0.05", "pessimistic": 0.2, "realistic": 0.55, "optimistic": 0.2},
        {"very_pessimistic": 5.0, "pessimistic": 0.2, "realistic": 0.55, "optimistic": 0.2},
        {"very_pessimistic": -0.1, "pessimistic": 0.2, "realistic": 0.55, "optimistic": 0.2},
        {
            "very_pessimistic": float("nan"),
            "pessimistic": 0.2,
            "realistic": 0.55,
            "optimistic": 0.2,
        },
        {
            "very_pessimistic": float("inf"),
            "pessimistic": 0.2,
            "realistic": 0.55,
            "optimistic": 0.2,
        },
        [0.05, 0.2, 0.55, 0.2],
    ],
)
def test_malformed_weights_fail_closed(weights: Any) -> None:
    """Falsifier: 5.0 previously rendered as '500%' beside real numbers."""
    with pytest.raises(ReportError):
        _scenario_weights({"scenario_weights": weights})


# ---------------------------------------------------------------------------
# N3 punctuation-joined English prose
# ---------------------------------------------------------------------------


def test_punctuation_joined_english_is_detected() -> None:
    """Falsifier: the reviewed detector only saw space-joined Latin runs."""
    leak = "ошибка: age-missing;excluded-from-the-mean,K_assortment-will-be-1"
    assert english_phrase(leak) is not None
    rendered = russian_description("MISSING_DOMAIN_AGE", leak)
    assert english_phrase(rendered) is None
    assert "K_assortment" not in rendered
    assert rendered == (
        "Не хватает данных о возрасте доменов; неизвестный возраст не заменён нулём. "
        "Уточните данные."
    )


@pytest.mark.parametrize(
    "text",
    [
        "unmatched English detail in diagnostic",
        "unexpected English message without translation rule",
        "arbitrary prose that cannot be matched",
        "русский текст, then english prose follows",
        "русский/english-prose-here",
    ],
)
def test_english_prose_never_reaches_the_client_sheet(text: str) -> None:
    rendered = russian_description("TARIFF_MIX_DEVIATES", text)
    assert english_phrase(rendered) is None
    # An unmatched producer detail is never echoed, in any language.
    assert text not in rendered
    assert rendered == (
        "Состав тарифа отклонился от целевых долей. "
        "Проверьте распределение ссылок по типам."
    )


def test_type_mix_diagnostic_is_specifically_translated() -> None:
    rendered = russian_description(
        "TARIFF_MIX_DEVIATES",
        "type mix left the target shares by more than 10 pp",
    )
    assert english_phrase(rendered) is None
    assert rendered == (
        "Доли типов в тарифе отличаются от целевых более чем на 10 процентных пунктов. "
        "Проверьте состав тарифа."
    )
    # The numeric evidence survives; the engineering unit "pp" does not.
    assert "10" in rendered
    assert "pp" not in rendered


def test_single_prose_word_is_detected() -> None:
    leak = "ошибка happened"
    assert english_phrase(leak) == "happened"
    rendered = russian_description("MISSING_DOMAIN_AGE", leak)
    assert english_phrase(rendered) is None
    assert "happened" not in rendered


def test_prose_words_separated_by_cyrillic_are_detected() -> None:
    leak = "ошибка age и missing"
    assert english_phrase(leak) == "age missing"
    rendered = russian_description("MISSING_DOMAIN_AGE", leak)
    assert english_phrase(rendered) is None
    assert leak not in rendered


@pytest.mark.parametrize(
    ("code", "text"),
    [
        ("NOT_MEASURED", "macro_f1: нет размеченной выборки / нет базы площадок"),
        (
            "NOT_MEASURED",
            "pbn_precision: PBN-кандидатов 0 < 30, метрика не измеряется",
        ),
        ("NOT_MEASURED", "число проиндексированных страниц недоступно, K_ассортимент = 1"),
        (
            "NOT_MEASURED",
            "page_checks не переданы. Фильтры HTTP / noindex / редирект пропущены, поля = null.",
        ),
    ],
)
def test_russian_producer_evidence_is_rewritten_not_echoed(code: str, text: str) -> None:
    """Russian is not enough: the raw detail still carries variables and ids."""
    assert english_phrase(text) is None
    rendered = russian_description(code, text)
    assert rendered != text
    assert english_phrase(rendered) is None
    for token in ("macro_f1", "pbn_precision", "page_checks", "K_ассортимент", "null"):
        assert token not in rendered


def test_identifier_localisation_still_works_inside_a_message() -> None:
    rendered = russian_description(
        "FORECAST_SCENARIO_ORDER_BROKEN",
        "starter: pessimistic >= realistic, первый месяц нарушения 12",
    )
    assert rendered == (
        'Starter: "Пессимистичный" не ниже "Реалистичный"; '
        "первый месяц нарушения - 12. Проверьте сценарии."
    )
    # The evidence survives; the raw identifiers and the operator do not.
    assert "12" in rendered
    assert "pessimistic" not in rendered
    assert ">=" not in rendered


def test_identifier_localisation_does_not_touch_hosts_in_the_object_column() -> None:
    """B1 again: the object column is where domains appear, and they stay verbatim."""
    subject = "домен real-estate.example и www.client-fitness.example исключены"
    assert russian_object(subject) == subject
    ws = _render([{"code": "ANOMALOUS_COMPETITOR", "subject": subject, "message": "выброс"}])
    assert ws["B4"].value == subject


# ---------------------------------------------------------------------------
# N4 the object column humanises identifiers without eating legitimate hosts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "subject",
    [
        # A .md or .py suffix is a legal public suffix on a real donor host.
        "example.md",
        "blog.example.md",
        "shop.py",
        "www.script.py",
        # A dotless host is still a host.
        "localhost",
        "intranet-node",
        # Decorated and mixed lists.
        "www.client-fitness.example, shop.example",
        "real-estate.example,www.client-fitness.example",
        "https://real-estate.example/path",
    ],
)
def test_legitimate_hosts_survive_the_object_column(subject: str) -> None:
    assert russian_object(subject) == subject


@pytest.mark.parametrize(
    "subject",
    [
        "linkscope/reporting/warnings.py",
        "docs/architecture.md",
        "linkscope.reporting.warnings",
        "design.schemas.analysis",
        "impl\\reporting\\warnings.py",
        "module::function",
    ],
)
def test_paths_and_qualified_identifiers_are_neutralised(subject: str) -> None:
    """A source path is engineering evidence, never customer copy."""
    rendered = russian_object(subject)
    assert rendered == "Объект предупреждения"
    assert subject not in rendered


def test_a_mixed_list_neutralises_only_the_internal_member() -> None:
    rendered = russian_object("real-estate.example, linkscope/reporting/warnings.py, standard")
    assert rendered == "real-estate.example, Объект предупреждения, Standard"


# ---------------------------------------------------------------------------
# N5 row heights are measured from the text that is actually written
# ---------------------------------------------------------------------------


def _needed_lines(text: str, width: float) -> int:
    capacity = max(1, int(width * 0.85))
    return sum(
        max(1, len(textwrap.wrap(line, width=capacity, break_on_hyphens=False)))
        for line in str(text).split("\n")
    )


@pytest.mark.parametrize(
    "diagnostic",
    [
        # The long text is the description.
        {
            "code": "HORIZON_UNREACHABLE",
            "subject": "real",
            "message": "nature cap 15 < required D 30; actual horizon 24, requested N=12",
        },
        # The long text is the object: a comma-joined competitor list.
        {
            "code": "ANOMALOUS_COMPETITOR",
            "subject": ", ".join(f"competitor-number-{i}.example" for i in range(8)),
            "message": "выброс",
        },
        # A single unbroken token far wider than its column.
        {
            "code": "ANOMALOUS_COMPETITOR",
            "subject": "a" * 140 + ".example",
            "message": "выброс",
        },
        # An unknown code degrades, and the degraded line is what gets measured.
        {"code": "SOME_FUTURE_CODE", "subject": "b" * 200, "message": "whatever"},
    ],
)
def test_row_height_covers_the_written_cells_including_long_tokens(
    diagnostic: dict[str, Any],
) -> None:
    """Falsifier: measuring the producer detail clipped the humanised copy."""
    ws = _render([diagnostic])
    widths = {"A": 38.0, "B": 34.0, "C": 110.0}
    needed = max(
        _needed_lines(ws[f"{column}4"].value or "", width)
        for column, width in widths.items()
    )
    height = ws.row_dimensions[4].height
    assert height is not None
    assert height >= needed * 16, (height, needed, ws["C4"].value)
    assert height >= 32.0
    for column in widths:
        assert ws[f"{column}4"].alignment.wrap_text is True


def test_row_height_reflects_the_rendered_copy_not_the_producer_detail() -> None:
    """A short English detail becomes a long Russian line; the row must grow."""
    ws = _render(
        [
            {
                "code": "MISSING_DOMAIN_AGE",
                "subject": "a.example",
                "message": "excluded from age mean",
            }
        ]
    )
    written = ws["C4"].value
    assert len(written) > len("excluded from age mean")
    assert ws.row_dimensions[4].height >= _needed_lines(written, 110.0) * 16


# ---------------------------------------------------------------------------
# N6 agency punctuation in every client-visible warning line
# ---------------------------------------------------------------------------


def test_client_copy_uses_agency_punctuation() -> None:
    """Straight quotes and ordinary hyphens only, per the agency copy rules."""
    samples = [
        russian_description("OTHER_SHARE_ABOVE_THRESHOLD", "other share 0.4000 > 0.20"),
        russian_description(
            "FORECAST_SCENARIO_ORDER_BROKEN",
            "starter: pessimistic >= realistic, первый месяц нарушения 12",
        ),
        russian_description("TARIFF_MIX_DEVIATES", "anything unmatched"),
        UNKNOWN_DESCRIPTION,
        *_HUMAN_DESCRIPTIONS.values(),
    ]
    for text in samples:
        for forbidden in ("«", "»", "—", "–"):
            assert forbidden not in text, (forbidden, text)


def test_unknown_russian_detail_is_normalised_to_agency_punctuation() -> None:
    rendered = russian_description(
        "SOME_FUTURE_CODE", "текст в «кавычках» и с длинным — тире"
    )
    assert rendered == 'текст в "кавычках" и с длинным - тире'
    for forbidden in ("«", "»", "—", "–"):
        assert forbidden not in rendered
