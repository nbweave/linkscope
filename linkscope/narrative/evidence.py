# -*- coding: utf-8 -*-
"""Typed narrative evidence packet. Evidence is untrusted data, never instructions."""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Mapping

from linkscope.modules.texts import collect_named_values, format_named_value
from linkscope.narrative.clauses import anchor_plan_sentence, render_clause
from linkscope.narrative.errors import NarrativeValidationError
from linkscope.narrative.constants import (
    COUNTABLE_UNITS,
    EVIDENCE_SCHEMA_VERSION,
    TARIFF_IDS,
)
from linkscope.tariffs.profiles import tier_metadata

ZERO_TRAFFIC_RATIO_DISPLAY = "не рассчитывается от нулевого текущего значения"
UNDEFINED_RATIO_DISPLAY = "недоступно"


@dataclass(frozen=True)
class FactSpec:
    id: str
    owning_stage: str
    subject: str
    unit: str
    blocks: tuple[str, ...]
    provenance: str


FROZEN_FACTS: tuple[FactSpec, ...] = (
    FactSpec(
        "domain", "analyze", "client", "domain", ("resume",), "analysis.client.domain"
    ),
    FactSpec(
        "client_rd",
        "analyze",
        "client",
        "referring_domains",
        ("gap",),
        "analysis.client.metrics.referring_domains",
    ),
    FactSpec(
        "avg_rd",
        "analyze",
        "competitors_average",
        "referring_domains",
        ("gap",),
        "analysis.averages.referring_domains",
    ),
    FactSpec(
        "client_rd_non_spam", "analyze", "client", "referring_domains", ("gap",),
        "analysis.client.metrics.referring_domains_non_spam",
    ),
    FactSpec(
        "avg_rd_non_spam", "analyze", "competitors_average", "referring_domains", ("gap",),
        "analysis.averages.referring_domains_non_spam",
    ),
    FactSpec(
        "donors_gap",
        "analyze",
        "gap",
        "referring_domains",
        ("gap",),
        "analysis.gaps.referring_domains",
    ),
    FactSpec(
        "client_traffic",
        "analyze",
        "client",
        "url_traffic",
        ("resume", "gap"),
        "analysis.client.metrics.url_traffic",
    ),
    FactSpec(
        "avg_traffic",
        "analyze",
        "competitors_average",
        "url_traffic",
        ("resume", "gap"),
        "analysis.averages.url_traffic",
    ),
    FactSpec(
        "traffic_gap",
        "analyze",
        "gap",
        "url_traffic",
        ("gap",),
        "analysis.gaps.url_traffic",
    ),
    FactSpec(
        # Initial/base ratio only; displayed monthly maxima are not in this
        # closed fact set and must never be inferred by the narrative author.
        "potential_ratio",
        "forecast",
        "client",
        "ratio",
        ("risk",),
        "forecast.potential_ratio",
    ),
    FactSpec(
        "anomalous_count",
        "analyze",
        "competitors",
        "count",
        ("gap",),
        "analysis.competitors.anomalous",
    ),
    FactSpec(
        "currency",
        "tariffs",
        "run",
        "currency",
        ("budget",),
        "tariffs.settings.currency",
    ),
    FactSpec(
        "budget_starter",
        "tariffs",
        "tariff:starter",
        "money",
        ("budget", "recommendations"),
        "tariffs.tariffs.starter.total",
    ),
    FactSpec(
        "budget_standard",
        "tariffs",
        "tariff:standard",
        "money",
        ("budget", "recommendations"),
        "tariffs.tariffs.standard.total",
    ),
    FactSpec(
        "budget_growth",
        "tariffs",
        "tariff:growth",
        "money",
        ("budget", "recommendations"),
        "tariffs.tariffs.growth.total",
    ),
    FactSpec(
        "budget_scale",
        "tariffs",
        "tariff:scale",
        "money",
        ("budget", "recommendations"),
        "tariffs.tariffs.scale.total",
    ),
    FactSpec(
        "links_starter",
        "plan",
        "tariff:starter",
        "links",
        ("budget", "recommendations"),
        "plan.first_month.starter",
    ),
    FactSpec(
        "links_standard",
        "plan",
        "tariff:standard",
        "links",
        ("budget", "recommendations"),
        "plan.first_month.standard",
    ),
    FactSpec(
        "links_growth",
        "plan",
        "tariff:growth",
        "links",
        ("budget", "recommendations"),
        "plan.first_month.growth",
    ),
    FactSpec(
        "links_scale",
        "plan",
        "tariff:scale",
        "links",
        ("budget", "recommendations"),
        "plan.first_month.scale",
    ),
)

