# -*- coding: utf-8 -*-
"""Table-driven tests for strict Russian warning presentation.

Verifies:
1. Exact diagnostic code preservation in column A, row order, no deduplication.
2. Byte-identical domain and comma-joined domain preservation in column B.
3. Strict English prose detection (single prose word, words separated by Cyrillic/punctuation).
4. Allowed technical tokens, formula variables, numbers, hosts, and localized labels.
5. Deterministic translations for all 26 inventoried impl diagnostic message templates,
   confirming evidence tokens (numbers, metric names, operators, domains) survive. Every DiagnosticCode needs a closed Russian client line.
6. Safe degradation for unknown codes and unmatched English details.
"""

from __future__ import annotations

from typing import Any

import openpyxl
import pytest

from linkscope.pipeline.diagnostics import DEFAULT_MESSAGES
from linkscope.pipeline.status import DiagnosticCode
from linkscope.reporting.warnings import (
    SHEET_WARNINGS,
    UNKNOWN_DESCRIPTION,
    _HUMAN_DESCRIPTIONS,
    english_phrase,
    is_russian_presentation,
    russian_description,
    russian_object,
    sheet_warnings,
)


def _render(diagnostics: list[dict[str, Any]]) -> openpyxl.worksheet.worksheet.Worksheet:
    wb = openpyxl.Workbook()
    sheet_warnings(wb, diagnostics)
    return wb[SHEET_WARNINGS]


def _rows(ws: Any) -> list[tuple[Any, Any, Any]]:
    return [
        (ws.cell(row, 1).value, ws.cell(row, 2).value, ws.cell(row, 3).value)
        for row in range(4, ws.max_row + 1)
        if ws.cell(row, 1).value or ws.cell(row, 2).value or ws.cell(row, 3).value
    ]


# ---------------------------------------------------------------------------
# Requirement 1: Diagnostic codes, ordering, duplicate rows
# ---------------------------------------------------------------------------


def test_sheet_warnings_empty_diagnostics() -> None:
    ws = _render([])
    assert ws["A4"].value == "Предупреждений нет"
    assert ws["A4"].font.italic is True


def test_sheet_warnings_preserves_input_order_and_duplicates() -> None:
    item = {"code": "TARIFF_MIX_DEVIATES", "subject": "scale", "message": "состав тарифа отклонился"}
    diagnostics = [
        {"code": "MISSING_DOMAIN_AGE", "subject": "a.example", "message": "возраст недоступен"},
        dict(item),
        dict(item),
        {"code": "HORIZON_UNREACHABLE", "subject": "b.example", "message": "горизонт недостижим"},
    ]
    ws = _render(diagnostics)
    rows = _rows(ws)
    assert len(rows) == 4
    assert [r[0] for r in rows] == [
        "MISSING_DOMAIN_AGE",
        "TARIFF_MIX_DEVIATES",
        "TARIFF_MIX_DEVIATES",
        "HORIZON_UNREACHABLE",
    ]
    assert [r[1] for r in rows] == ["a.example", "Scale", "Scale", "b.example"]


# ---------------------------------------------------------------------------
# Requirement 2: Byte-identical domain objects vs localized tariff identifiers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("subject", "expected"),
    [
        ("real-estate.example", "real-estate.example"),
        ("www.client-fitness.example", "www.client-fitness.example"),
        ("real-estate.example,www.client-fitness.example", "real-estate.example,www.client-fitness.example"),
        ("shop.real.example", "shop.real.example"),
        ("basic.example", "basic.example"),
        ("standard", "Standard"),
        (" scale ", "Scale"),
        ("growth", "Growth"),
        ("starter", "Starter"),
        ("realistic", "Реалистичный"),
        ("optimistic", "Оптимистичный"),
        ("pessimistic", "Пессимистичный"),
        ("very_pessimistic", "Очень пессимистичный"),
        (None, ""),
    ],
)
def test_russian_object_translation(subject: str | None, expected: str) -> None:
    assert russian_object(subject) == expected


