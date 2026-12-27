"""Client-visible rendering of run-level warnings and limitations.

Modules raise diagnostics whose ``message`` is machine-readable engineering
evidence. That evidence stays untouched in run.json and stage documents; only
the presentation on the warnings sheet is localized. Non-blocking warnings
never fail the workbook: unrenderable descriptions degrade to a neutral line.
"""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Any, Callable, Mapping, Sequence

from openpyxl.utils import get_column_letter
from openpyxl.workbook import Workbook
from openpyxl.worksheet.worksheet import Worksheet

from linkscope.pipeline.status import DiagnosticCode
from linkscope.reporting.styles import FILL_HDR, FILL_LBL, cell, wrapped_height

SHEET_WARNINGS = "Предупреждения"

_WARN_COL_WIDTHS: Mapping[str, float] = {"A": 38.0, "B": 34.0, "C": 110.0}

# The code remains in column A. Neither a file path nor an inferred cause is
# suitable customer copy when the meaning of a diagnostic is unknown.
UNKNOWN_DESCRIPTION = "Описание предупреждения недоступно. Уточните его смысл по коду."

_CYRILLIC = re.compile("[А-Яа-яЁё]")
_LATIN_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
# A dotted name ending in a letters-only suffix is a host or a URL, never
# prose: "real-estate.example", "www.storefront.example".
_HOST_LIKE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-]*\.[A-Za-z]{2,}")
# Preserve the detector contract. These tokens are not an allowlist for the
# customer description column, which is rendered by closed rule families.
_ALLOWED_TECHNICAL_TOKENS: frozenset[str] = frozenset(
    {
        "api",
        "classified_not_other",
        "coverage",
        "domain_age_years",
        "domain_rating",
        "domain_rating_source",
        "dr",
        "f1",
        "http",
        "https",
        "indexed_pages",
        "inf",
        "is_spam",
        "macro_f1",
        "median",
        "mvp",
        "nan",
        "noindex",
        "null",
        "o16",
        "open",
        "other_share",
        "page_checks",
        "pbn",
        "pbn_precision",
        "pp",
        "rd",
        "referring_domains",
        "referring_domains_non_spam",
        "tz",
        "url",
        "url_from",
    }
)


def _client_labels() -> tuple[dict[str, str], dict[str, str]]:
    """Approved labels, resolved at use time without an import cycle."""
    from linkscope.reporting.contracts import SCENARIO_LABELS, TARIFF_LABELS

    return TARIFF_LABELS, SCENARIO_LABELS


def _all_labels() -> dict[str, str]:
    tariff_labels, scenario_labels = _client_labels()
    return {**scenario_labels, **tariff_labels}


def _is_prose_word(token: str) -> bool:
    """Return True if token is an English prose word, False if an identifier or variable."""
    if "_" in token:
        return False
    if token.isupper():
        return False
    if len(token) == 1:
        return False
    if any(c.isdigit() for c in token):
        return False
    if token.lower() in _ALLOWED_TECHNICAL_TOKENS:
        return False
    tariff_labels, _ = _client_labels()
    if token in tariff_labels.values():
        return False
    return token.isalpha()


def english_phrase(text: str) -> str | None:
    """Detect even isolated English prose while preserving host/token rules."""
    cleaned = _HOST_LIKE.sub(" ", text)
    prose_words = [token for token in _LATIN_TOKEN.findall(cleaned) if _is_prose_word(token)]
    if prose_words:
        return " ".join(prose_words)
    return None


def is_russian_presentation(text: str) -> bool:
    """Compatibility detector; closed formatters own the customer-copy policy."""
    return bool(_CYRILLIC.search(text)) and english_phrase(text) is None


