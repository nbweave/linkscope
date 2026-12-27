# -*- coding: utf-8 -*-
"""Deterministic report text rendering via identifier substitution (no LLM).

Public: render_conclusion_blocks, collect_named_values, normalize_for_stem.
Every digit in the rendered copy must come from a substituted identifier.
"""

from __future__ import annotations

import math
import re
import unicodedata
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Mapping

from linkscope.modules._client_numbers import _number, counted_comparison_display, display_numbers
from linkscope.tariffs.profiles import currency_symbol_for, tier_metadata

REQUIRED_IDENTIFIERS: tuple[str, ...] = (
    "traffic_gap",
    "donors_gap",
    "client_rd",
    "avg_rd",
    "client_traffic",
    "avg_traffic",
    "budget_starter",
    "budget_standard",
    "budget_growth",
    "budget_scale",
    "links_scale",
    "potential_ratio",
    "domain",
)

BLOCK_KEYS: tuple[str, ...] = ("resume", "budget", "gap", "risk")

BASE_POTENTIAL_LABEL = "Отношение базового расчётного трафика к текущему по исходной модели"

GAP_SIGN_SENTENCE = (
    "Положительная разница показывает, сколько клиенту не хватает до соответствующего ориентира "
    "по конкурентам, отрицательная - насколько он его опережает. Ориентир "
    "считается только по сайтам конкурентов, показатели клиента в него не входят. "
    'На листе "Анализ конкурентов" по всем числовым строкам основной ориентир - '
    "медиана, которая уменьшает влияние отдельных крайних значений. "
    "Среднее арифметическое и разница с ним приведены справочно; исходные средние "
    "сохраняются для расчёта тарифов и прогноза."
)


def anomalous_competitors_sentence(domains: str) -> str:
    """Name the competitors that stand out and say what it changes for the reader."""
    names = str(domains or "").strip()
    if not names:
        return (
            "Ни один конкурент выборки не выделяется резко отличающимися "
            "показателями, поэтому среднее по выборке не смещено отдельным сайтом."
        )
    return (
        f"Заметно отличаются от остальных конкуренты {names}: их показатели "
        "растягивают среднее по выборке, поэтому сравнивайте клиента и с "
        "отдельными сайтами в таблице, а не только со средним."
    )

TEMPLATES: dict[str, str] = {
    "resume": (
        "Переходов из поиска за месяц у {domain} - {client_traffic}, "
        "среднее арифметическое у конкурентов (справочно) - {avg_traffic}. "
        "Сравнение построено на сохранённых показателях отобранных конкурентов "
        "и описывает положение внутри этой выборки, а не по всему рынку. "
        "Показатели по каждому конкуренту приведены на листе \"Анализ конкурентов\"."
    ),
    "budget": (
        "Рассчитанные варианты отличаются составом размещений и числом ссылок "
        "в первый месяц. Суммы и состав по каждому тарифу приведены в таблицах "
        "на листе \"Предложение по ссылкам\" и на листе \"План первого месяца\". "
        "Перед согласованием бюджета сравните там состав размещений, "
        "а не только итоговую сумму."
    ),
    "gap": (
        "Справочная расчётная разница со средним арифметическим по конкурентам: {donors_gap} доменов-доноров "
        "и {traffic_gap} переходов из поиска в месяц. "
        "{gap_sign} {anomalous_note}"
    ),
    "risk": (
        "На основании расчётов прогнозируем возможный трафик при заданных исходных данных. "
        f"{BASE_POTENTIAL_LABEL}: {{potential_ratio}}. "
        "Фактический результат может отличаться. "
        "При выборе бюджета учитывайте ограничения исходных данных."
    ),
}

# Disallow guarantee claims in client copy.
GUARANTEE_STEMS: tuple[str, ...] = ("гарант",)

_TARIFF_IDS: tuple[str, ...] = ("starter", "standard", "growth", "scale")
_CURRENCY_SYMBOL: dict[str, str] = {"USD": "$", "EUR": "€", "GBP": "£"}

_PLACEHOLDER_RE = re.compile(r"\{([a-z][a-z0-9_]*)\}")
_DIGIT_RE = re.compile(r"\d+")
_BRACE_RE = re.compile(r"\{[^{}]+\}")