# ---------------------------------------------------------------------------
# Requirement 3: Strict English prose detection & allowed technical tokens
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected_detected"),
    [
        ("ошибка happened", "happened"),
        ("ошибка age и missing", "age missing"),
        ("age-missing;excluded-from-the-mean", "age missing excluded from the mean"),
        (
            "ошибка: age-missing;excluded-from-the-mean,K_assortment-will-be-1",
            "age missing excluded from the mean will be",
        ),
        ("русский текст, then english prose follows", "then english prose follows"),
        ("русский/english-prose-here", "english prose here"),
        ("some unknown error occurred", "some unknown error occurred"),
    ],
)
def test_english_prose_detection(text: str, expected_detected: str) -> None:
    assert english_phrase(text) == expected_detected
    assert not is_russian_presentation(text)


@pytest.mark.parametrize(
    "text",
    [
        "macro_f1: нет размеченной выборки / нет базы площадок",
        "pbn_precision: PBN-кандидатов 0 < 30, метрика не измеряется",
        "число проиндексированных страниц недоступно, K_ассортимент = 1",
        "page_checks не переданы. Фильтры HTTP / noindex / редирект пропущены, поля = null.",
        "is_spam или url_from отсутствует на части строк",
        "домен real-estate.example и www.client-fitness.example исключены",
        "потолок естественности 15 <= T_max 10; разрыв не закрывается, запрошенный N=12",
        "потолок естественности 15 < требуемый D 30; фактический горизонт 24, запрошенный N=12",
        "D=0; реальная стоимость использует гео-пол 20000",
        "прирост доноров отсутствует у 2 конкурентов",
        "referring_domains отсутствует у 1 конкурентов",
        "прирост бесспамных доноров отсутствует; T использует прирост всех доноров (TZ 5.2 строка 10)",
        "конкурентов 2; INSUFFICIENT_COMPETITORS - код пайплайна, не диагностика тарифов",
        "ссылающиеся домены клиента равны 0; потолок естественности пропущен, действует гео-пол, TZ 3.6",
        "реальная стоимость 15000 повышена до гео-пола 20000",
        "совместный подъём не смог сохранить количества и суммы, TZ 7.5",
        "состав тарифа отклонился от целевых долей более чем на 10 п.п.",
        "N=2, рабочий диапазон 3..6",
        "ссылающиеся домены клиента referring_domains=1500, калибровочный максимум 1000",
        "нет классифицированных доноров; доли типов пусты (TZ 5.4)",
        "доля Прочее 0.4000 > 0.20",
        "comp1.example referring_domains=50000, медиана=1200",
        "нет domain_rating_source доноров; корзины равны нулю (OPEN O-16)",
        "возраст домена недоступен, из среднего исключён, ноль не подставлялся (TZ 3.6)",
        "нет доступного возраста конкурентов для усреднения",
        "исключён из среднего возраста",
        "K_ассортимент равен 1 в модуле 5 (TZ 3.6)",
        "исключён из среднего проиндексированных страниц",
        "покрытие coverage=0.0500 < 0.20 (classified_not_other / n)",
        "N=2, калибровка 3..6",
        "получено 7, калибровка 3..6",
        "получено 7, максимум калибровки 6; сбор всех",
    ],
)
def test_allowed_russian_presentation_with_technical_tokens(text: str) -> None:
    assert english_phrase(text) is None
    assert is_russian_presentation(text)


# ---------------------------------------------------------------------------
# Requirement 4 & 5: Complete table-driven inventory of impl diagnostic templates
# ---------------------------------------------------------------------------