_HUMAN_DESCRIPTIONS: Mapping[DiagnosticCode, str] = {
    DiagnosticCode.FORECAST_HIGH_POTENTIAL: (
        "В одном из расчётных месяцев отношение промежуточной оценки достижимого "
        "трафика к текущему превышает настроенный порог предупреждения. "
        "Помесячные сценарии показаны; проверьте применимость исходных данных "
        "и учитывайте неопределённость прогноза."
    ),
    DiagnosticCode.FORECAST_POTENTIAL_ONLY: (
        "Показан только расчётный потенциал, без помесячного прогноза. "
        "Учитывайте это ограничение при выборе плана."
    ),
    DiagnosticCode.FORECAST_SCENARIO_ORDER_BROKEN: (
        "Порядок прогнозных сценариев нарушен. Проверьте сценарии."
    ),
    DiagnosticCode.TARIFF_MONOTONICITY_BROKEN: (
        "Порядок количества ссылок между тарифами нарушен. Проверьте состав тарифов."
    ),
    DiagnosticCode.NOT_MEASURED: (
        "Показатель не измерен: данных для оценки недостаточно. Уточните данные."
    ),
    DiagnosticCode.TARIFF_MIX_DEVIATES: (
        "Состав тарифа отклонился от целевых долей. Проверьте распределение ссылок по типам."
    ),
    DiagnosticCode.INSUFFICIENT_COMPETITORS: (
        "Конкурентов недостаточно для обычного расчёта. Уточните список конкурентов."
    ),
    DiagnosticCode.ANOMALOUS_COMPETITOR: (
        "Показатели отмеченных конкурентов сильно отличаются от остальных. "
        "Проверьте сопоставимость сайтов."
    ),
    DiagnosticCode.NOT_AVAILABLE: (
        "Данные недоступны. Уточните исходные данные для этого показателя."
    ),
    DiagnosticCode.MISSING_DOMAIN_AGE: (
        "Не хватает данных о возрасте доменов; неизвестный возраст не заменён нулём. "
        "Уточните данные."
    ),
    DiagnosticCode.MISSING_INDEXED_PAGES: (
        "Не хватает данных о проиндексированных страницах. Уточните их количество."
    ),
    DiagnosticCode.LOW_CLASSIFICATION_COVERAGE: (
        "Тип определён для недостаточной части доноров. Проверьте доноров с неясным типом."
    ),
    DiagnosticCode.OTHER_SHARE_ABOVE_THRESHOLD: (
        "Слишком большая доля доноров отнесена к прочим. Проверьте доноров с неясным типом."
    ),
    DiagnosticCode.OUTSIDE_CALIBRATION_RANGE: (
        "Исходные данные выходят за рабочий диапазон расчёта. Проверьте применимость оценки."
    ),
    DiagnosticCode.API_PARTIAL_DATA: (
        "Часть исходных данных не получена. Уточните недостающие сведения."
    ),
    DiagnosticCode.HORIZON_UNREACHABLE: (
        "При текущем плане не удаётся устранить отставание в выбранный срок. "
        "Пересмотрите срок или план."
    ),
    DiagnosticCode.RETENTION_CAP_APPLIED: (
        "Расчётная цель по донорам для удержания снижена до потолка естественности "
        "по текущему числу доноров клиента. Положительного отставания нет."
    ),
    DiagnosticCode.BUDGET_BELOW_MINIMUM: (
        "Расчётный бюджет ниже установленного минимума. Сравните расчёт с минимальным бюджетом."
    ),
    DiagnosticCode.ANCHOR_MIX_ADJUSTED: (
        "Состав текстов ссылок изменён с учётом ограничений. Проверьте итоговый план."
    ),
    DiagnosticCode.NARRATIVE_UNAVAILABLE: (
        "Запрошенный текстовый комментарий недоступен. Показан обычный расчётный текст."
    ),
    DiagnosticCode.NARRATIVE_VALIDATION_FAILED: (
        "Текстовый комментарий не прошёл проверку фактов. Показан обычный расчётный текст."
    ),
    DiagnosticCode.NARRATIVE_STALE: (
        "Текстовый комментарий относится к другому запуску. Показан обычный расчётный текст."
    ),
}

