"""Orchestrate the tariff pipeline behind the stable public facade."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, Mapping, Sequence
from uuid import uuid4

from linkscope.tariffs.assembly import (
    TariffOrderError,
    TariffSet,
    assemble_tariffs_for_receivers,
)
from linkscope.tariffs.constants import SCHEMA_TO_ASSEMBLY
from linkscope.tariffs.document import assembly_diagnostics, build_document, result_status
from linkscope.tariffs.models import (
    CurrencyMismatchError,
    TariffResult,
    TariffSettings,
    TariffsInputError,
)
from linkscope.tariffs.prices import CURRENCY, PricesError
from linkscope.tariffs.profiles import DEFAULT_PROFILE, TierProfile
from linkscope.tariffs.provenance import target_input_sha256
from linkscope.tariffs.settings import (
    dataclass_replace_k,
    dataclass_replace_shares,
    parse_settings,
)
from linkscope.tariffs.shares import purchase_receivers, withhold_articles
from linkscope.tariffs.support import money
from linkscope.tariffs.targets import money_targets
from linkscope.tariffs.volume import volume_and_shares


def _enum_str(value: Enum | str) -> str:
    return str(value.value) if isinstance(value, Enum) else str(value)


def compute_tariffs(
    analysis: Mapping[str, Any],
    settings: Mapping[str, Any] | TariffSettings,
    *,
    run_id: str | None = None,
    produced_at: datetime | None = None,
    k: Decimal | int | float | str | None = None,
    shares: Mapping[str, Decimal | int | float | str] | None = None,
    article_query_available: bool = True,
) -> TariffResult:
    """Compute tariffs.json from analysis.json and launch/profile settings."""
    parsed = parse_settings(settings)
    if k is not None:
        parsed = dataclass_replace_k(parsed, money(k))
    if shares is not None:
        parsed = dataclass_replace_shares(parsed, shares)
    return _compute(
        analysis,
        parsed,
        run_id=run_id,
        produced_at=produced_at,
        article_query_available=article_query_available,
    )


def _compute(
    analysis: Mapping[str, Any],
    settings: TariffSettings,
    *,
    run_id: str | None,
    produced_at: datetime | None,
    article_query_available: bool,
) -> TariffResult:
    # Resolve assembly dependencies through the facade at call time for compatibility.
    from linkscope.modules import tariffs as facade

    profile: TierProfile = settings.tier_profile or DEFAULT_PROFILE
    use_custom_profile = settings.tier_profile is not None and settings.tier_profile is not DEFAULT_PROFILE
    geo = settings.geo
    vertical = settings.vertical
    geo_val = _enum_str(geo)
    vertical_val = _enum_str(vertical)

    pricing_table = profile.pricing_for_market(geo_val)
    expected_ccy = pricing_table.currency if use_custom_profile else CURRENCY.get(geo_val, pricing_table.currency)

    if settings.currency is not None and settings.currency != expected_ccy:
        raise CurrencyMismatchError(
            f"launch currency {settings.currency} != market currency {expected_ccy}; no FX conversion"
        )
    if (
        settings.client_budget is not None
        and settings.client_budget_currency is not None
        and settings.client_budget_currency != expected_ccy
    ):
        raise CurrencyMismatchError(
            f"client budget currency {settings.client_budget_currency} "
            f"!= market currency {expected_ccy}; no FX conversion"
        )

    volume, diagnostics, resolved_shares = volume_and_shares(analysis, settings)

    if use_custom_profile:
        prices = pricing_table.prices_for_vertical(vertical_val)
        custom_prices: Mapping[str, Decimal] | None = prices
    else:
        prices = facade.price_list(geo, vertical)
        custom_prices = None

    assembly_shares, adjustments = (
        (resolved_shares, ())
        if article_query_available
        else withhold_articles(resolved_shares, prices, settings.excluded_link_types)
    )
    receivers = (
        purchase_receivers(assembly_shares, prices, settings.excluded_link_types)
        if adjustments
        else None
    )

    if use_custom_profile:
        floor = facade.geo_floor(
            geo,
            competitor_strength=settings.competitor_strength,
            policy=settings.strong_competitor_policy,
            base_floor=pricing_table.min_budget,
        )
    else:
        floor = facade.geo_floor(
            geo,
            competitor_strength=settings.competitor_strength,
            policy=settings.strong_competitor_policy,
        )

    targets, money_diags = money_targets(
        volume,
        geo=geo,
        vertical=vertical,
        shares=resolved_shares,
        floor=floor,
        client_budget=settings.client_budget,
        exact_targets=settings.tariff_targets,
        price_list_fn=facade.price_list,
        assemble_basket_fn=facade.assemble_basket,
        profile=profile,
        custom_prices=custom_prices,
        currency=expected_ccy,
    )
    diagnostics = diagnostics + money_diags

    named = dict(targets.by_tier)
    active_order: Sequence[str] | None = profile.tier_order

    try:
        if receivers is None:
            if use_custom_profile:
                tariff_set = facade.assemble_tariffs(
                    named,
                    geo,
                    vertical,
                    assembly_shares,
                    monotonicity=settings.monotonicity,
                    custom_prices=custom_prices,
                    currency=expected_ccy,
                    tier_order=active_order,
                )
            else:
                tariff_set = facade.assemble_tariffs(
                    named,
                    geo,
                    vertical,
                    assembly_shares,
                    monotonicity=settings.monotonicity,
                )
        else:
            tariff_set = assemble_tariffs_for_receivers(
                named,
                geo,
                vertical,
                assembly_shares,
                receivers,
                monotonicity=settings.monotonicity,
                custom_prices=custom_prices,
                currency=expected_ccy,
                tier_order=active_order,
            )
    except (PricesError, TariffOrderError) as exc:
        raise TariffsInputError(str(exc)) from exc

    _require_legal_receivers(tariff_set, adjustments, receivers)
    diagnostics = diagnostics + assembly_diagnostics(tariff_set)
    status = result_status(diagnostics, settings.monotonicity)
    document = build_document(
        tariff_set,
        volume,
        settings,
        shares=assembly_shares,
        prices=prices,
        diagnostics=diagnostics,
        purchase_adjustments=adjustments,
        target_mapping=_target_mapping(settings, profile),
        run_id=run_id or uuid4().hex,
        produced_at=produced_at or datetime.now(timezone.utc),
        profile=profile,
        pricing_table=pricing_table,
    )
    return TariffResult(
        document=document,
        volume=volume,
        targets=targets,
        tariff_set=tariff_set,
        status=status,
        diagnostics=diagnostics,
        shares=assembly_shares,
    )


def _require_legal_receivers(
    tariff_set: TariffSet,
    adjustments: Sequence[Mapping[str, Any]],
    receivers: frozenset[str] | None,
) -> None:
    """Verify withheld or disallowed link types never enter any assembled basket."""
    withheld = {SCHEMA_TO_ASSEMBLY[item["type"]] for item in adjustments}
    for name, basket in tariff_set.tariffs.items():
        for key in withheld:
            if basket.qty(key):
                raise RuntimeError(f"withheld type {key} reached the {name} basket")
        if receivers is None:
            continue
        for key, count in basket.quantities.items():
            if count and key not in receivers:
                raise RuntimeError(f"illegal receiver {key} reached the {name} basket")


def _target_mapping(settings: TariffSettings, profile: TierProfile) -> dict[str, Any]:
    if settings.tariff_targets is not None:
        return {
            "mode": "operator_exact",
            "complete": True,
            "target_input_sha256": target_input_sha256(
                settings.tariff_targets, tier_order=profile.tier_order
            ),
            "delivery_authority": True,
            "unresolved_decisions": [],
        }
    return {
        "mode": "competitor_proposal",
        "complete": False,
        "target_input_sha256": None,
        "delivery_authority": False,
        "unresolved_decisions": [],
    }