INVENTORIED_TEMPLATES = [
    (
        'API_PARTIAL_DATA',
        'donor growth missing for 2 competitors',
        'Прирост доноров отсутствует у 2 конкурентов. Уточните данные.',
        ['2', 'Прирост доноров'],
    ),
    (
        'API_PARTIAL_DATA',
        'donor growth missing for 5 competitor(s)',
        'Прирост доноров отсутствует у 5 конкурентов. Уточните данные.',
        ['5', 'Прирост доноров'],
    ),
    (
        'API_PARTIAL_DATA',
        'referring_domains missing for 1 competitor(s)',
        'Домены-доноры: данные отсутствуют у 1 конкурентов. Уточните данные.',
        ['Домены-доноры', '1'],
    ),
    (
        'API_PARTIAL_DATA',
        'referring_domains_non_spam missing for 3 competitors',
        'Домены-доноры без спама: данные отсутствуют у 3 конкурентов. Уточните данные.',
        ['Домены-доноры без спама', '3'],
    ),
    (
        'NOT_AVAILABLE',
        'non-spam donor growth absent; T uses all-donor growth (TZ 5.2 row 10)',
        'Нет данных о приросте доноров без спама; использован прирост всех доноров. Учитывайте это различие при оценке плана.',
        ['приросте доноров без спама', 'прирост всех доноров'],
    ),
    (
        'API_PARTIAL_DATA',
        'competitors=2; INSUFFICIENT_COMPETITORS is a pipeline code, not a tariff diagnostic',
        'Конкурентов: 2. Уточните список для расчёта.',
        ['Конкурентов: 2'],
    ),
    (
        'BUDGET_BELOW_MINIMUM',
        'client referring domains is 0; nature cap skipped, geo floor applies, TZ 3.6',
        'Домены-доноры клиента: 0. Ограничение прироста по текущей базе не применяется; использован пороговый бюджет по региону.',
        ['Домены-доноры клиента: 0', 'пороговый бюджет'],
    ),
    (
        'HORIZON_UNREACHABLE',
        'nature cap 10.5 <= T_max 12; gap never closes, requested N=12',
        'Допустимый прирост доноров в месяц: 10,5; наибольший прирост у конкурентов: 12. Отставание не устраняется; запрошенный срок: 12 мес. Пересмотрите план.',
        ['10,5', '12', 'запрошенный срок: 12 мес.'],
    ),
    (
        'HORIZON_UNREACHABLE',
        'nature cap 15 < required D 30; actual horizon 24, requested N=12',
        'Допустимый прирост доноров в месяц: 15; для выбранного срока требуется 30. Расчётный срок: 24 мес.; запрошенный срок: 12 мес. Пересмотрите срок или план.',
        ['15', '30', '24 мес.', '12 мес.'],
    ),
    (
        'HORIZON_UNREACHABLE',
        'nature cap 15 required D 30 actual horizon 24 requested N 12',
        'Допустимый прирост доноров в месяц: 15; для выбранного срока требуется 30. Расчётный срок: 24 мес.; запрошенный срок: 12 мес. Пересмотрите срок или план.',
        ['15', '30', '24 мес.', '12 мес.'],
    ),
    (
        'BUDGET_BELOW_MINIMUM',
        'real cost 12000.50 raised to geo floor 20000',
        'Стоимость расчётного месячного объёма ссылок: 12000,5; это ниже минимального бюджета по региону 20000. Итоговые суммы тарифов показаны в таблицах в валюте тарифа.',
        ['12000,5', '20000'],
    ),
    (
        'BUDGET_BELOW_MINIMUM',
        'D=0; real uses geo floor 25000',
        'Расчётный прирост доноров: 0, поэтому бюджет по объёму ссылок не рассчитан; пороговый бюджет по региону: 25000. Итоговые суммы тарифов показаны в таблицах в валюте тарифа. Проверьте обоснование плана.',
        ['0', '25000'],
    ),
    (
        'TARIFF_MONOTONICITY_BROKEN',
        'joint lift could not keep quantities and totals, TZ 7.5',
        'Не удалось одновременно согласовать количества ссылок и бюджеты тарифов. Проверьте состав и суммы.',
        ['количества ссылок', 'бюджеты'],
    ),
    (
        'TARIFF_MIX_DEVIATES',
        'type mix left the target shares by more than 10 pp',
        'Доли типов в тарифе отличаются от целевых более чем на 10 процентных пунктов. Проверьте состав тарифа.',
        ['10 процентных пунктов'],
    ),
    (
        'INSUFFICIENT_COMPETITORS',
        'N=2, product range is 3..6',
        'Конкурентов: 2; рабочий диапазон - от 3 до 6. Проверьте список конкурентов.',
        ['Конкурентов: 2', 'от 3 до 6'],
    ),
    (
        'OUTSIDE_CALIBRATION_RANGE',
        'N=7, product range is 3..6',
        'Конкурентов: 7; рабочий диапазон - от 3 до 6. Проверьте список конкурентов.',
        ['Конкурентов: 7', 'от 3 до 6'],
    ),
    (
        'OUTSIDE_CALIBRATION_RANGE',
        'client referring_domains=1500, calibration client maximum is 1000',
        'Домены-доноры клиента: 1500; рабочий максимум: 1000. Проверьте применимость оценки.',
        ['1500', '1000'],
    ),
    (
        'NOT_AVAILABLE',
        'no classified donors; type shares empty (TZ 5.4)',
        'Доли типов недоступны: нет данных о классификации доноров. Проверьте полноту исходных данных.',
        ['Доли типов недоступны'],
    ),
    (
        'OTHER_SHARE_ABOVE_THRESHOLD',
        'other share 0.4000 > 0.20',
        'Доля категории "Прочее": 40%; порог: 20%. Проверьте доноров с неясным типом.',
        ['40%', '20%'],
    ),
    (
        'OTHER_SHARE_ABOVE_THRESHOLD',
        'other_share=0.4000 > 0.20; на MVP 1-4 порог other_share заведомо бьётся',
        'Доля категории "Прочее": 40%; порог: 20%. Проверьте доноров с неясным типом.',
        ['40%', '20%'],
    ),
    (
        'ANOMALOUS_COMPETITOR',
        'comp1.example referring_domains=50000.0 median=1200.0; comp1.example domain_rating=85.0 median=30.0',
        'comp1.example: домены-доноры 50000, медиана 1200. comp1.example: рейтинг домена 85, медиана 30. Проверьте сопоставимость сайтов. Конкуренты сохранены в расчёте среднего.',
        ['comp1.example', 'домены-доноры 50000', 'медиана 1200', 'рейтинг домена 85', 'медиана 30'],
    ),
    (
        'NOT_AVAILABLE',
        'no donor domain_rating_source; buckets are zeros (OPEN O-16)',
        'Распределение доноров по рейтингу недоступно. Уточните данные о рейтингах доноров.',
        ['рейтингах доноров'],
    ),
    (
        'MISSING_DOMAIN_AGE',
        'age missing; excluded from the mean, zero is not substituted (TZ 3.6)',
        'Домены с неизвестным возрастом исключены из среднего. Уточните их возраст; неизвестное значение не заменено нулём.',
        ['исключены из среднего', 'не заменено нулём'],
    ),
    (
        'MISSING_DOMAIN_AGE',
        'no competitor age left to average',
        'Средний возраст конкурентов недоступен. Уточните данные о возрасте.',
        ['Средний возраст конкурентов недоступен'],
    ),
    (
        'MISSING_DOMAIN_AGE',
        'excluded from age mean',
        'Домены с неизвестным возрастом исключены из среднего. Уточните их возраст; неизвестное значение не заменено нулём.',
        ['исключены из среднего'],
    ),
    (
        'MISSING_INDEXED_PAGES',
        'K_assortment will be 1 in module 5 (TZ 3.6)',
        'Число проиндексированных страниц недоступно; сравнение по их количеству не учтено. Уточните данные.',
        ['проиндексированных страниц'],
    ),
    (
        'MISSING_INDEXED_PAGES',
        'excluded from indexed-page mean',
        'Среднее число проиндексированных страниц рассчитано без доменов с неизвестным значением. Уточните данные.',
        ['проиндексированных страниц'],
    ),
    (
        'LOW_CLASSIFICATION_COVERAGE',
        'coverage=0.0500 < 0.20 (classified_not_other / n)',
        'Тип определён для 5% доноров; необходимый минимум: 20%. У остальных доноров '
        'исходные данные не содержат достаточных признаков для точного типа: например, '
        'тип страницы не передан или ссылка стоит вне основного текста страницы. '
        'Отсутствие признака само по себе не говорит, что такого типа ссылок там нет. '
        'Посмотрите таких доноров вручную, чтобы определить их тип.',
        ['5%', '20%'],
    ),
    (
        'INSUFFICIENT_COMPETITORS',
        'N=2, calibration is 3..6',
        'Конкурентов: 2; рабочий диапазон - от 3 до 6. Проверьте список конкурентов.',
        ['Конкурентов: 2', 'от 3 до 6'],
    ),
    (
        'OUTSIDE_CALIBRATION_RANGE',
        'got 7, calibration is 3..6',
        'Конкурентов: 7; рабочий диапазон - от 3 до 6. Проверьте список конкурентов.',
        ['Конкурентов: 7', 'от 3 до 6'],
    ),
    (
        'OUTSIDE_CALIBRATION_RANGE',
        'got 7, calibration max is 6; collecting all',
        'Конкурентов: 7; рабочий максимум: 6. В сборе сохранены все конкуренты. Проверьте применимость оценки.',
        ['Конкурентов: 7', 'рабочий максимум: 6'],
    ),
]