_HUMAN_OBJECTS: Mapping[str, str] = {
    "baseline": "Прогноз без закупки ссылок",
    "client": "Клиентский сайт",
    "competitors": "Конкуренты",
    "forecast": "Прогноз",
    "tariffs": "Тарифы",
    "analysis": "Анализ",
    "plan": "План ссылок",
    "backlinks": "Обратные ссылки",
    "referring_domains": "Домены-доноры",
    "referring_domains_non_spam": "Домены-доноры без спама",
    "domain_age_years": "Возраст домена",
    "indexed_pages": "Проиндексированные страницы",
    "domain_rating": "Рейтинг домена",
    "domain_rating_source": "Рейтинг домена-донора",
    "url_rating": "Рейтинг страницы",
    "url_traffic": "Переходы из поиска в месяц",
    "keywords": "Поисковые запросы",
    "dr_distribution": "Распределение рейтингов доноров",
    "macro_f1": "Качество определения типов",
    "pbn_precision": "Точность распознавания сетей сайтов",
    "coverage": "Полнота определения типов",
    "is_spam": "Оценка спама",
    "page_checks": "Проверка страниц",
}

# Unknown Russian prose can remain, but not raw paths, formulas, decision ids
# or implementation vocabulary. Known codes always use the closed copy above.
_PLAIN_RUSSIAN = re.compile(r'[А-Яа-яЁё0-9\s.,;:!?"«»—–()\-]+')
_INTERNAL_RUSSIAN = re.compile(
    r"\b(?:[А-ЯЁ]{1,3}-?\d|ТЗ\b|МВП\b|класс|функци|модул|параметр|коэффициент|формул)",
    re.IGNORECASE,
)
_DOTLESS_HOST = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")
_QUALIFIED_SOURCE = re.compile(
    r"(?:linkscope|impl|design|schema|tests|tools|quality)\.[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+"
)
_WEB_ADDRESS = re.compile(r"https?://[A-Za-z0-9][A-Za-z0-9.\-]*(?::\d+)?(?:/\S*)?")


def _plain_russian(text: str) -> bool:
    return (
        bool(_CYRILLIC.search(text))
        and _PLAIN_RUSSIAN.fullmatch(text) is not None
        and _INTERNAL_RUSSIAN.search(text) is None
    )


def _human_object_part(text: str) -> str:
    key = text.strip()
    label = _all_labels().get(key) or _HUMAN_OBJECTS.get(key)
    if label is not None:
        return label
    if not key or _plain_russian(key):
        return text
    if _WEB_ADDRESS.fullmatch(key):
        return text
    # A suffix cannot distinguish a source file from a .md or .py host.
    # Paths, qualified implementation names and identifiers have structure.
    if any(separator in key for separator in ("/", "\\", "::")):
        return "Объект предупреждения"
    if _QUALIFIED_SOURCE.fullmatch(key):
        return "Объект предупреждения"
    if _HOST_LIKE.search(key) or _DOTLESS_HOST.fullmatch(key):
        return text
    return "Объект предупреждения"


def russian_object(subject: Any) -> str:
    """Translate objects without changing the order or spelling of domain lists."""
    if subject is None:
        return ""
    parts = re.split(r"(,\s*)", str(subject))
    return "".join(
        part if index % 2 else _human_object_part(part)
        for index, part in enumerate(parts)
    )


# Numeric captures are deliberately closed; arbitrary producer prose is never
# copied. Decimal formatting preserves the evidence without binary tails, and
# client copy shows two decimals unless that would hide a nonzero value or make
# two different values of one sentence look equal (a cap of 1.5 against a pace
# of 1.504 must not read "1,5 against 1,5"); then precision grows as needed.
# Producers are not uniform: English details print a dot, while the Russian
# forecast details already print a decimal comma. Accept both, or the numeric
# evidence of a fractional value would silently fall back to generic copy.
_NUMBER = r"[0-9]+(?:[.,][0-9]+)?(?:[eE][+-]?[0-9]{1,2})?"
_Rule = tuple[re.Pattern[str], Callable[[re.Match[str]], str]]
_DISPLAY_PLACES = 2


def _exact_number(text: str, *, percent: bool) -> Decimal:
    normalised = text.replace(",", ".")
    with localcontext() as context:
        context.prec = max(28, len(normalised) + 4)
        return Decimal(normalised) * (100 if percent else 1)