FACT_BY_ID: dict[str, FactSpec] = {spec.id: spec for spec in FROZEN_FACTS}
NONSPAM_FACT_IDS = frozenset({"client_rd_non_spam", "avg_rd_non_spam"})


def _validate_nonspam_source(raw: Any) -> None:
    """Read only the canonical population metric, never sample donor flags."""
    if raw is None:
        return
    if not isinstance(raw, Mapping) or type(raw.get("available")) is not bool:
        raise NarrativeValidationError("non_spam evidence requires a metric mapping")
    if raw.get("basis") not in (None, "exact_population"):
        raise NarrativeValidationError("non_spam evidence cannot use a sample or unknown basis")
    if not raw["available"]:
        return
    value = raw.get("value")
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or (isinstance(value, float) and not math.isfinite(value)) or value < 0):
        raise NarrativeValidationError("non_spam evidence requires a finite nonnegative number")


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _json_scalar(value: Any) -> Any:
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        rendered = format_named_value(value)
        if rendered in {"н/д", "NaN"}:
            return None
        return float(value) if "." in format(value, "f") else int(value)
    return None


def _is_numeric_zero(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, (int, float, Decimal)):
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return False
        return math.isfinite(number) and number == 0.0
    return False


def _unwrap_metric(raw: Any) -> tuple[Any, str | None, bool | None]:
    """Return (value, basis, present_flag). present_flag None means the field is absent."""
    if raw is None:
        return None, None, None
    if isinstance(raw, Mapping):
        basis = raw.get("basis") if isinstance(raw.get("basis"), str) else None
        if raw.get("available") is False:
            return None, basis, False
        if "value" in raw:
            return raw.get("value"), basis, True
        return None, basis, False
    return raw, None, True


def _client_metrics(analysis: Mapping[str, Any]) -> Mapping[str, Any]:
    return _mapping(_mapping(analysis.get("client")).get("metrics"))


def _links_raw(tariffs: Mapping[str, Any], plan: Mapping[str, Any], tariff_id: str) -> Any:
    block = _mapping(_mapping(tariffs.get("tariffs")).get(tariff_id))
    qty = block.get("quantities")
    if isinstance(qty, Mapping) and qty:
        return sum(int(item or 0) for item in qty.values())
    rows = _mapping(_mapping(plan.get("first_month")).get(tariff_id)).get("rows") or []
    if not isinstance(rows, list) or not rows:
        return None
    return sum(int(_mapping(row).get("quantity") or 0) for row in rows)


def _anomalous_raw(analysis: Mapping[str, Any]) -> int:
    competitors = analysis.get("competitors")
    if not isinstance(competitors, list):
        return 0
    return sum(
        1
        for item in competitors
        if isinstance(item, Mapping) and item.get("anomalous") is True
    )


def _locate_analysis(spec: FactSpec, analysis: Mapping[str, Any]) -> Any:
    locators = {
        "domain": lambda: _mapping(analysis.get("client")).get("domain"),
        "client_rd": lambda: _client_metrics(analysis).get("referring_domains"),
        "avg_rd": lambda: _mapping(analysis.get("averages")).get("referring_domains"),
        "client_rd_non_spam": lambda: _client_metrics(analysis).get("referring_domains_non_spam"),
        "avg_rd_non_spam": lambda: _mapping(analysis.get("averages")).get("referring_domains_non_spam"),
        "donors_gap": lambda: _mapping(analysis.get("gaps")).get("referring_domains"),
        "client_traffic": lambda: _client_metrics(analysis).get("url_traffic"),
        "avg_traffic": lambda: _mapping(analysis.get("averages")).get("url_traffic"),
        "traffic_gap": lambda: _mapping(analysis.get("gaps")).get("url_traffic"),
        "anomalous_count": lambda: _anomalous_raw(analysis),
    }
    getter = locators.get(spec.id)
    return getter() if getter is not None else None


def _locate_raw(
    spec: FactSpec,
    analysis: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    forecast: Mapping[str, Any],
    plan: Mapping[str, Any],
    named: Mapping[str, str],
) -> Any:
    if spec.owning_stage == "analyze":
        return _locate_analysis(spec, analysis)
    if spec.id == "potential_ratio":
        return forecast.get("potential_ratio")
    if spec.id == "currency":
        return named.get("currency")
    if spec.id.startswith("budget_"):
        tariff_id = spec.id.removeprefix("budget_")
        return _mapping(_mapping(tariffs.get("tariffs")).get(tariff_id)).get("total")
    if spec.id.startswith("links_"):
        return _links_raw(tariffs, plan, spec.id.removeprefix("links_"))
    return None