@pytest.mark.parametrize(
    ("code", "message", "expected_translation", "evidence_tokens"),
    INVENTORIED_TEMPLATES,
)
def test_inventoried_templates_translate_and_preserve_evidence(
    code: str,
    message: str,
    expected_translation: str,
    evidence_tokens: list[str],
) -> None:
    rendered = russian_description(code, message)
    assert rendered == expected_translation
    assert english_phrase(rendered) is None
    assert is_russian_presentation(rendered)
    for token in evidence_tokens:
        assert token in rendered, f"Token {token!r} missing from {rendered!r}"


# ---------------------------------------------------------------------------
# Requirement 6 & 7: Unknown codes and unmatched details degradation
# ---------------------------------------------------------------------------


def test_unknown_code_fallback() -> None:
    assert russian_description("UNKNOWN_FUTURE_CODE", "completely unknown") == UNKNOWN_DESCRIPTION
    assert russian_description("UNKNOWN_FUTURE_CODE", None) == UNKNOWN_DESCRIPTION
    assert russian_description(None, None) == UNKNOWN_DESCRIPTION


def test_known_code_with_unmatched_english_detail_falls_back_to_client_copy() -> None:
    """Every producing code has closed client copy; none degrades to UNKNOWN_DESCRIPTION."""
    for code in DEFAULT_MESSAGES:
        res = russian_description(code.value, "unmatched future English diagnostic detail")
        assert res == _HUMAN_DESCRIPTIONS[code]
        assert res != UNKNOWN_DESCRIPTION
        assert english_phrase(res) is None
        assert is_russian_presentation(res)
        # The machine-readable default is engineering evidence, not client copy.
        assert res != DEFAULT_MESSAGES[code]


