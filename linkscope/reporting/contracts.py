# -*- coding: utf-8 -*-
"""Shared spreadsheet constants, accessors, validation, and tariff blocks."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Mapping, Sequence

from openpyxl.worksheet.worksheet import Worksheet

from linkscope.constants import MAX_COMPETITORS, MIN_COMPETITORS
from linkscope.plan.support import _norm_url
from linkscope.reporting.errors import ReportError
from linkscope.reporting.styles import FILL_DATA, FILL_LBL, FILL_TOT, cell
from linkscope.reporting.warnings import SHEET_WARNINGS
from linkscope.tariffs.profiles import (
    TierMetadata,
    currency_symbol_for,
    tier_metadata,
)

MAX_SHEET_NAME = 31
DR_ATTRIBUTION_TEXT = "Domain Rating by Ahrefs"
DR_ATTRIBUTION_URL = "https://ahrefs.com/"
DR_TABLE_HEADERS = ("Рейтинг от", "Рейтинг до", "Доноры в выборке, шт.", "Доля в выборке")

SHEET_OFFER = "Предложение по ссылкам"
SHEET_ANALYSIS = "Анализ конкурентов"
SHEET_TYPE_SHARES_SHOWCASE = "Доли типов витрина"
# Retained name of the removed standalone sheet. The non-spam basis now lives in
# the offer sheet under the tariffs; linkscope/modules/report.py and
# linkscope/reporting/comparison.py still re-export this symbol.
SHEET_TYPE_SHARES_TARIFF = "Доли типов тариф"
SHEET_FORECAST = "Прогноз"
SHEET_FORECAST_LINKS = "Прогноз с учётом ссылок"
SHEET_STRATEGY = "Стратегия на 6 месяцев"
SHEET_PLAN = "План первого месяца"
SHEET_CONCLUSIONS = "Выводы и рекомендации"
SHEET_NAMES: tuple[str, ...] = (
    SHEET_OFFER,
    SHEET_ANALYSIS,
    SHEET_TYPE_SHARES_SHOWCASE,
    SHEET_FORECAST,
    SHEET_FORECAST_LINKS,
    SHEET_STRATEGY,
    SHEET_PLAN,
    SHEET_CONCLUSIONS,
    SHEET_WARNINGS,
)

TARIFF_IDS: tuple[str, ...] = ("starter", "standard", "growth", "scale")
TARIFF_LABELS: dict[str, str] = {
    "starter": "Starter",
    "standard": "Standard",
    "growth": "Growth",
    "scale": "Scale",
}
TARIFF_HEADER_ROWS: dict[str, int] = {
    "starter": 2,
    "standard": 11,
    "growth": 20,
    "scale": 29,
}


def tariff_display_meta(tariffs: Mapping[str, Any] | None = None) -> TierMetadata:
    """Resolve active tier order, labels, anchor/benchmark, and currency symbol."""
    meta = tier_metadata(tariffs)
    explicit_labels = (
        tariffs.get("tier_labels")
        if isinstance(tariffs, Mapping) and isinstance(tariffs.get("tier_labels"), Mapping)
        else None
    )
    labels: dict[str, str] = {}
    for tid in meta.tier_order:
        if explicit_labels and isinstance(explicit_labels.get(tid), str) and explicit_labels[tid].strip():
            labels[tid] = explicit_labels[tid].strip()
        elif tid in TARIFF_LABELS:
            labels[tid] = TARIFF_LABELS[tid]
        else:
            labels[tid] = meta.tier_labels.get(tid, tid.replace("_", " ").title())
    return TierMetadata(
        tier_order=meta.tier_order,
        tier_labels=labels,
        anchor_tier=meta.anchor_tier,
        benchmark_tier=meta.benchmark_tier,
        currency=meta.currency,
        currency_symbol=meta.currency_symbol,
        type_caps=meta.type_caps,
    )


def tariff_header_rows(tier_order: Sequence[str]) -> dict[str, int]:
    """Compute canonical 9-row-stride header positions on the offer sheet."""
    return {tid: 2 + index * 9 for index, tid in enumerate(tier_order)}


LINK_TYPES: tuple[tuple[str, str], ...] = (
    ("crowd", "Крауд-маркетинг"),
    ("articles", "Статьи"),
    ("submits", "Сабмиты"),
    ("homepage", "Главные страницы"),
    ("pbn", "PBN"),
    ("regional_directory", "Региональные каталоги"),
)

OFFER_METRIC_ROWS: tuple[tuple[str, str, bool], ...] = (
    ("Обратные ссылки", "backlinks", True),
    ("Домены-доноры", "referring_domains", True),
    ("URL Rating (Ahrefs)", "url_rating", True),
    ("Domain Rating (Ahrefs)", "domain_rating", True),
    ("Переходы из поиска в месяц", "url_traffic", True),
    ("Поисковые запросы", "keywords", True),
    ("Доли обычных и помеченных ссылок", "dofollow_nofollow", False),
    ("Рост ссылок за год", "links_growth_year", False),
    ("Рост доноров за год", "referring_domains_growth_year", False),
)
OFFER_FIRST_METRIC_ROW = 3
OFFER_DYNAMICS_ROW = 12

ANALYSIS_METRIC_ROWS: tuple[tuple[str, str, bool], ...] = (
    ("Обратные ссылки", "backlinks", True),
    ("Домены-доноры", "referring_domains", True),
    ("Домены-доноры без спама", "referring_domains_non_spam", True),
    ("URL Rating (Ahrefs)", "url_rating", True),
    ("Domain Rating (Ahrefs)", "domain_rating", True),
    ("Переходы из поиска в месяц", "url_traffic", True),
    ("Поисковые запросы", "keywords", True),
    ("Доли обычных и помеченных ссылок", "dofollow_nofollow", False),
    ("Рост ссылок за год", "links_growth_year", True),
    ("Рост доноров за год", "referring_domains_growth_year", True),
    ("Рост доноров без спама за год", "referring_domains_non_spam_growth_year", True),
    ("Доля годового прироста в текущем числе доноров", "dynamics_f", True),
    ("Доля годового прироста доноров без спама в текущем числе всех доноров", "dynamics_f_non_spam", True),
)

SCENARIO_IDS: tuple[str, ...] = (
    "very_pessimistic",
    "pessimistic",
    "realistic",
    "optimistic",
)
SCENARIO_LABELS: dict[str, str] = {
    "very_pessimistic": "Очень пессимистичный",
    "pessimistic": "Пессимистичный",
    "realistic": "Реалистичный",
    "optimistic": "Оптимистичный",
}
DEFAULT_SCENARIO_WEIGHTS: dict[str, float] = {
    "very_pessimistic": 0.05,
    "pessimistic": 0.20,
    "realistic": 0.55,
    "optimistic": 0.20,
}

GEO_LABELS: dict[str, str] = {
    "tier1": "Tier 1 (USD)",
    "tier2": "Tier 2 (EUR)",
    "emerging": "Emerging (USD)",
}
CURRENCY_SYMBOL: dict[str, str] = {
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "CHF": "CHF",
    "CAD": "CA$",
    "AUD": "A$",
    "JPY": "¥",
}

TYPE_SHARE_KEYS: tuple[tuple[str, str], ...] = (
    ("crowd", "Крауд"),
    ("articles", "Статьи"),
    ("submits", "Сабмиты"),
    ("pbn", "PBN"),
    ("web3", "WEB 3.0"),
    ("regional_directory", "Региональные каталоги"),
    ("other", "Прочее"),
)

FORECAST_TEMPLATE_DISCLAIMER = (
    "Это расчёт числа переходов из поисковых систем в месяц на основе исходных данных. "
    "Фактический трафик может отличаться; сценарии не являются обещанием результата. "
    "При выборе бюджета учитывайте ограничения данных и различия между сценариями."
)


def metric_number(raw: Any) -> float | int | None:
    """Pull a number from a MetricValue or a bare value."""
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        if raw.get("available") is False:
            return None
        value = raw.get("value")
        if value is None:
            return None
        return value
    if isinstance(raw, (int, float)):
        return raw
    return None


def _format_share_pct(share: float) -> str:
    pct = float(share) * 100.0
    rounded = round(pct)
    if abs(pct - rounded) < 1e-9:
        return f"{int(rounded)}%"
    return f"{pct:.1f}".replace(".", ",") + "%"


def _dofollow_text(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw
    if not isinstance(raw, Mapping) or raw.get("available") is False:
        return None
    dofollow = raw.get("dofollow")
    nofollow = raw.get("nofollow")
    if dofollow is None or nofollow is None:
        return None
    return f"{_format_share_pct(float(dofollow))}/{_format_share_pct(float(nofollow))}"


def subject_metric(metrics: Mapping[str, Any], key: str) -> Any:
    if key == "dofollow_nofollow":
        return _dofollow_text(metrics.get(key))
    return metric_number(metrics.get(key))


def subjects(analysis: Mapping[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    client = analysis.get("client")
    competitors = analysis.get("competitors")
    if not isinstance(client, Mapping) or not client.get("domain"):
        raise ReportError("analysis.client.domain обязателен")
    if not isinstance(competitors, Sequence) or not competitors:
        raise ReportError("analysis.competitors обязателен")
    return dict(client), [dict(item) for item in competitors]


def validate_competitor_count(analysis: Mapping[str, Any]) -> int:
    """Return N from the competitor array and validate the optional declared count."""
    _client, competitors = subjects(analysis)
    n = len(competitors)
    declared = analysis.get("competitor_count")
    if declared is not None and int(declared) != n:
        raise ReportError(
            f"competitor_count={declared} не совпадает с len(competitors)={n}"
        )
    if n < MIN_COMPETITORS or n > MAX_COMPETITORS:
        raise ReportError(f"N={n} вне диапазона {MIN_COMPETITORS}..{MAX_COMPETITORS}")
    return n


def merge_settings(
    tariffs: Mapping[str, Any],
    plan: Mapping[str, Any],
    extra: Mapping[str, Any] | None,
) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for source in (plan.get("settings"), tariffs.get("settings"), extra):
        if isinstance(source, Mapping):
            merged.update(source)
    return merged


def currency_symbol(tariffs: Mapping[str, Any], settings: Mapping[str, Any]) -> str:
    explicit = tariffs.get("currency_symbol") if isinstance(tariffs, Mapping) else None
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    code = settings.get("currency")
    if not code:
        price_list = tariffs.get("price_list") or {}
        code = price_list.get("currency")
    if isinstance(code, str) and code.strip():
        upper = code.strip().upper()
        if upper in CURRENCY_SYMBOL:
            return CURRENCY_SYMBOL[upper]
        if code.strip() in ("$", "€", "£", "¥"):
            return code.strip()
        return currency_symbol_for(upper)
    return "$"


def geo_label(settings: Mapping[str, Any]) -> str:
    geography = settings.get("geography") or {}
    if not isinstance(geography, Mapping):
        geography = {}
    price_geo = geography.get("price_geo")
    base = GEO_LABELS.get(str(price_geo), str(price_geo) if price_geo else "")
    country = geography.get("country_code")
    region = geography.get("region")
    extra = region or country
    if extra and base:
        return f"{extra} ({base})"
    return str(extra or base or "не указано")


def tariff(tariffs: Mapping[str, Any], tariff_id: str) -> dict[str, Any]:
    bag = tariffs.get("tariffs")
    if not isinstance(bag, Mapping) or tariff_id not in bag:
        raise ReportError(f"tariffs.tariffs.{tariff_id} обязателен")
    block = bag[tariff_id]
    if not isinstance(block, Mapping):
        raise ReportError(f"tariffs.tariffs.{tariff_id} должен быть объектом")
    return dict(block)


def quantity(tariff_block: Mapping[str, Any], key: str) -> int:
    raw = (tariff_block.get("quantities") or {}).get(key, 0)
    return int(raw or 0)


def _as_decimal(value: Any) -> Decimal:
    return Decimal(str(value))


def _excel_amount(amount: Decimal) -> int | float:
    integral = amount.to_integral_value()
    if amount == integral:
        return int(integral)
    return float(amount)


def _listed_unit_price(
    tariffs: Mapping[str, Any], tariff_block: Mapping[str, Any], key: str
) -> Decimal | None:
    """Resolve a unit price, keeping missing evidence distinct from a measured zero."""
    own = (tariff_block.get("unit_prices") or {}).get(key)
    if own is not None:
        return _as_decimal(own)
    listed = ((tariffs.get("price_list") or {}).get("unit_prices") or {}).get(key)
    if listed is not None:
        return _as_decimal(listed)
    return None


def _line_amount(
    tariffs: Mapping[str, Any], tariff_block: Mapping[str, Any], key: str
) -> Decimal | None:
    line_totals = tariff_block.get("line_totals")
    if isinstance(line_totals, Mapping) and key in line_totals and line_totals[key] is not None:
        return _as_decimal(line_totals[key])
    qty = quantity(tariff_block, key)
    price = _listed_unit_price(tariffs, tariff_block, key)
    if price is not None:
        return _as_decimal(qty) * price
    if qty == 0:
        return Decimal("0")
    return None


def _validate_strategy_allocation(plan: Mapping[str, Any]) -> None:
    """Version 2 binds the opening strategy to every actual main-plan page."""
    version = plan.get("schema_version")
    if version not in {"1.0.0", "2.0.0"}:
        raise ReportError("Версия схемы плана не поддерживается")
    if version == "1.0.0":
        return
    strategy = plan.get("strategy")
    months = strategy.get("months") if isinstance(strategy, Mapping) else None
    if not isinstance(months, list) or len(months) != 6 or any(
        not isinstance(month, Mapping) or type(month.get("month_index")) is not int
        or month["month_index"] != index
        for index, month in enumerate(months, start=1)
    ):
        raise ReportError("Стратегия должна содержать месяцы по порядку от 1 до 6")
    for month in months[1:]:
        pages = month.get("pages")
        if not isinstance(pages, list) or not 4 <= len(pages) <= 8:
            raise ReportError("После первого месяца стратегия содержит от четырёх до восьми строк страниц")
    allocated = {
        _norm_url(str(row["url"]))
        for block in plan["first_month"].values()
        for row in block.get("rows") or []
        if row.get("url") and int(row.get("quantity") or 0) > 0
    }
    pages = months[0].get("pages")
    if not isinstance(pages, list) or any(
        not isinstance(page, Mapping) or not isinstance(page.get("url"), str)
        or not page["url"] for page in pages
    ):
        raise ReportError("В первом месяце стратегии отсутствует список страниц")
    listed = {_norm_url(page["url"]) for page in pages}
    if listed != allocated:
        raise ReportError("Страницы первого месяца стратегии не совпадают с планами тарифов")


def validate_plan(plan: Mapping[str, Any], tariffs: Mapping[str, Any]) -> None:
    first = plan.get("first_month")
    if not isinstance(first, Mapping):
        raise ReportError("plan.first_month обязателен")
    meta = tariff_display_meta(tariffs)
    errors: list[str] = []
    for tariff_id in meta.tier_order:
        if tariff_id not in first:
            errors.append(f"plan.first_month.{tariff_id} отсутствует")
            continue
        rows = (first[tariff_id] or {}).get("rows") or []
        sums: dict[str, int] = {}
        for row in rows:
            key = row.get("link_type")
            if not key:
                errors.append(f"{tariff_id}: строка плана без link_type")
                continue
            sums[key] = sums.get(key, 0) + int(row.get("quantity") or 0)
        quantities = tariff(tariffs, tariff_id).get("quantities") or {}
        for key, expected in quantities.items():
            got = sums.get(key, 0)
            if int(expected or 0) != got:
                label = meta.tier_labels.get(tariff_id, tariff_id)
                errors.append(
                    f"План/{label}/{key}: сумма {got} "
                    f"!= тариф ({int(expected or 0)})"
                )
    if errors:
        raise ReportError("Ошибки плана:\n" + "\n".join(errors))
    _validate_strategy_allocation(plan)


def _validate_price_note_tariff(tariffs: Mapping[str, Any]) -> None:
    """Verify at least the anchor tier exists before formatting the price note."""
    meta = tariff_display_meta(tariffs)
    tariff(tariffs, meta.anchor_tier)


def price_note(
    tariffs: Mapping[str, Any], settings: Mapping[str, Any], currency: str
) -> str:
    _validate_price_note_tariff(tariffs)
    return (
        f"Гео: {geo_label(settings)}. Валюта: {currency}. "
        "Предварительное предложение; состав и суммы показаны в тарифных таблицах."
    )


def write_tariff_block(
    ws: Worksheet,
    start_row: int,
    tariff_id: str,
    tariffs: Mapping[str, Any],
    currency: str,
    *,
    label_col: str,
    qty_col: str,
    price_col: str,
    label: str | None = None,
) -> int:
    """Render the tariff table shared by the offer and first-month plan."""
    tariff_block = tariff(tariffs, tariff_id)
    if tariff_block.get("total") is None:
        raise ReportError(f"tariffs.tariffs.{tariff_id}.total обязателен")
    total = _as_decimal(tariff_block["total"])
    meta = tariff_display_meta(tariffs)
    display_label = label or meta.tier_labels.get(tariff_id, tariff_id)
    cell(ws, f"{label_col}{start_row}", display_label, bold=True)
    cell(ws, f"{qty_col}{start_row}", "Ссылки", bold=True, align="center")
    cell(
        ws,
        f"{price_col}{start_row}",
        f"Цена в {currency}",
        bold=True,
        align="center",
    )
    first = start_row + 1
    amounts: list[Decimal | None] = []
    for offset, (key, ru_name) in enumerate(LINK_TYPES):
        row = first + offset
        amount = _line_amount(tariffs, tariff_block, key)
        amounts.append(amount)
        cell(ws, f"{label_col}{row}", ru_name, bold=True, fill=FILL_LBL)
        cell(
            ws,
            f"{qty_col}{row}",
            quantity(tariff_block, key),
            fill=FILL_DATA,
            align="center",
        )
        cell(
            ws,
            f"{price_col}{row}",
            None if amount is None else _excel_amount(amount),
            fill=FILL_DATA,
            align="center",
            numfmt="#,##0",
        )
    last = first + len(LINK_TYPES) - 1
    total_row = last + 1
    if any(item is None for item in amounts):
        raise ReportError(
            f"tariffs.tariffs.{tariff_id}: неполные суммы строк при заданном total"
        )
    numeric = [item for item in amounts if item is not None]
    if sum(numeric, Decimal("0")) != total:
        raise ReportError(
            f"tariffs.tariffs.{tariff_id}: сумма строк {sum(numeric, Decimal('0'))} "
            f"не равна total {total}"
        )
    cell(
        ws,
        f"{label_col}{total_row}",
        f"Итого бюджет в {currency}",
        bold=True,
        fill=FILL_TOT,
    )
    cell(ws, f"{qty_col}{total_row}", None, fill=FILL_TOT)
    cell(
        ws,
        f"{price_col}{total_row}",
        _excel_amount(total),
        bold=True,
        fill=FILL_TOT,
        align="center",
        numfmt="#,##0",
    )
    return total_row + 2