def _render_number(value: Decimal, places: int | None) -> str:
    with localcontext() as context:
        context.prec = max(28, len(str(value)) + 4)
        if places is not None:
            value = value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
        rendered = format(value, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered.replace(".", ",")


def _faithful(values: Sequence[Decimal], rendered: Sequence[str]) -> bool:
    for index, value in enumerate(values):
        if value != 0 and rendered[index] == "0":
            return False
        for other in range(index + 1, len(values)):
            if value != values[other] and rendered[index] == rendered[other]:
                return False
    return True


def _numbers(*texts: str, percent: bool = False) -> list[str]:
    """Render numbers that appear in one sentence at a shared human precision."""
    values = [_exact_number(text, percent=percent) for text in texts]
    finest = max((max(0, -int(value.as_tuple().exponent)) for value in values), default=0)
    for places in range(_DISPLAY_PLACES, max(finest, _DISPLAY_PLACES) + 1):
        rendered = [_render_number(value, places) for value in values]
        if _faithful(values, rendered):
            return rendered
    return [_render_number(value, None) for value in values]


def _number(text: str, *, percent: bool = False) -> str:
    return _numbers(text, percent=percent)[0]


def _rule(pattern: str, formatter: Callable[[re.Match[str]], str]) -> _Rule:
    return re.compile(pattern, re.IGNORECASE), formatter


def _format_rule_family(rules: Sequence[_Rule], text: str) -> str | None:
    for pattern, formatter in rules:
        match = pattern.fullmatch(text)
        if match:
            return formatter(match)
    return None


def _missing_metric(match: re.Match[str]) -> str:
    label = _HUMAN_OBJECTS.get(match[1])
    if label is None:
        return f"Показатель отсутствует у {match[2]} конкурентов. Уточните данные."
    return f"{label}: данные отсутствуют у {match[2]} конкурентов. Уточните данные."


_GROWTH_RULES = (
    _rule(
        r"donor growth missing for (\d+)\s+competitor(?:\(s\)|s)?",
        lambda m: f"Прирост доноров отсутствует у {m[1]} конкурентов. Уточните данные.",
    ),
    _rule(r"([A-Za-z0-9_]+)\s+missing for (\d+)\s+competitor(?:\(s\)|s)?", _missing_metric),
    _rule(
        r"non-spam donor growth absent;\s*T uses all-donor growth(?:\s*\([^)]+\))?",
        lambda _: (
            "Нет данных о приросте доноров без спама; использован прирост всех доноров. "
            "Учитывайте это различие при оценке плана."
        ),
    ),
)

_COMPETITOR_PIPELINE_RULE = _rule(
    r"competitors=(\d+);\s*INSUFFICIENT_COMPETITORS is a pipeline code,\s*not a tariff diagnostic",
    lambda m: f"Конкурентов: {m[1]}. Уточните список для расчёта.",
)

_ZERO_CLIENT_DONORS_RULE = _rule(
    r"client referring domains is 0;\s*nature cap skipped,\s*(?:geo )?floor applies(?:,\s*[^;]+)?",
    lambda _: (
        "Домены-доноры клиента: 0. Ограничение прироста по текущей базе не применяется; "
        "использован пороговый бюджет по региону."
    ),
)

_MISSING_RULES: Mapping[DiagnosticCode, Sequence[_Rule]] = {
    DiagnosticCode.NOT_AVAILABLE: (
        *_GROWTH_RULES,
        _rule(
            r"no classified donors;\s*type shares empty(?:\s*\([^)]+\))?",
            lambda _: (
                "Доли типов недоступны: нет данных о классификации доноров. "
                "Проверьте полноту исходных данных."
            ),
        ),
        _rule(
            r"no donor domain_rating_source;\s*buckets are zeros(?:\s*\([^)]+\))?",
            lambda _: (
                "Распределение доноров по рейтингу недоступно. "
                "Уточните данные о рейтингах доноров."
            ),
        ),
    ),
    DiagnosticCode.NOT_MEASURED: (
        _rule(
            r"macro_f1: нет размеченной выборки.*",
            lambda _: (
                "Качество определения типов не измерено: нет проверенных примеров. "
                "Подготовьте примеры с подтверждёнными типами."
            ),
        ),
        _rule(
            r"pbn_precision: PBN-кандидатов (\d+) < (\d+), метрика не измеряется.*",
            lambda m: (
                f"Точность распознавания сетей сайтов не измерена: кандидатов {m[1]}, "
                f"для оценки требуется не менее {m[2]}. Не считайте точность подтверждённой."
            ),
        ),
        _rule(
            r"pbn_precision: доноров нет, измерять не на чем \(кандидатов (\d+) < (\d+).*",
            lambda m: (
                f"Точность распознавания сетей сайтов не измерена: доноров нет, кандидатов {m[1]}, "
                f"для оценки требуется не менее {m[2]}. Не считайте точность подтверждённой."
            ),
        ),
        _rule(
            r"pbn_precision: PBN-кандидатов (\d+) >= (\d+), метрика по-прежнему не измерена.*",
            lambda m: (
                f"Точность распознавания сетей сайтов не измерена: кандидатов {m[1]}, "
                f"минимальное число для оценки - {m[2]}. "
                "Число кандидатов само по себе не подтверждает точность."
            ),
        ),
    ),
    DiagnosticCode.API_PARTIAL_DATA: (
        *_GROWTH_RULES,
        _COMPETITOR_PIPELINE_RULE,
        _rule(
            r"is_spam или url_from отсутствует.*",
            lambda _: (
                "Для части ссылок нет адреса источника или оценки спама. "
                "Уточните данные; отсутствие оценки не означает отсутствие спама."
            ),
        ),
        _rule(
            r"is_spam не пришёл из Ahrefs.*",
            lambda _: (
                "Для части доноров нет оценки спама. Отсутствие оценки не подтверждает, "
                "что донор не является спамным. Уточните данные."
            ),
        ),
        _rule(
            r"page_checks не переданы.*",
            lambda _: (
                "Страницы не проверены на доступность и пригодность для ссылок. "
                "Проверьте страницы перед использованием плана."
            ),
        ),
    ),
    DiagnosticCode.MISSING_DOMAIN_AGE: (
        _rule(
            r"(?:возраст клиента недоступен, K_возраст.*|client domain age unavailable.*)",
            lambda _: (
                "Возраст клиентского домена неизвестен; сравнение по возрасту не учтено. "
                "Уточните возраст, не заменяя неизвестное значение нулём."
            ),
        ),
        _rule(
            r"(?:нет пригодного среднего возраста конкурентов.*|no usable competitor average age.*)",
            lambda _: (
                "Средний возраст конкурентов недоступен; сравнение по возрасту не учтено. "
                "Уточните данные о возрасте."
            ),
        ),
        _rule(
            r"no competitor age left to average",
            lambda _: "Средний возраст конкурентов недоступен. Уточните данные о возрасте.",
        ),
        _rule(
            r"(?:age missing;\s*excluded from the mean,\s*zero is not substituted(?:\s*\([^)]+\))?"
            r"|excluded from age mean|.*excluded from average.*|.*исключён из среднего.*)",
            lambda _: (
                "Домены с неизвестным возрастом исключены из среднего. "
                "Уточните их возраст; неизвестное значение не заменено нулём."
            ),
        ),
    ),
    DiagnosticCode.MISSING_INDEXED_PAGES: (
        _rule(
            r"excluded from indexed-page mean",
            lambda _: (
                "Среднее число проиндексированных страниц рассчитано без доменов "
                "с неизвестным значением. Уточните данные."
            ),
        ),
        _rule(
            r"(?:K_assortment will be 1.*|indexed page count unavailable.*|.*K_ассортимент = 1.*)",
            lambda _: (
                "Число проиндексированных страниц недоступно; сравнение по их количеству "
                "не учтено. Уточните данные."
            ),
        ),
    ),
}

_RANGE_RULES = (
    _rule(
        r"(?:N=|got\s+)(\d+),\s*(?:product range is|calibration is)\s*(\d+)\.\.(\d+)",
        lambda m: (
            f"Конкурентов: {m[1]}; рабочий диапазон - от {m[2]} до {m[3]}. "
            "Проверьте список конкурентов."
        ),
    ),
    _rule(
        r"got\s+(\d+),\s*calibration max is\s*(\d+);\s*collecting all",
        lambda m: (
            f"Конкурентов: {m[1]}; рабочий максимум: {m[2]}. "
            "В сборе сохранены все конкуренты. Проверьте применимость оценки."
        ),
    ),
    _COMPETITOR_PIPELINE_RULE,
)


def _limited_horizon(match: re.Match[str]) -> str:
    cap, required = _numbers(match[1], match[2])
    horizon, requested = _numbers(match[3], match[4])
    return (
        f"Допустимый прирост доноров в месяц: {cap}; "
        f"для выбранного срока требуется {required}. "
        f"Расчётный срок: {horizon} мес.; запрошенный срок: {requested} мес. "
        "Пересмотрите срок или план."
    )


def _unreachable_horizon(match: re.Match[str]) -> str:
    cap, pace = _numbers(match[1], match[2])
    return (
        f"Допустимый прирост доноров в месяц: {cap}; "
        f"наибольший прирост у конкурентов: {pace}. "
        f"Отставание не устраняется; запрошенный срок: {match[3]} мес. Пересмотрите план."
    )


def _other_share_detail(match: re.Match[str]) -> str:
    share, threshold = _numbers(match[1], match[2], percent=True)
    return (
        f'Доля категории "Прочее": {share}%; '
        f"порог: {threshold}%. Проверьте доноров с неясным типом."
    )


def _budget_raised(match: re.Match[str]) -> str:
    cost, floor = _numbers(match[1], match[2])
    return (
        f"Стоимость расчётного месячного объёма ссылок: {cost}; это ниже минимального "
        f"бюджета по региону {floor}. Итоговые суммы тарифов показаны в таблицах "
        "в валюте тарифа."
    )


def _low_coverage(match: re.Match[str]) -> str:
    covered, minimum = _numbers(match[1], match[2], percent=True)
    return (
        f"Тип определён для {covered}% доноров; "
        f"необходимый минимум: {minimum}%. "
        "У остальных доноров исходные данные не содержат достаточных признаков "
        "для точного типа: например, тип страницы не передан или ссылка стоит "
        "вне основного текста страницы. Отсутствие признака само по себе не "
        "говорит, что такого типа ссылок там нет. Посмотрите таких доноров "
        "вручную, чтобы определить их тип."
    )


def _potential_only(match: re.Match[str]) -> str:
    ratio, threshold, month_zero = _numbers(match[1], match[2], match[3])
    return (
        f"Максимальное отношение расчётного трафика к текущему: {ratio}; "
        f"порог: {threshold}; отношение на нулевой месяц: {month_zero}. "
        "Показан только расчётный потенциал, без помесячного прогноза."
    )


_CALCULATION_RULES: Mapping[DiagnosticCode, Sequence[_Rule]] = {
    DiagnosticCode.INSUFFICIENT_COMPETITORS: _RANGE_RULES,
    DiagnosticCode.OUTSIDE_CALIBRATION_RANGE: (
        *_RANGE_RULES,
        _rule(
            rf"client referring_domains=({_NUMBER}),\s*calibration client maximum is\s*(\d+)",
            lambda m: (
                f"Домены-доноры клиента: {_number(m[1])}; рабочий максимум: {m[2]}. "
                "Проверьте применимость оценки."
            ),
        ),
        _ZERO_CLIENT_DONORS_RULE,
    ),
    DiagnosticCode.HORIZON_UNREACHABLE: (
        _rule(
            rf"nature cap\s+({_NUMBER})\s*<=\s*T_max\s+({_NUMBER});\s*gap never closes,\s*requested N=(\d+)",
            _unreachable_horizon,
        ),
        _rule(
            rf"nature cap\s+({_NUMBER})\s*<\s*required D\s+({_NUMBER})[,;\s]+"
            rf"actual horizon\s+({_NUMBER})[,;\s]+requested N[=\s](\d+)",
            _limited_horizon,
        ),
        _rule(
            rf"nature cap\s+({_NUMBER})\s+required D\s+({_NUMBER})\s+"
            rf"actual horizon\s+({_NUMBER})\s+requested N\s+(\d+)",
            _limited_horizon,
        ),
    ),
    DiagnosticCode.BUDGET_BELOW_MINIMUM: (
        _ZERO_CLIENT_DONORS_RULE,
        _rule(
            rf"real cost\s+({_NUMBER})\s+raised to geo floor\s+({_NUMBER})",
            _budget_raised,
        ),
        _rule(
            rf"D\s*=\s*0;\s*real uses geo floor\s+({_NUMBER})",
            lambda m: (
                "Расчётный прирост доноров: 0, поэтому бюджет по объёму ссылок не рассчитан; "
                f"пороговый бюджет по региону: {_number(m[1])}. Итоговые суммы тарифов "
                "показаны в таблицах в валюте тарифа. Проверьте обоснование плана."
            ),
        ),
    ),
    DiagnosticCode.TARIFF_MONOTONICITY_BROKEN: (
        _rule(
            r"joint (?:monotonic )?lift could not keep quantities and totals.*",
            lambda _: (
                "Не удалось одновременно согласовать количества ссылок и бюджеты "
                "тарифов. Проверьте состав и суммы."
            ),
        ),
    ),
    DiagnosticCode.TARIFF_MIX_DEVIATES: (
        _rule(
            rf"type mix left the target shares by more than ({_NUMBER}) pp",
            lambda m: (
                f"Доли типов в тарифе отличаются от целевых более чем на {_number(m[1])} "
                "процентных пунктов. Проверьте состав тарифа."
            ),
        ),
    ),
    DiagnosticCode.OTHER_SHARE_ABOVE_THRESHOLD: (
        _rule(
            rf"other share\s+({_NUMBER})\s*>\s*({_NUMBER})",
            _other_share_detail,
        ),
        _rule(
            rf"other_share=({_NUMBER})\s*>\s*({_NUMBER});\s*на MVP 1-4 порог other_share заведомо бьётся",
            _other_share_detail,
        ),
    ),
    DiagnosticCode.LOW_CLASSIFICATION_COVERAGE: (
        _rule(
            rf"coverage\s*=\s*({_NUMBER})\s*<\s*({_NUMBER})\s*\(classified_not_other\s*/\s*n\)",
            _low_coverage,
        ),
    ),
    DiagnosticCode.FORECAST_POTENTIAL_ONLY: (
        _rule(
            rf"максимальное отношение достижимого трафика к текущему ({_NUMBER}) "
            rf"(?:превышает порог|достигает порога) ({_NUMBER}) \(на нулевой месяц ({_NUMBER})\)",
            _potential_only,
        ),
    ),
}


def _human_scenario_order(text: str) -> str | None:
    match = re.fullmatch(
        r"([a-z][a-z0-9_-]*): "
        r"(very_pessimistic|pessimistic) >= (pessimistic|realistic), "
        r"(?:первый месяц нарушения|first violation month) (\d+)",
        text,
    )
    if match is None:
        return None
    labels = _all_labels()
    block = (
        _HUMAN_OBJECTS["baseline"]
        if match[1] == "baseline"
        else labels.get(match[1], match[1].replace("_", " ").title())
    )
    return (
        f'{block}: "{labels[match[2]]}" не ниже "{labels[match[3]]}"; '
        f"первый месяц нарушения - {match[4]}. Проверьте сценарии."
    )


_ANOMALY_ITEM = re.compile(
    rf"([A-Za-z0-9._\-]+)\s+([A-Za-z0-9_]+)=({_NUMBER})\s+median=({_NUMBER})"
)


def _human_anomalous_detail(text: str) -> str | None:
    parts: list[str] = []
    for item in text.split(";"):
        match = _ANOMALY_ITEM.fullmatch(item.strip())
        if match is None:
            return None
        label = _HUMAN_OBJECTS.get(match[2])
        if label is None:
            return None
        value, median = _numbers(match[3], match[4])
        parts.append(f"{russian_object(match[1])}: {label.lower()} {value}, медиана {median}.")
    return " ".join(parts) + " Проверьте сопоставимость сайтов. Конкуренты сохранены в расчёте среднего."


def _human_missing_detail(code: DiagnosticCode, text: str) -> str | None:
    return _format_rule_family(_MISSING_RULES.get(code, ()), text)


def _human_calculation_detail(code: DiagnosticCode, text: str) -> str | None:
    if code is DiagnosticCode.FORECAST_SCENARIO_ORDER_BROKEN:
        return _human_scenario_order(text)
    if code is DiagnosticCode.ANOMALOUS_COMPETITOR:
        return _human_anomalous_detail(text)
    return _format_rule_family(_CALCULATION_RULES.get(code, ()), text)


def russian_description(code: Any, message: Any) -> str:
    """Explain a diagnostic without exposing or modifying its machine evidence."""
    text = str(message).strip() if message is not None else ""
    try:
        resolved = code if isinstance(code, DiagnosticCode) else DiagnosticCode(str(code))
    except ValueError:
        if _plain_russian(text):
            return text.translate(str.maketrans({"«": '"', "»": '"', "—": "-", "–": "-"}))
        return UNKNOWN_DESCRIPTION
    detail = _human_missing_detail(resolved, text) or _human_calculation_detail(resolved, text)
    return detail or _HUMAN_DESCRIPTIONS.get(resolved, UNKNOWN_DESCRIPTION)


def _warning_row_height(texts: Sequence[str]) -> float:
    height = max(
        wrapped_height(text, width, minimum=32.0)
        for text, width in zip(texts, _WARN_COL_WIDTHS.values(), strict=True)
    )
    if any(len(token) >= 90 for text in texts for token in text.split()):
        height = max(height, 60.0)
    return height


def sheet_warnings(
    wb: Workbook,
    diagnostics: Sequence[Mapping[str, Any]],
) -> Worksheet:
    """Render every diagnostic in input order, measuring the exact written text."""
    ws = wb.create_sheet(SHEET_WARNINGS)
    for column, width in _WARN_COL_WIDTHS.items():
        ws.column_dimensions[column].width = width
    cell(ws, "A1", "Предупреждения и ограничения", bold=True, fill=FILL_HDR)
    ws.merge_cells("A1:C1")
    headers = ("Код", "Объект", "Описание")
    for column, label in enumerate(headers, start=1):
        cell(
            ws,
            f"{get_column_letter(column)}3",
            label,
            bold=True,
            fill=FILL_LBL,
            align="center",
        )
    if not diagnostics:
        empty_note = "Предупреждений нет"
        cell(ws, "A4", empty_note, italic=True, wrap=True)
        ws.merge_cells("A4:C4")
        ws.row_dimensions[4].height = wrapped_height(
            empty_note, sum(_WARN_COL_WIDTHS.values()), minimum=32.0
        )
        return ws
    for row_index, diagnostic in enumerate(diagnostics, start=4):
        raw_code = diagnostic.get("code")
        code_text = "" if raw_code is None else str(raw_code)
        subject_text = russian_object(diagnostic.get("subject"))
        raw_message = diagnostic.get("message") or diagnostic.get("detail")
        desc_text = russian_description(raw_code, raw_message)
        cell(ws, f"A{row_index}", code_text, wrap=True)
        cell(ws, f"B{row_index}", subject_text, wrap=True)
        cell(ws, f"C{row_index}", desc_text, wrap=True)
        ws.row_dimensions[row_index].height = _warning_row_height(
            tuple(str(ws.cell(row_index, column).value or "") for column in range(1, 4))
        )
    ws.freeze_panes = "A4"
    ws.auto_filter.ref = f"A3:C{3 + len(diagnostics)}"
    return ws