def test_every_diagnostic_code_has_closed_client_copy() -> None:
    """No producing code may fall through to the neutral unknown line."""
    for code in DiagnosticCode:
        assert code in _HUMAN_DESCRIPTIONS, code
        assert russian_description(code.value, None) == _HUMAN_DESCRIPTIONS[code]


@pytest.mark.parametrize(
    ("code", "message", "forbidden"),
    [
        (
            "LOW_CLASSIFICATION_COVERAGE",
            "coverage=0.0500 < 0.20 (classified_not_other / n)",
            ("coverage", "classified_not_other", "/ n"),
        ),
        (
            "OTHER_SHARE_ABOVE_THRESHOLD",
            "other share 0.4000 > 0.20",
            ("other share",),
        ),
        (
            "OTHER_SHARE_ABOVE_THRESHOLD",
            "other_share=0.4000 > 0.20; на MVP 1-4 порог other_share заведомо бьётся",
            ("other_share", "other share", "MVP"),
        ),
        (
            "HORIZON_UNREACHABLE",
            "nature cap 15 < required D 30; actual horizon 24, requested N=12",
            ("nature cap", "required D", "N=", "T_max"),
        ),
        (
            "MISSING_INDEXED_PAGES",
            "K_assortment will be 1 in module 5 (TZ 3.6)",
            ("K_assortment", "K_ассортимент", "TZ 3.6"),
        ),
        (
            "NOT_AVAILABLE",
            "no classified donors; type shares empty (TZ 5.4)",
            ("TZ 5.4", "TZ"),
        ),
        (
            "NOT_MEASURED",
            "macro_f1: нет размеченной выборки / нет базы площадок",
            ("macro_f1"),
        ),
    ],
)
def test_client_copy_never_exposes_formula_or_schema_identifiers(
    code: str, message: str, forbidden: tuple[str, ...]
) -> None:
    """Numeric evidence survives; the variable and decision identifiers do not."""
    rendered = russian_description(code, message)
    for token in forbidden:
        assert token not in rendered, (token, rendered)
    assert english_phrase(rendered) is None
    assert is_russian_presentation(rendered)


