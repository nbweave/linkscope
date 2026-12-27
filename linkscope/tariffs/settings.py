"""Parse and normalize tariff settings with optional TierProfile support."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Mapping

from linkscope.tariffs.assembly import StrongCompetitorPolicy, parse_geo, parse_vertical
from linkscope.tariffs.constants import (
    DEFAULT_HORIZON,
    DEFAULT_K,
    G_BASIS_AUTO,
    HEAVY_VERTICALS,
    HEAVY_VERTICAL_HORIZON,
    NATURE_CAP_RATE,
)
from linkscope.tariffs.models import TariffSettings, TariffsInputError
from linkscope.tariffs.profiles import (
    DEFAULT_PROFILE,
    TierProfile,
    TierProfileError,
    load_tier_profile,
)
from linkscope.tariffs.support import (
    budget_from_mapping,
    exact_tariff_targets,
    geo_from_mapping,
    money,
    optional_money,
    positive_money,
    require_k,
)


def _resolve_profile(settings: Mapping[str, Any]) -> TierProfile | None:
    raw = (
        settings.get("tier_profile")
        or settings.get("tiers_config")
        or settings.get("profile")
    )
    if raw is None:
        return None
    try:
        return load_tier_profile(raw)
    except TierProfileError as exc:
        raise TariffsInputError(str(exc)) from exc


def parse_settings(settings: Mapping[str, Any] | TariffSettings) -> TariffSettings:
    if isinstance(settings, TariffSettings):
        return _validate_settings(settings)

    profile = _resolve_profile(settings)
    vertical_raw = settings.get("vertical")
    geo_raw = geo_from_mapping(settings)

    if profile is not None and profile is not DEFAULT_PROFILE:
        if geo_raw is None:
            geo: Any = next(iter(profile.markets), profile.id)
        else:
            resolved_market = profile.resolve_market_key(geo_raw)
            if profile.markets and resolved_market not in profile.markets:
                raise TariffsInputError(
                    f"unknown market {geo_raw!r} for profile {profile.id!r}; "
                    f"expected one of {sorted(profile.markets)}"
                )
            geo = resolved_market or geo_raw

        pricing = profile.pricing_for_market(str(geo))
        if vertical_raw is None:
            if pricing.outreach_by_vertical and "default" not in pricing.outreach_by_vertical:
                vertical: Any = parse_vertical(vertical_raw)
            else:
                vertical = "default"
        else:
            v_str = str(vertical_raw).strip().lower()
            if (
                not pricing.outreach_by_vertical
                or v_str in pricing.outreach_by_vertical
                or "default" in pricing.outreach_by_vertical
            ):
                vertical = v_str
            else:
                vertical = parse_vertical(vertical_raw)
    else:
        if geo_raw is None:
            raise TariffsInputError("geo / geography.price_geo is required")
        geo = parse_geo(geo_raw)
        vertical = parse_vertical(vertical_raw)

    policy_default_k = profile.volume_policy.retention_rate_k if profile is not None else DEFAULT_K
    policy_default_cap = (
        profile.volume_policy.nature_cap_rate if profile is not None else NATURE_CAP_RATE
    )

    k = money(settings["k"]) if "k" in settings and settings["k"] is not None else policy_default_k
    require_k(k)

    horizon = settings.get("horizon_months", settings.get("N"))
    if horizon is not None:
        horizon = int(horizon)
        if horizon < 1:
            raise TariffsInputError(f"horizon_months must be >= 1, got {horizon}")

    try:
        budget, budget_ccy, budget_period = budget_from_mapping(settings)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise TariffsInputError(
            "client_budget.amount must be a positive finite number"
        ) from exc
    currency = settings.get("currency")
    if currency is not None:
        currency = str(currency).strip().upper()

    g_basis = str(settings.get("g_basis") or settings.get("G_basis") or G_BASIS_AUTO)
    rate = settings.get("nature_cap_rate", policy_default_cap)
    excluded = settings.get("excluded_link_types") or ()
    policy = settings.get("strong_competitor_policy")
    if policy is not None and not isinstance(policy, StrongCompetitorPolicy):
        policy = StrongCompetitorPolicy(
            threshold=optional_money(
                policy.get("threshold") if isinstance(policy, Mapping) else None
            ),
            raised_minimum=optional_money(
                policy.get("raised_minimum") if isinstance(policy, Mapping) else None
            ),
        )

    geo_obj = settings.get("geography") if isinstance(settings.get("geography"), Mapping) else {}
    return _validate_settings(TariffSettings(
        geo=geo,
        vertical=vertical,
        k=k,
        horizon_months=horizon,
        monotonicity=bool(settings.get("monotonicity", True)),
        client_budget=budget,
        client_budget_currency=budget_ccy,
        client_budget_period=budget_period,
        tariff_targets=settings.get("tariff_targets"),
        currency=currency,
        g_basis=g_basis,
        nature_cap_rate=money(rate),
        competitor_strength=optional_money(settings.get("competitor_strength")),
        strong_competitor_policy=policy,
        shares=settings.get("shares"),
        excluded_link_types=tuple(str(item) for item in excluded),
        country_code=geo_obj.get("country_code") if isinstance(geo_obj, Mapping) else settings.get("country_code"),
        region=geo_obj.get("region") if isinstance(geo_obj, Mapping) else settings.get("region"),
        language_code=geo_obj.get("language_code") if isinstance(geo_obj, Mapping) else settings.get("language_code"),
        tier_profile=profile,
    ))


def _validate_settings(settings: TariffSettings) -> TariffSettings:
    require_k(settings.k)
    budget = settings.client_budget
    if budget is not None:
        budget = positive_money(budget, "client_budget.amount")
    if settings.client_budget_period != "month":
        raise TariffsInputError("client_budget.period must be 'month'")
    currency = settings.client_budget_currency
    if currency is not None:
        currency = str(currency).strip().upper()
    tier_order = (
        settings.tier_profile.tier_order if settings.tier_profile is not None else None
    )
    return replace(
        settings,
        client_budget=budget,
        client_budget_currency=currency,
        tariff_targets=exact_tariff_targets(settings.tariff_targets, tier_order=tier_order),
    )


def requested_horizon(settings: TariffSettings) -> int:
    """Resolve target horizon in months using active profile volume policy."""
    if settings.horizon_months is not None:
        return settings.horizon_months
    vertical_val = (
        settings.vertical.value
        if isinstance(settings.vertical, Enum)
        else str(settings.vertical).strip().lower()
    )
    if settings.tier_profile is not None:
        vp = settings.tier_profile.volume_policy
        if vertical_val in vp.heavy_verticals:
            return vp.heavy_vertical_horizon_months
        return vp.default_horizon_months
    if settings.vertical in HEAVY_VERTICALS or vertical_val == "high_competition":
        return HEAVY_VERTICAL_HORIZON
    return DEFAULT_HORIZON


def dataclass_replace_k(settings: TariffSettings, k: Decimal) -> TariffSettings:
    require_k(k)
    return replace(settings, k=k)


def dataclass_replace_shares(
    settings: TariffSettings,
    shares: Mapping[str, Decimal | int | float | str],
) -> TariffSettings:
    return replace(settings, shares=shares)