class TextRenderError(ValueError):
    """A number not from an identifier, an empty block, or a forbidden wording."""


def _format_decimal(value: Decimal) -> str:
    """Keep decimal precision and the active decimal context's failure semantics."""
    if value == value.to_integral_value():
        return str(int(value))
    text = format(value, "f").rstrip("0").rstrip(".")
    return text.replace(".", ",")


def _format_float(value: float) -> str:
    """Render finite floats at the substitution precision, not decimal precision."""
    if math.isnan(value) or math.isinf(value):
        return "н/д"
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return text.replace(".", ",")


def format_named_value(raw: Any) -> str:
    """Contract scalar -> substitution string. No thousands separators, comma in fractions."""
    value = raw
    if isinstance(raw, Mapping):
        if raw.get("available") is False:
            return "н/д"
        if "value" not in raw:
            return "н/д"
        value = raw.get("value")
    if value is None:
        return "н/д"
    if isinstance(value, bool):
        return "н/д"
    if isinstance(value, Decimal):
        return _format_decimal(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _format_float(value)
    if isinstance(value, str):
        return value
    return str(value)


def coerce_ratio(value: Any) -> float | None:
    """Best-effort float for a ratio field. Malformed input is undefined, never a crash."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal, str)):
        try:
            return float(value)
        except (ValueError, TypeError, OverflowError):
            return None
    return None


def _metric(container: Mapping[str, Any] | None, key: str) -> Any:
    if not isinstance(container, Mapping):
        return None
    return container.get(key)


def _sum_quantities(block: Mapping[str, Any] | None) -> int | None:
    if not isinstance(block, Mapping):
        return None
    qty = block.get("quantities")
    if not isinstance(qty, Mapping) or not qty:
        return None
    return sum(int(item or 0) for item in qty.values())


def _links_from_plan(plan: Mapping[str, Any], tariff_id: str) -> int | None:
    first = plan.get("first_month")
    if not isinstance(first, Mapping) or tariff_id not in first:
        return None
    rows = (first.get(tariff_id) or {}).get("rows") or []
    return sum(int(row.get("quantity") or 0) for row in rows)


def _currency_text(
    tariffs: Mapping[str, Any],
    settings: Mapping[str, Any],
) -> str:
    explicit = tariffs.get("currency_symbol") if isinstance(tariffs, Mapping) else None
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    code = settings.get("currency")
    if not code:
        plist = tariffs.get("price_list") or {}
        if isinstance(plist, Mapping):
            code = plist.get("currency")
    if isinstance(code, str) and code.strip():
        upper = code.strip().upper()
        if upper in _CURRENCY_SYMBOL:
            return _CURRENCY_SYMBOL[upper]
        if code.strip() in ("$", "€", "£", "¥"):
            return code.strip()
        return currency_symbol_for(upper)
    return "$"


def _merged_settings(
    tariffs: Mapping[str, Any],
    plan: Mapping[str, Any],
    extra: Mapping[str, Any] | None,
) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for src in (plan.get("settings"), tariffs.get("settings"), extra):
        if isinstance(src, Mapping):
            merged.update(src)
    return merged


def _anomalous_domains(analysis: Mapping[str, Any]) -> list[str]:
    competitors = analysis.get("competitors")
    if not isinstance(competitors, list):
        return []
    return [
        str(item.get("domain"))
        for item in competitors
        if isinstance(item, Mapping)
        and item.get("anomalous") is True
        and item.get("domain")
    ]


def _anomalous_count(analysis: Mapping[str, Any]) -> int:
    return len(_anomalous_domains(analysis))


_WHOLE_COUNT = Decimal(1)


def whole_count_display(display: Any) -> Any:
    """Show donors and links as whole units; stored values keep full precision.

    Same policy as the two-decimal client display: only what the reader sees is
    rounded, and a measured nonzero count never becomes a zero.
    """
    if not isinstance(display, str):
        return display
    text = display.strip()
    if not text or "e" in text.lower():
        return display
    try:
        exact = Decimal(text.replace(",", "."))
        if not exact.is_finite():
            return display
        rounded = exact.quantize(_WHOLE_COUNT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return display
    if rounded == 0 and exact != 0:
        return display
    return str(int(rounded))


def collect_named_values(
    analysis: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    forecast: Mapping[str, Any],
    plan: Mapping[str, Any] | None = None,
    settings: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Named TZ 10.2 values from the four contracts."""
    plan = plan or {}
    merged = _merged_settings(tariffs, plan, settings)
    client = analysis.get("client") if isinstance(analysis.get("client"), Mapping) else {}
    metrics = client.get("metrics") if isinstance(client.get("metrics"), Mapping) else {}
    bag = tariffs.get("tariffs") if isinstance(tariffs.get("tariffs"), Mapping) else {}

    current_raw = forecast.get("current_organic_traffic")
    if current_raw is None:
        current_raw = _metric(metrics, "url_traffic")
    current_val = _number(current_raw)
    raw_ratio = forecast.get("potential_ratio")
    ratio_value = _number(raw_ratio)
    is_undefined_ratio = current_val == 0 or ratio_value is None
    if not is_undefined_ratio:
        potential_ratio_str = display_numbers({"ratio": raw_ratio}, anchors=(0, 1))["ratio"]
    elif current_val is not None and current_val == 0:
        potential_ratio_str = "не рассчитывается от нулевого текущего значения"
    else:
        # Missing or malformed values do not establish a zero baseline.
        potential_ratio_str = "недоступно"

    # Counted prose is rounded once, directly from raw source metrics. A small
    # signed gap keeps adaptive precision instead of becoming a measured zero.
    donors = counted_comparison_display(analysis, "referring_domains")
    non_spam = counted_comparison_display(analysis, "referring_domains_non_spam")
    traffic = counted_comparison_display(analysis, "url_traffic")
    anomalous_domains = ", ".join(_anomalous_domains(analysis))
    values: dict[str, str] = {
        "domain": format_named_value(client.get("domain")),
        "client_rd": donors["client"],
        "avg_rd": donors["average"],
        "donors_gap": donors["gap"],
        "client_rd_non_spam": non_spam["client"],
        "avg_rd_non_spam": non_spam["average"],
        "client_traffic": traffic["client"],
        "avg_traffic": traffic["average"],
        "traffic_gap": traffic["gap"],
        "potential_ratio": potential_ratio_str,
        "anomalous_count": format_named_value(_anomalous_count(analysis)),
        "anomalous_domains": anomalous_domains,
        "anomalous_note": anomalous_competitors_sentence(anomalous_domains),
        "gap_sign": GAP_SIGN_SENTENCE,
        "currency": _currency_text(tariffs, merged),
    }

    meta = tier_metadata(tariffs)
    tier_ids = list(dict.fromkeys([*meta.tier_order, *bag.keys()]))
    for tariff_id in tier_ids:
        block = bag.get(tariff_id) if isinstance(bag.get(tariff_id), Mapping) else None
        values[f"budget_{tariff_id}"] = format_named_value(
            block.get("total") if isinstance(block, Mapping) else None
        )
        links = _sum_quantities(block)
        if links is None:
            links = _links_from_plan(plan, tariff_id)
        values[f"links_{tariff_id}"] = whole_count_display(format_named_value(links))

    for key in REQUIRED_IDENTIFIERS:
        values.setdefault(key, "н/д")
    return values


def digit_runs(text: str) -> list[str]:
    return _DIGIT_RE.findall(text)


def assert_numbers_from_identifiers(
    text: str,
    used_values: Mapping[str, str],
) -> None:
    """Every digit run must come from a substituted value."""
    allowed: set[str] = set()
    for formatted in used_values.values():
        allowed.update(digit_runs(str(formatted)))
    leftovers = [run for run in digit_runs(text) if run not in allowed]
    if leftovers:
        raise TextRenderError(
            f"число {leftovers[0]!r} не из идентификатора"
        )


# Latin letters that render identically to these Cyrillic ones. Without this map
# "гaрaнтируем" with Latin a reads as the forbidden word but does not match it.
_CONFUSABLE_TO_CYRILLIC: dict[str, str] = {
    "a": "а", "c": "с", "e": "е", "o": "о", "p": "р", "x": "х", "y": "у",
    "A": "А", "B": "В", "C": "С", "E": "Е", "H": "Н", "K": "К", "M": "М",
    "O": "О", "P": "Р", "T": "Т", "X": "Х", "Y": "У",
}


def normalize_for_stem(text: str) -> str:
    """Fold invisible and look-alike characters before a forbidden-stem check.

    Removes combining marks and format characters (zero width, soft hyphen) and
    maps confusable Latin letters onto Cyrillic. A visible separator such as a
    real space is deliberately not folded: it is visible to a proofreader.
    """
    folded = unicodedata.normalize("NFKC", text)
    kept: list[str] = []
    for char in folded:
        category = unicodedata.category(char)
        if category in ("Mn", "Cf"):
            continue
        kept.append(_CONFUSABLE_TO_CYRILLIC.get(char, char))
    return "".join(kept).lower()


def assert_no_guarantee(text: str) -> None:
    low = normalize_for_stem(text)
    if any(stem in low for stem in GUARANTEE_STEMS):
        raise TextRenderError("запрещённая формулировка про гарантию")


def render_template(template: str, values: Mapping[str, str]) -> str:
    """Substitute {name} and check the origin of every digit."""
    bare = _PLACEHOLDER_RE.sub("", template)
    raw_digits = digit_runs(bare)
    if raw_digits:
        raise TextRenderError(
            f"в шаблоне есть число {raw_digits[0]!r} вне идентификатора"
        )
    names = _PLACEHOLDER_RE.findall(template)
    missing = [name for name in names if name not in values]
    if missing:
        raise TextRenderError(f"нет идентификатора {missing[0]!r}")

    def _replace(match: re.Match[str]) -> str:
        return str(values[match.group(1)])

    rendered = _PLACEHOLDER_RE.sub(_replace, template)
    leftover_braces = _BRACE_RE.findall(rendered)
    if leftover_braces:
        raise TextRenderError(
            f"неподставленный плейсхолдер {leftover_braces[0]!r}"
        )
    used = {name: str(values[name]) for name in names}
    assert_numbers_from_identifiers(rendered, used)
    assert_no_guarantee(rendered)
    return rendered


# The offer sheet lead is short and decision-oriented: the donor headline and
# the non-spam population behind it, which the conclusions sheet does not repeat.
LEAD_TEMPLATE = (
    "Для {domain}: доменов-доноров - {client_rd}, без спама по данным источника - "
    "{client_rd_non_spam}. Это показатели полной совокупности доменов-доноров. "
    "Типы размещений и отметки спама в классификации относятся к доступной выборке доноров."
)
LEAD_TEMPLATE_WITHOUT_NON_SPAM = (
    "Для {domain}: доменов-доноров - {client_rd}. Число доменов-доноров без спама "
    "у клиента в исходных данных отсутствует. Типы размещений и отметки спама "
    "в классификации относятся к доступной выборке доноров."
)


def render_offer_lead(
    analysis: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    forecast: Mapping[str, Any],
    plan: Mapping[str, Any] | None = None,
    settings: Mapping[str, Any] | None = None,
) -> str:
    """One lead paragraph for the offer sheet. Not a shortened conclusions block."""
    values = collect_named_values(analysis, tariffs, forecast, plan, settings)
    template = (
        LEAD_TEMPLATE
        if values.get("client_rd_non_spam") not in (None, "", "н/д")
        else LEAD_TEMPLATE_WITHOUT_NON_SPAM
    )
    text = render_template(template, values)
    if not text.strip():
        raise TextRenderError("лид первого листа пуст")
    return text


def render_conclusion_blocks(
    analysis: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    forecast: Mapping[str, Any],
    plan: Mapping[str, Any] | None = None,
    settings: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Four 10.1 blocks. Keys: resume, budget, gap, risk."""
    values = collect_named_values(analysis, tariffs, forecast, plan, settings)
    blocks: dict[str, str] = {}
    for key in BLOCK_KEYS:
        template = TEMPLATES[key]
        text = render_template(template, values)
        if not text.strip():
            raise TextRenderError(f"блок {key} пуст")
        blocks[key] = text
    return blocks