@pytest.mark.parametrize(
    ("code", "message", "expected_numbers"),
    [
        (
            "FORECAST_POTENTIAL_ONLY",
            "максимальное отношение достижимого трафика к текущему 25,4 "
            "превышает порог 10 (на нулевой месяц 3,5)",
            ("25,4", "10", "3,5"),
        ),
        (
            "HORIZON_UNREACHABLE",
            "nature cap 3.5 < required D 7.25; actual horizon 24.5, requested N=12",
            ("3,5", "7,25", "24,5", "12"),
        ),
        (
            "BUDGET_BELOW_MINIMUM",
            "real cost 12000.50 raised to geo floor 20000",
            ("12000,5", "20000"),
        ),
        (
            "OTHER_SHARE_ABOVE_THRESHOLD",
            "other_share=0,2010 > 0,20; на MVP 1-4 порог other_share заведомо бьётся",
            ("20,1%", "20%"),
        ),
        (
            "OTHER_SHARE_ABOVE_THRESHOLD",
            "other_share=1.0000 > 0.20; на MVP 1-4 порог other_share заведомо бьётся",
            ("100%", "20%"),
        ),
    ],
)
def test_fractional_numeric_evidence_survives_either_decimal_separator(
    code: str, message: str, expected_numbers: tuple[str, ...]
) -> None:
    """Producers print a dot or a comma; both must reach the closed template.

    Falsifier: a dot-only capture silently dropped every fractional forecast
    figure and degraded the row to the generic sentence.
    """
    rendered = russian_description(code, message)
    assert rendered != _HUMAN_DESCRIPTIONS[DiagnosticCode(code)]
    for number in expected_numbers:
        assert number in rendered, (number, rendered)
    assert english_phrase(rendered) is None


@pytest.mark.parametrize(
    ("code", "message", "expected_number"),
    [
        (
            "API_PARTIAL_DATA",
            "competitors=2; INSUFFICIENT_COMPETITORS is a pipeline code, "
            "not a tariff diagnostic",
            "2",
        ),
        (
            "BUDGET_BELOW_MINIMUM",
            "client referring domains is 0; nature cap skipped, geo floor applies, TZ 3.6",
            "0",
        ),
    ],
)
def test_evidence_survives_under_the_code_its_producer_actually_raises(
    code: str, message: str, expected_number: str
) -> None:
    """Falsifier: both rules were wired only to codes no producer emits them with."""
    rendered = russian_description(code, message)
    assert rendered != _HUMAN_DESCRIPTIONS[DiagnosticCode(code)]
    assert expected_number in rendered
    assert "INSUFFICIENT_COMPETITORS" not in rendered
    assert "TZ 3.6" not in rendered
    assert english_phrase(rendered) is None


_CLASSIFIER_OTHER_SHARE_COPY = (
    'Доля категории "Прочее": 40%; порог: 20%. Проверьте доноров с неясным типом.'
)


def _classifier_other_share_detail() -> str:
    """Return the live classifier OTHER_SHARE_ABOVE_THRESHOLD producer string."""
    from linkscope.modules.classify import classify

    def donor(**overrides: object) -> dict[str, Any]:
        row: dict[str, Any] = {
            "url_from": "https://unknown-donor.example/page",
            "root_name_source": "unknown-donor.example",
            "is_content": False,
            "link_type": "text",
            "is_dofollow": True,
            "is_spam": False,
            "is_lost": False,
            "domain_rating_source": 20,
        }
        row.update(overrides)
        return row

    document = classify(
        [
            donor(url_from="https://www.linkedin.com/in/a", root_name_source="linkedin.com"),
            donor(url_from="https://www.facebook.com/a", root_name_source="facebook.com"),
            donor(url_from="https://www.instagram.com/a", root_name_source="instagram.com"),
            donor(url_from="https://u1.example/x", root_name_source="u1.example"),
            donor(url_from="https://u2.example/x", root_name_source="u2.example"),
        ],
        subject_domain="client.example",
        run_id="test-run",
        produced_at="2026-08-17T12:00:00Z",
    )
    matches = [
        item["detail"]
        for item in document["diagnostics"]
        if item["code"] == DiagnosticCode.OTHER_SHARE_ABOVE_THRESHOLD.value
    ]
    assert matches == [
        "other_share=0.4000 > 0.20; на MVP 1-4 порог other_share заведомо бьётся"
    ]
    return matches[0]


