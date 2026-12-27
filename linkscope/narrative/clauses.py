# -*- coding: utf-8 -*-
"""Code-owned Russian factual clauses.

Every number that reaches the client workbook through the narrative is written
by this module, not by the model. A placeholder in a narrative block renders a
whole labelled sentence, so a value can never be attached to a different metric,
subject or unit by the surrounding prose. The model keeps editorial latitude in
the sentences between these clauses; it does not own any factual claim.
"""

from __future__ import annotations

from typing import Any, Mapping

from linkscope.modules.texts import BASE_POTENTIAL_LABEL, anomalous_competitors_sentence

# One label per frozen fact id. The label names the subject and the unit, so the
# rendered sentence carries its own meaning independently of the model's prose.
FACT_LABELS: dict[str, str] = {
    "domain": "Сайт клиента",
    "client_rd": "Доменов-доноров у сайта клиента",
    "avg_rd": "Среднее арифметическое числа доменов-доноров у конкурентов (справочно)",
    "client_rd_non_spam": "Доменов-доноров без спама у сайта клиента по данным источника",
    "avg_rd_non_spam": "Среднее арифметическое числа доменов-доноров без спама у конкурентов по данным источника (справочно)",
    "donors_gap": "Расчётная разница по доменам-донорам со средним арифметическим по конкурентам (справочно)",
    "client_traffic": "Переходов из поиска за месяц у сайта клиента",
    "avg_traffic": "Среднее арифметическое переходов из поиска за месяц у конкурентов (справочно)",
    "traffic_gap": "Расчётная разница по переходам из поиска за месяц со средним арифметическим по конкурентам (справочно)",
    "potential_ratio": BASE_POTENTIAL_LABEL,
    # anomalous_count renders a whole conclusion, not a labelled number.
    "currency": "Валюта расчёта",
    "budget_starter": 'Месячный бюджет по тарифу "Starter"',
    "budget_standard": 'Месячный бюджет по тарифу "Standard"',
    "budget_growth": 'Месячный бюджет по тарифу "Growth"',
    "budget_scale": 'Месячный бюджет по тарифу "Scale"',
    "links_starter": 'Ссылок в первый месяц по тарифу "Starter"',
    "links_standard": 'Ссылок в первый месяц по тарифу "Standard"',
    "links_growth": 'Ссылок в первый месяц по тарифу "Growth"',
    "links_scale": 'Ссылок в первый месяц по тарифу "Scale"',
}

# Tariff totals and first-month link counts stay citable evidence, but the client
# reads them in the tariff tables only. Their clause names where the number is,
# so grounding a block in these facts can never print a price in the copy.
TARIFF_TABLE_UNITS = frozenset({"money", "links"})
# Sheet names as the workbook spells them (pinned to linkscope.reporting.contracts by a test).
SHEET_OFFER_NAME = "Предложение по ссылкам"
SHEET_PLAN_NAME = "План первого месяца"
SHEET_STRATEGY_NAME = "Стратегия на 6 месяцев"
TARIFF_TABLE_REFERENCE = (
    f'в таблицах тарифов на листе "{SHEET_OFFER_NAME}" '
    f'и на листе "{SHEET_PLAN_NAME}"'
)

ANCHOR_PLAN_SCOPE = (
    f'Анкоры по страницам и количество ссылок - на листе "{SHEET_PLAN_NAME}". '
    f'Запросы на листе "{SHEET_STRATEGY_NAME}" - рекомендации, а не распределённые ссылки.'
)


MISSING_TEXT = "нет в исходных данных"
UNAVAILABLE_TEXT = "не рассчитывается на этих данных"
SAMPLE_NOTE = "по выборке, не по полной совокупности"
EXACT_POPULATION_NOTE = "по полной совокупности"


TARIFF_NAMES: dict[str, str] = {
    "starter": "Starter",
    "standard": "Standard",
    "growth": "Growth",
    "scale": "Scale",
}
# Client wording for the plan's anchor classes; the internal tokens never reach prose.
ANCHOR_CLASS_ORDER: tuple[str, ...] = ("exact", "partial", "brand", "unanchored")
_ANCHOR_PRESENT = {
    "exact": "точные анкоры",
    "partial": "разбавленные анкоры",
    "brand": "брендовые анкоры",
    "unanchored": "безанкорные ссылки",
}
_ANCHOR_ABSENT = {
    "exact": "точных анкоров",
    "partial": "разбавленных анкоров",
    "brand": "брендовых анкоров",
    "unanchored": "безанкорных ссылок",
}
_ANCHOR_OTHER = "анкоры другого вида"
_ANCHOR_UNCLASSIFIED = "ссылки без указанного вида анкора"


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " и " + items[-1]


def _present_kinds(summary: Mapping[str, Any]) -> list[str]:
    classes = summary["classes"]
    known = [_ANCHOR_PRESENT[c] for c in ANCHOR_CLASS_ORDER if c in classes]
    other = [_ANCHOR_OTHER] if any(c not in _ANCHOR_PRESENT for c in classes) else []
    return known + other + ([_ANCHOR_UNCLASSIFIED] if summary["unclassified"] else [])