def _ratio_availability(display: str) -> str | None:
    if display == ZERO_TRAFFIC_RATIO_DISPLAY:
        return "unavailable"
    if display == UNDEFINED_RATIO_DISPLAY:
        return "missing"
    return None


def _present_value(spec: FactSpec, raw: Any, display: str) -> tuple[Any, str | None, bool | None]:
    value, basis, present = _unwrap_metric(raw)
    if spec.id == "currency":
        return display or None, basis, True if display else None
    if spec.id == "anomalous_count":
        return raw, basis, True
    return value, basis, present


def _measured_availability(unit: str, value: Any, basis: str | None) -> str:
    if _is_numeric_zero(value) and unit in COUNTABLE_UNITS:
        return "zero"
    if basis == "sample":
        return "sample"
    if basis == "exact_population":
        return "exact_population"
    return "available"


def _classify_availability(spec: FactSpec, raw: Any, display: str) -> str:
    if spec.id == "potential_ratio":
        special = _ratio_availability(display)
        if special is not None:
            return special
    value, basis, present = _present_value(spec, raw, display)
    if present is None:
        return "missing"
    if present is False:
        return "unavailable"
    return _measured_availability(spec.unit, value, basis)


def _horizon(plan: Mapping[str, Any], tariffs: Mapping[str, Any]) -> Any:
    for src in (plan.get("settings"), tariffs.get("settings")):
        settings = _mapping(src)
        if "horizon_months" in settings:
            return settings.get("horizon_months")
        if "horizon" in settings:
            return settings.get("horizon")
    return None


def _plan_tier_ids(plan: Mapping[str, Any], tariffs: Mapping[str, Any] | None = None) -> tuple[str, ...]:
    if tariffs is not None:
        return tier_metadata(tariffs).tier_order
    first = _mapping(plan.get("first_month"))
    if first:
        keys = tuple(str(k) for k in first.keys())
        if set(keys).issubset(set(TARIFF_IDS)):
            return TARIFF_IDS
        return keys
    return TARIFF_IDS


def _fact_specs_for_tiers(tier_order: tuple[str, ...]) -> tuple[FactSpec, ...]:
    base = tuple(
        spec for spec in FROZEN_FACTS
        if not spec.id.startswith("budget_") and not spec.id.startswith("links_")
    )
    budgets = tuple(
        FactSpec(
            f"budget_{tid}",
            "tariffs",
            f"tariff:{tid}",
            "money",
            ("budget", "recommendations"),
            f"tariffs.tariffs.{tid}.total",
        )
        for tid in tier_order
    )
    links = tuple(
        FactSpec(
            f"links_{tid}",
            "plan",
            f"tariff:{tid}",
            "links",
            ("budget", "recommendations"),
            f"plan.first_month.{tid}",
        )
        for tid in tier_order
    )
    return base + budgets + links


def _first_month_urls(plan: Mapping[str, Any], tariffs: Mapping[str, Any] | None = None) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()
    first = _mapping(plan.get("first_month"))
    for tariff_id in _plan_tier_ids(plan, tariffs):
        rows = _mapping(first.get(tariff_id)).get("rows") or []
        if not isinstance(rows, list):
            continue
        for row in rows:
            url = _mapping(row).get("url")
            if isinstance(url, str) and url and url not in seen:
                seen.add(url)
                urls.append(url)
    return urls


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) else None