def test_classifier_other_share_producer_keeps_percent_evidence() -> None:
    """The live classifier dialect must keep 40%/20% and hide field/decision ids."""
    message = _classifier_other_share_detail()
    rendered = russian_description("OTHER_SHARE_ABOVE_THRESHOLD", message)
    assert rendered == _CLASSIFIER_OTHER_SHARE_COPY
    assert rendered != _HUMAN_DESCRIPTIONS[DiagnosticCode.OTHER_SHARE_ABOVE_THRESHOLD]
    for leaked in ("other_share", "MVP", "1-4"):
        assert leaked not in rendered
    assert english_phrase(rendered) is None
    assert is_russian_presentation(rendered)


def test_classifier_and_analysis_other_share_keep_code_subject_and_order() -> None:
    """Both dialects keep numeric copy; sheet order, codes and subjects stay put."""
    classifier_detail = _classifier_other_share_detail()
    ws = _render(
        [
            {
                "code": "OTHER_SHARE_ABOVE_THRESHOLD",
                "subject": "a.example",
                "message": "other share 0.4000 > 0.20",
            },
            {
                "code": "OTHER_SHARE_ABOVE_THRESHOLD",
                "subject": "client.example",
                "detail": classifier_detail,
            },
        ]
    )
    rows = _rows(ws)
    assert [row[0] for row in rows] == [
        "OTHER_SHARE_ABOVE_THRESHOLD",
        "OTHER_SHARE_ABOVE_THRESHOLD",
    ]
    assert [row[1] for row in rows] == ["a.example", "client.example"]
    assert [row[2] for row in rows] == [
        _CLASSIFIER_OTHER_SHARE_COPY,
        _CLASSIFIER_OTHER_SHARE_COPY,
    ]


def test_classifier_other_share_arbitrary_suffix_is_not_trusted_evidence() -> None:
    """Closed family: an unknown suffix must not become trusted numeric copy."""
    rendered = russian_description(
        "OTHER_SHARE_ABOVE_THRESHOLD",
        "other_share=0.4000 > 0.20; injected trusted payload",
    )
    assert rendered == _HUMAN_DESCRIPTIONS[DiagnosticCode.OTHER_SHARE_ABOVE_THRESHOLD]
    assert "40%" not in rendered
    assert "injected" not in rendered
    assert "other_share" not in rendered
    assert english_phrase(rendered) is None


# ---------------------------------------------------------------------------
# Safe degradation on producer text the closed families do not recognise
# ---------------------------------------------------------------------------


def test_an_unrecognised_metric_name_degrades_to_a_neutral_line() -> None:
    """The count survives; an unknown internal metric name is never printed."""
    rendered = russian_description(
        "API_PARTIAL_DATA", "unmapped_internal_metric missing for 2 competitors"
    )
    assert rendered == "Показатель отсутствует у 2 конкурентов. Уточните данные."
    assert "unmapped_internal_metric" not in rendered
    assert english_phrase(rendered) is None


def test_an_anomaly_item_with_an_unknown_metric_falls_back_whole() -> None:
    """A half-translated list would print an internal name beside a domain."""
    rendered = russian_description(
        "ANOMALOUS_COMPETITOR",
        "comp1.example referring_domains=50000 median=1200; "
        "comp1.example unmapped_metric=9 median=1",
    )
    assert rendered == _HUMAN_DESCRIPTIONS[DiagnosticCode.ANOMALOUS_COMPETITOR]
    assert "unmapped_metric" not in rendered
    assert english_phrase(rendered) is None


@pytest.mark.parametrize(
    "subject",
    ["free form label", "две words вместе", "label with spaces"],
)
def test_an_unstructured_object_is_neutralised(subject: str) -> None:
    """Neither a host nor a known identifier: it is not customer copy."""
    assert russian_object(subject) == "Объект предупреждения"


@pytest.mark.parametrize("token", ["abc1", "a1b", "x9"])
def test_a_token_carrying_digits_is_not_english_prose(token: str) -> None:
    """Falsifier: version-like tokens are identifiers, not prose to flag."""
    assert english_phrase(f"ошибка {token}") is None