def anchor_plan_sentence(
    summary_by_tariff: Mapping[str, Mapping[str, Any]],
    *,
    tier_order: tuple[str, ...] | list[str] | None = None,
    tier_labels: Mapping[str, str] | None = None,
) -> str:
    """Describe allocated first-month anchor classes per configured tier."""
    labels = dict(TARIFF_NAMES)
    if tier_labels:
        labels.update(tier_labels)
    if tier_order is not None:
        ordered = list(tier_order)
    elif summary_by_tariff and not set(summary_by_tariff).issubset(set(TARIFF_NAMES)):
        ordered = list(summary_by_tariff.keys())
    else:
        ordered = list(TARIFF_NAMES)
    with_rows = [t for t in ordered if t in summary_by_tariff and not summary_by_tariff[t].get("unreadable")]
    unreadable = [t for t in ordered if summary_by_tariff.get(t, {}).get("unreadable")]
    shapes = {(tuple(sorted(summary_by_tariff[t]["classes"])), summary_by_tariff[t]["unclassified"])
              for t in with_rows}
    uniform = len(with_rows) == len(ordered) and len(shapes) == 1 and not unreadable and bool(ordered)
    if uniform:
        head = ("В плане первого месяца по всем тарифам есть "
                + _join(_present_kinds(summary_by_tariff[with_rows[0]])))
    else:
        parts = [f'по тарифу "{labels.get(t, t)}" - {_join(_present_kinds(summary_by_tariff[t]))}'
                 if t in with_rows else
                 f'по тарифу "{labels.get(t, t)}" - {MISSING_TEXT}' if t in unreadable else
                 f'по тарифу "{labels.get(t, t)}" ссылок нет' for t in ordered]
        head = "В плане первого месяца " + "; ".join(parts)
    tail = ""
    known = all(not summary_by_tariff[t]["unclassified"]
                and all(c in _ANCHOR_PRESENT for c in summary_by_tariff[t]["classes"]) for t in with_rows)
    if known and not unreadable:
        absent = [_ANCHOR_ABSENT[c] for c in ANCHOR_CLASS_ORDER
                  if all(c not in summary_by_tariff[t]["classes"] for t in with_rows)]
        if absent:
            tail = "; " + _join(absent) + (" нет" if uniform else " нет ни в одном тарифе")
    return f"{head}{tail}. {ANCHOR_PLAN_SCOPE}"


def _currency_display(facts: Mapping[str, Mapping[str, Any]]) -> str:
    fact = facts.get("currency") or {}
    display = str(fact.get("display") or "").strip()
    return "" if display in ("", "н/д") else display


def _render_nonspam_clause(label: str, availability: str, display: str) -> str:
    if availability == "missing":
        return f"{label} - {MISSING_TEXT}."
    if availability == "unavailable":
        return f"{label} - {UNAVAILABLE_TEXT}."
    return f"{label} - {display} ({EXACT_POPULATION_NOTE})."


def _dynamic_fact_label(fact_id: str, tier_labels: Mapping[str, str] | None = None) -> str:
    if fact_id in FACT_LABELS:
        return FACT_LABELS[fact_id]
    if fact_id.startswith("budget_"):
        tid = fact_id.removeprefix("budget_")
        label = (tier_labels or {}).get(tid) or TARIFF_NAMES.get(tid) or tid.replace("_", " ").title()
        return f'Месячный бюджет по тарифу "{label}"'
    if fact_id.startswith("links_"):
        tid = fact_id.removeprefix("links_")
        label = (tier_labels or {}).get(tid) or TARIFF_NAMES.get(tid) or tid.replace("_", " ").title()
        return f'Ссылок в первый месяц по тарифу "{label}"'
    return fact_id


def render_clause(
    fact: Mapping[str, Any],
    facts: Mapping[str, Mapping[str, Any]],
    *,
    tier_labels: Mapping[str, str] | None = None,
) -> str:
    """Return the code-owned sentence for one fact. Never returns a bare number."""
    fact_id = str(fact.get("id") or "")
    if fact_id == "anomalous_count":
        return anomalous_competitors_sentence(str(fact.get("display") or ""))
    label = _dynamic_fact_label(fact_id, tier_labels)
    availability = str(fact.get("availability") or "")
    display = str(fact.get("display") or "")

    if fact_id in {"client_rd_non_spam", "avg_rd_non_spam"}:
        return _render_nonspam_clause(label, availability, display)

    if availability == "missing" or display == "н/д":
        return f"{label} - {MISSING_TEXT}."
    if availability == "unavailable":
        body = display if display and display != "н/д" else UNAVAILABLE_TEXT
        return f"{label} - {body}."

    if str(fact.get("unit") or "") in TARIFF_TABLE_UNITS:
        return f"{label} - {TARIFF_TABLE_REFERENCE}."
    body = display
    if fact.get("unit") == "money":
        currency = _currency_display(facts)
        if currency:
            body = f"{display} {currency}"
    sentence = f"{label} - {body}"
    if availability == "sample":
        sentence = f"{sentence} ({SAMPLE_NOTE})"
    elif availability == "exact_population":
        sentence = f"{sentence} ({EXACT_POPULATION_NOTE})"
    return f"{sentence}."


def render_clauses(facts: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
    """Code-owned sentence for every fact in the packet, keyed by fact id."""
    return {
        fact_id: render_clause(fact, facts) for fact_id, fact in facts.items()
    }