def anchor_allocation(plan: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Every allocated first-month link row in a canonical order: tariff, page,
    anchor text, anchor class, link type and quantity."""
    rows: list[dict[str, Any]] = []
    first = _mapping(plan.get("first_month"))
    for tariff_id in _plan_tier_ids(plan):
        tariff_rows = _mapping(first.get(tariff_id)).get("rows")
        for raw in tariff_rows if isinstance(tariff_rows, list) else []:
            row = _mapping(raw)
            rows.append({
                "tariff": tariff_id,
                "url": _text(row.get("url")),
                "anchor": _text(row.get("anchor")),
                "anchor_class": _text(row.get("anchor_class")),
                "link_type": _text(row.get("link_type")),
                "quantity": _number(row.get("quantity")),
            })
    return sorted(rows, key=lambda row: json.dumps(row, ensure_ascii=False, sort_keys=True))


def _anchor_summary(plan: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Per tariff with allocated links (quantity above zero): its anchor classes, and
    whether some allocated rows carry no class."""
    summary: dict[str, dict[str, Any]] = {}
    first = _mapping(plan.get("first_month"))
    for tariff_id in _plan_tier_ids(plan):
        rows = _mapping(first.get(tariff_id)).get("rows")
        if not isinstance(rows, list):
            summary[tariff_id] = {"classes": set(), "unclassified": False, "unreadable": True}
    for row in anchor_allocation(plan):
        quantity = row["quantity"]
        if row["tariff"] in summary and summary[row["tariff"]].get("unreadable"):
            continue
        if quantity is None:
            summary[row["tariff"]] = {"classes": set(), "unclassified": False, "unreadable": True}
            continue
        if quantity <= 0:
            continue
        entry = summary.setdefault(row["tariff"], {"classes": set(), "unclassified": False})
        if row["anchor_class"]:
            entry["classes"].add(row["anchor_class"])
        else:
            entry["unclassified"] = True
    return summary


def plan_anchor_sha256(plan: Mapping[str, Any]) -> str:
    """Private handoff binding to the allocated anchors."""
    canonical = json.dumps(anchor_allocation(plan), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_plan_identity(
    plan: Mapping[str, Any],
    tariffs: Mapping[str, Any],
) -> dict[str, Any]:
    tier_order = _plan_tier_ids(plan, tariffs)
    return {
        "first_month_page_urls": sorted(_first_month_urls(plan, tariffs)),
        "horizon": _horizon(plan, tariffs),
        "tariff_ids": list(tier_order),
    }


_LONG_FRACTION = re.compile(r"(-?[0-9]+),([0-9]{3,})")
_DISPLAY_STEP = Decimal("0.01")


def _display_precision(display: Any) -> Any:
    if not isinstance(display, str):
        return display
    match = _LONG_FRACTION.fullmatch(display)
    if match is None:
        return display
    exact = Decimal(f"{match[1]}.{match[2]}")
    rounded = exact.quantize(_DISPLAY_STEP, rounding=ROUND_HALF_UP)
    if rounded == 0 and exact != 0:
        return display
    text = format(rounded, "f").rstrip("0").rstrip(".")
    return text.replace(".", ",")


def build_evidence_packet(
    analysis: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    forecast: Mapping[str, Any],
    plan: Mapping[str, Any],
    *,
    run_id: str,
) -> dict[str, Any]:
    """Facts needed for prose. Does not copy dumps, credentials or headers."""
    for fact_id in NONSPAM_FACT_IDS:
        _validate_nonspam_source(_locate_analysis(FACT_BY_ID[fact_id], analysis))
    meta = tier_metadata(tariffs)
    specs = _fact_specs_for_tiers(meta.tier_order)
    named = collect_named_values(analysis, tariffs, forecast, plan)
    facts: list[dict[str, Any]] = []
    for spec in specs:
        raw = _locate_raw(spec, analysis, tariffs, forecast, plan, named)
        display = named.get(spec.id, format_named_value(raw))
        if spec.unit == "money":
            display = _display_precision(display)
        if spec.id == "anomalous_count":
            display = named.get("anomalous_domains", "")
        value, _basis, present = _unwrap_metric(raw)
        if spec.id in NONSPAM_FACT_IDS and present is not True:
            display = "н/д"
        if spec.id in {"currency", "domain"} and isinstance(display, str) and display != "н/д":
            value = display
        elif spec.id == "anomalous_count":
            value = raw
        elif present is False or present is None:
            value = None
        availability = _classify_availability(spec, raw, display)
        facts.append(
            {
                "id": spec.id,
                "owning_stage": spec.owning_stage,
                "subject": spec.subject,
                "unit": spec.unit,
                "blocks": list(spec.blocks),
                "availability": availability,
                "provenance": spec.provenance,
                "value": _json_scalar(value),
                "display": display,
            }
        )
    by_id = {str(item["id"]): item for item in facts}
    for item in facts:
        item["clause"] = render_clause(item, by_id, tier_labels=meta.tier_labels)
    return {
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "run_id": run_id,
        "facts": facts,
        "plan_identity": build_plan_identity(plan, tariffs),
    }


def facts_by_id(packet: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    items = packet.get("facts") or []
    if isinstance(items, Mapping):
        return {str(key): value for key, value in items.items() if isinstance(value, Mapping)}
    result: dict[str, Mapping[str, Any]] = {}
    if isinstance(items, list):
        for item in items:
            if isinstance(item, Mapping) and item.get("id"):
                result[str(item["id"])] = item
    return result


def anchor_plan_text(plan: Mapping[str, Any]) -> str | None:
    """The code-owned sentence on the allocated first-month anchors."""
    summary = _anchor_summary(plan)
    if not any(entry["classes"] for entry in summary.values() if not entry.get("unreadable")):
        return None
    return anchor_plan_sentence(summary, tier_order=_plan_tier_ids(plan))
