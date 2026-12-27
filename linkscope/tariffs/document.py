"""Adapt assembled baskets to the published tariffs.json contract."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, Mapping, Sequence

from linkscope.constants import PURCHASE_ADJUSTMENTS_FIELD
from linkscope.pipeline.diagnostics import (
    MONOTONICITY_REVIEW_CODE,
    TARIFF_REVIEW_CODES,
)
from linkscope.pipeline.status import DiagnosticCode, ResultStatus
from linkscope.tariffs.assembly import (
    TARIFF_MIX_DEVIATES,
    TARIFF_MONOTONICITY_BROKEN,
    Basket,
    TariffSet,
)
from linkscope.tariffs.constants import (
    ASSEMBLY_TO_SCHEMA,
    GEO_TO_PRICE_GEO,
    SCHEMA_DIAGNOSTIC_CODES,
    SCHEMA_TO_ASSEMBLY,
    SCHEMA_VERSION,
    TARIFF_TO_SCHEMA,
)
from linkscope.tariffs.models import Diagnostic, TariffSettings, Volume
from linkscope.tariffs.prices import CURRENCY, TYPE_KEYS
from linkscope.tariffs.profiles import (
    DEFAULT_PROFILE,
    PricingTable,
    TierProfile,
    currency_symbol_for,
    profile_sha256,
)
from linkscope.tariffs.support import json_number


def _enum_str(value: Enum | str) -> str:
    return str(value.value) if isinstance(value, Enum) else str(value)


def assembly_diagnostics(tariff_set: TariffSet) -> tuple[Diagnostic, ...]:
    out: list[Diagnostic] = []
    seen: set[tuple[str, str | None]] = set()
    if TARIFF_MONOTONICITY_BROKEN in tariff_set.warnings:
        item = Diagnostic(
            code=DiagnosticCode.TARIFF_MONOTONICITY_BROKEN.value,
            detail="joint monotonic lift could not keep quantities and totals",
        )
        out.append(item)
        seen.add((item.code, None))
    for name, basket in tariff_set.tariffs.items():
        schema_name = TARIFF_TO_SCHEMA.get(name, name)
        if TARIFF_MIX_DEVIATES in basket.warnings:
            key = (DiagnosticCode.TARIFF_MIX_DEVIATES.value, schema_name)
            if key not in seen:
                seen.add(key)
                out.append(
                    Diagnostic(
                        code=DiagnosticCode.TARIFF_MIX_DEVIATES.value,
                        tariff=schema_name,
                        detail="type mix left the target shares by more than 10 pp",
                    )
                )
        if TARIFF_MONOTONICITY_BROKEN in basket.warnings:
            key = (DiagnosticCode.TARIFF_MONOTONICITY_BROKEN.value, schema_name)
            if key not in seen:
                seen.add(key)
                out.append(
                    Diagnostic(
                        code=DiagnosticCode.TARIFF_MONOTONICITY_BROKEN.value,
                        tariff=schema_name,
                    )
                )
    return tuple(out)


def result_status(diagnostics: Sequence[Diagnostic], monotonicity: bool) -> ResultStatus:
    codes = {item.code for item in diagnostics}
    if MONOTONICITY_REVIEW_CODE.value in codes and monotonicity:
        return ResultStatus.REQUIRES_REVIEW
    if any(code.value in codes for code in TARIFF_REVIEW_CODES):
        return ResultStatus.REQUIRES_REVIEW
    if codes:
        return ResultStatus.SUCCESS_WITH_WARNINGS
    return ResultStatus.SUCCESS


def build_document(
    tariff_set: TariffSet,
    volume: Volume,
    settings: TariffSettings,
    *,
    shares: Mapping[str, Decimal],
    prices: Mapping[str, Decimal],
    diagnostics: Sequence[Diagnostic],
    target_mapping: Mapping[str, Any],
    run_id: str,
    produced_at: datetime,
    purchase_adjustments: Sequence[Mapping[str, Any]] = (),
    profile: TierProfile | None = None,
    pricing_table: PricingTable | None = None,
) -> dict[str, Any]:
    active_profile = profile or settings.tier_profile or DEFAULT_PROFILE
    geo_val = _enum_str(settings.geo)
    vertical_val = _enum_str(settings.vertical)

    if pricing_table is not None:
        ccy = pricing_table.currency
        ccy_symbol = currency_symbol_for(ccy, pricing_table.currency_symbol)
    else:
        ccy = tariff_set.currency or CURRENCY.get(geo_val, active_profile.pricing.currency)
        ccy_symbol = currency_symbol_for(ccy)

    price_geo = GEO_TO_PRICE_GEO.get(geo_val, geo_val)
    settings_out: dict[str, Any] = {
        "geography": {"price_geo": price_geo},
        "currency": ccy,
        "vertical": vertical_val,
        "horizon_months": volume.N_requested,
        "monotonicity": settings.monotonicity,
    }
    if settings.country_code:
        settings_out["geography"]["country_code"] = settings.country_code
    if settings.region is not None:
        settings_out["geography"]["region"] = settings.region
    if settings.language_code:
        settings_out["geography"]["language_code"] = settings.language_code
    if settings.client_budget is not None:
        settings_out["client_budget"] = {
            "amount": json_number(settings.client_budget),
            "currency": settings.client_budget_currency or ccy,
            "period": settings.client_budget_period,
        }
    else:
        settings_out["client_budget"] = None
    if settings.excluded_link_types:
        settings_out["excluded_link_types"] = [
            ASSEMBLY_TO_SCHEMA.get(SCHEMA_TO_ASSEMBLY.get(item, item), item)
            for item in settings.excluded_link_types
        ]

    unit_prices = schema_prices(prices)
    tariffs_out: dict[str, Any] = {}
    for tier_id in active_profile.tier_order:
        basket = tariff_set.tariffs.get(tier_id)
        if basket is None:
            # Backward-compatible assembly key lookup (minimal -> minimum, maximal -> maximum).
            for assembly_name, schema_name in TARIFF_TO_SCHEMA.items():
                if schema_name == tier_id and assembly_name in tariff_set.tariffs:
                    basket = tariff_set.tariffs[assembly_name]
                    break
        if basket is not None:
            tariffs_out[tier_id] = tariff_block(basket, volume.k, unit_prices)

    schema_diags = [
        item.as_dict()
        for item in diagnostics
        if item.code in SCHEMA_DIAGNOSTIC_CODES
    ]
    type_proportions = {
        ASSEMBLY_TO_SCHEMA[key]: json_number(shares[key])
        for key in TYPE_KEYS
        if key in shares and key in ASSEMBLY_TO_SCHEMA
    }
    produced = produced_at
    if produced.tzinfo is None:
        produced = produced.replace(tzinfo=timezone.utc)
    document = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "produced_at": produced.isoformat(),
        "profile": {
            "id": active_profile.id,
            "name": active_profile.name,
            "sha256": profile_sha256(active_profile),
        },
        "tier_order": list(active_profile.tier_order),
        "tier_labels": dict(active_profile.tier_labels),
        "anchor_tier": active_profile.resolved_anchor_tier,
        "benchmark_tier": active_profile.resolved_benchmark_tier,
        "currency_symbol": ccy_symbol,
        "type_caps": dict(active_profile.type_caps),
        "diagnostics": schema_diags,
        "target_mapping": dict(target_mapping),
        "settings": settings_out,
        "volume": volume.as_dict(),
        "price_list": {
            "currency": ccy,
            "price_geo": price_geo,
            "vertical": vertical_val,
            "unit_prices": unit_prices,
        },
        "type_proportions": type_proportions,
        "tariffs": tariffs_out,
    }
    if purchase_adjustments:
        document[PURCHASE_ADJUSTMENTS_FIELD] = [
            {**item, "withheld_share": json_number(item["withheld_share"])}
            for item in purchase_adjustments
        ]
    return document


def tariff_block(
    basket: Basket,
    k: Decimal,
    unit_prices: Mapping[str, Any],
) -> dict[str, Any]:
    quantities = {
        ASSEMBLY_TO_SCHEMA[key]: int(basket.qty(key))
        for key in TYPE_KEYS
        if key in ASSEMBLY_TO_SCHEMA
    }
    line_totals: dict[str, float | int] = {}
    for assembly_key, schema_key in ASSEMBLY_TO_SCHEMA.items():
        price = basket.prices.get(assembly_key)
        qty = basket.qty(assembly_key)
        if price is None:
            line_totals[schema_key] = 0
        else:
            line_totals[schema_key] = json_number(Decimal(qty) * price)
    n_links = basket.n_links
    in_range = bool(basket.in_tolerance or basket.tolerance_exception)
    return {
        "target_amount": json_number(basket.target),
        "quantities": quantities,
        "unit_prices": dict(unit_prices),
        "line_totals": line_totals,
        "total": json_number(basket.total),
        "in_budget_range": in_range,
        "L": n_links,
        "D_monthly": json_number(Decimal(n_links) * k),
    }


def schema_prices(prices: Mapping[str, Decimal]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for assembly_key, schema_key in ASSEMBLY_TO_SCHEMA.items():
        if assembly_key in prices:
            out[schema_key] = json_number(prices[assembly_key])
        else:
            out[schema_key] = None
    if "pbn" not in prices:
        out["pbn"] = None
    return out
