# -*- coding: utf-8 -*-
"""Pipeline run settings. Form 2.3 / 2.4.

geo and vertical are required. Built-in markets (tier1/tier2/emerging) map
to canonical market IDs in collect_mapping; custom TierProfiles may declare
additional market keys.
domain_ages, indexed_pages, site_structure are injections; without them
collect raises MISSING_* / does not write structure. Live RDAP/sitemap
is attached via transport in settings, not from here.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Mapping, Sequence

from linkscope.constants import (
    MVP_CLASSIFICATION_SAMPLE_LIMIT,
    MVP_ORGANIC_KEYWORDS_LIMIT,
    MVP_TOP_PAGES_LIMIT,
    canon_price_geo,
)
from linkscope.modules.forecast import DEFAULT_GAMMA, ForecastSettings
from linkscope.pipeline._settings_parse import (
    _add_collect_identity as _add_collect_identity,
    _add_collect_sequences as _add_collect_sequences,
    _add_collect_limits as _add_collect_limits,
    _add_collect_input_evidence as _add_collect_input_evidence,
    _add_collect_model_controls as _add_collect_model_controls,
    _normalise_depth_caps as _normalise_depth_caps,
    _tariff_geo_key as _tariff_geo_key,
    _normalise_launch_identity as _normalise_launch_identity,
    _normalise_collection_controls as _normalise_collection_controls,
    _optional_text as _optional_text,
    _optional_code as _optional_code,
    _optional_text_sequence as _optional_text_sequence,
    _optional_positive_int as _optional_positive_int,
    _depth_cap as _depth_cap,
    _exact_nonspam_row_budget as _exact_nonspam_row_budget,
    _depth_or_default as _depth_or_default,
    _budget_fields as _budget_fields,
    _positive_money as _positive_money,
    _tariff_targets as _tariff_targets,
    _optional_int as _optional_int,
)
from linkscope.pipeline.delivery_policy import (
    DEFAULT_DELIVERY_LEVEL,
    normalize_delivery_level,
)
from linkscope.pipeline.stages import PipelineError
from linkscope.tariffs.prices import CURRENCY, MIN_BUDGET
from linkscope.tariffs.profiles import (
    DEFAULT_PROFILE,
    TierProfile,
    TierProfileError,
    load_tier_profile,
)


def _resolve_tier_profile(raw: Any) -> TierProfile | None:
    if raw is None:
        return None
    try:
        return load_tier_profile(raw)
    except TierProfileError as exc:
        raise PipelineError(str(exc)) from exc


@dataclass
class PipelineSettings:
    """Run settings: geo and vertical are required."""

    geo: str
    vertical: str
    currency: str | None = None
    client_budget: float | Decimal | None = None
    horizon: int | None = None
    monotonicity: bool = True
    k: Decimal | float | str | None = None
    gamma: float = DEFAULT_GAMMA
    taxonomy: str = "b501"
    domain_ages: Mapping[str, Any] | None = None
    indexed_pages: Mapping[str, Any] | None = None
    site_structure: Any = None
    shares: Mapping[str, Any] | None = None
    potential_threshold: float | None = None
    g_basis: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    page_checker: Any = None
    page_transport: Any = None
    structure_transport: Any = None
    rdap_transport: Any = None
    delivery_level: str = DEFAULT_DELIVERY_LEVEL
    country_code: str | None = None
    region: str | None = None
    language_code: str | None = None
    priority_pages: Sequence[str] | None = None
    anchor_wishes: Sequence[str] | None = None
    excluded_link_types: Sequence[str] | None = None
    backlink_sample_limit: int | None = MVP_CLASSIFICATION_SAMPLE_LIMIT
    top_pages_limit: int | None = MVP_TOP_PAGES_LIMIT
    organic_keywords_limit: int | None = MVP_ORGANIC_KEYWORDS_LIMIT
    client_budget_currency: str | None = None
    client_budget_period: str = "month"
    tariff_targets: Mapping[str, Any] | None = None
    achievable_mode: str = "if"
    exact_nonspam_row_budget: int = 0
    narrative_mode: str = "off"
    narrative_handoff: str | None = None
    narrative_response: str | None = None
    donor_reads: str | None = None
    classification_mode: str = "off"
    classification_handoff: str | None = None
    tier_profile: TierProfile | None = None

    def _effective_currency(self) -> str:
        if self.currency is not None:
            return str(self.currency).strip().upper()
        if self.tier_profile is not None and self.tier_profile is not DEFAULT_PROFILE:
            return self.tier_profile.pricing_for_market(self.geo).currency
        return default_currency(self.geo)

    def collect_mapping(self) -> dict[str, Any]:
        _validate_extra(self.extra)
        if (
            self.client_budget is not None
            and self.tariff_targets is None
            and normalize_narrative_mode(self.narrative_mode) != "off"
        ):
            from linkscope.pipeline._budget_host_admission import admitted

            if not admitted(self):
                raise PipelineError(
                    "budget-only requires deterministic narrative_mode=off; "
                    "host/fake require complete exact tariff_targets"
                )
        limits = _normalise_depth_caps(
            self.backlink_sample_limit,
            self.top_pages_limit,
            self.organic_keywords_limit,
        )
        currency = self._effective_currency()
        if self.tier_profile is not None and self.tier_profile is not DEFAULT_PROFILE:
            try:
                price_geo = canon_price_geo(self.geo)
            except ValueError:
                price_geo = self.tier_profile.resolve_market_key(self.geo) or str(self.geo).strip().lower()
        else:
            price_geo = canon_price_geo(self.geo)
        out: dict[str, Any] = {
            "geography": {"price_geo": price_geo},
            "geo": price_geo,
            "currency": currency,
            "vertical": self.vertical,
            "monotonicity": bool(self.monotonicity),
        }
        _add_collect_identity(out, self)
        _add_collect_sequences(out, self)
        _add_collect_limits(out, limits)
        _add_collect_input_evidence(out, self, currency)
        _add_collect_model_controls(out, self)
        out.update(self.extra)
        return out

    def tariff_mapping(self) -> dict[str, Any]:
        mapping = self.collect_mapping()
        if self.client_budget is not None:
            mapping["client_budget"] = {
                "amount": self.client_budget,
                "currency": self.client_budget_currency or self._effective_currency(),
                "period": self.client_budget_period,
            }
        if self.tariff_targets is not None:
            mapping["tariff_targets"] = dict(self.tariff_targets)
        if self.k is not None:
            mapping["k"] = self.k
        if self.tier_profile is not None:
            mapping["tier_profile"] = self.tier_profile
        return mapping

    def forecast_settings(self, run_id: str) -> ForecastSettings:
        kwargs: dict[str, Any] = {
            "gamma": float(self.gamma),
            "run_id": run_id,
            "achievable_mode": self.achievable_mode,
        }
        if self.potential_threshold is not None:
            kwargs["potential_threshold"] = float(self.potential_threshold)
        if self.k is not None:
            try:
                kwargs["k_retention"] = float(self.k)
            except (TypeError, ValueError):
                pass
        return ForecastSettings(**kwargs)


def default_currency(geo: str, profile: TierProfile | None = None) -> str:
    if profile is not None and profile is not DEFAULT_PROFILE:
        return profile.pricing_for_market(geo).currency
    canon = _tariff_geo_key(geo)
    return CURRENCY.get(canon, "USD") if canon is not None else "USD"


_ACHIEVABLE_MODES: tuple[str, ...] = ("if", "template_if", "max")


def normalize_achievable_mode(value: Any) -> str:
    """Return a closed-vocabulary achievable mode or fail closed."""
    if value is None:
        return "if"
    if isinstance(value, str):
        key = value.strip()
        if key in _ACHIEVABLE_MODES:
            return key
    allowed = ", ".join(_ACHIEVABLE_MODES)
    raise PipelineError(
        f"unknown achievable mode {value!r}; expected one of {allowed}"
    )


@dataclass(frozen=True, kw_only=True, eq=False)
class _SettingsOverrides:
    """Raw caller values; None and falsy values retain their distinct meanings."""

    geo: str | None
    vertical: str | None
    currency: str | None
    client_budget: float | Decimal | None
    horizon: int | None
    monotonicity: bool | None
    k: Decimal | float | str | None
    gamma: float | None
    country_code: str | None
    region: str | None
    language_code: str | None
    priority_pages: Sequence[str] | None
    anchor_wishes: Sequence[str] | None
    excluded_link_types: Sequence[str] | None
    backlink_sample_limit: int | None
    top_pages_limit: int | None
    organic_keywords_limit: int | None
    exact_nonspam_row_budget: int | None
    tier_profile: Any = None


def _apply_pipeline_overrides(
    parsed: PipelineSettings, overrides: _SettingsOverrides
) -> None:
    if overrides.tier_profile is not None:
        parsed.tier_profile = _resolve_tier_profile(overrides.tier_profile)
    elif parsed.tier_profile is not None and not isinstance(parsed.tier_profile, TierProfile):
        parsed.tier_profile = _resolve_tier_profile(parsed.tier_profile)
    if overrides.geo:
        parsed.geo = overrides.geo
    if overrides.vertical:
        parsed.vertical = overrides.vertical
    if overrides.currency is not None:
        parsed.currency = overrides.currency
    if overrides.client_budget is not None:
        parsed.client_budget = overrides.client_budget
        parsed.client_budget_currency = (
            overrides.currency
            or parsed.currency
            or default_currency(parsed.geo, parsed.tier_profile)
        )
        parsed.client_budget_period = "month"

    for attr, value in (
        ("horizon", overrides.horizon),
        ("monotonicity", overrides.monotonicity),
        ("k", overrides.k),
        ("gamma", overrides.gamma),
        ("country_code", overrides.country_code),
        ("region", overrides.region),
        ("language_code", overrides.language_code),
        ("priority_pages", overrides.priority_pages),
        ("anchor_wishes", overrides.anchor_wishes),
        ("excluded_link_types", overrides.excluded_link_types),
        ("backlink_sample_limit", overrides.backlink_sample_limit),
        ("top_pages_limit", overrides.top_pages_limit),
        ("organic_keywords_limit", overrides.organic_keywords_limit),
        ("exact_nonspam_row_budget", overrides.exact_nonspam_row_budget),
    ):
        if value is not None:
            setattr(parsed, attr, value)


def _normalise_budget_inputs(parsed: PipelineSettings) -> None:
    if parsed.client_budget is not None:
        parsed.client_budget = _positive_money(
            parsed.client_budget, "client_budget.amount"
        )
        parsed.client_budget_currency = str(
            parsed.client_budget_currency
            or parsed.currency
            or default_currency(parsed.geo, parsed.tier_profile)
        ).strip().upper()
        if parsed.client_budget_period != "month":
            raise PipelineError("client_budget.period must be 'month'")
    tier_order = (
        parsed.tier_profile.tier_order if parsed.tier_profile is not None else None
    )
    parsed.tariff_targets = _tariff_targets(parsed.tariff_targets, tier_order=tier_order)


def _normalise_pipeline_settings(parsed: PipelineSettings) -> PipelineSettings:
    if parsed.tier_profile is not None and not isinstance(parsed.tier_profile, TierProfile):
        parsed.tier_profile = _resolve_tier_profile(parsed.tier_profile)
    _normalise_launch_identity(parsed)
    _normalise_collection_controls(parsed)
    _normalise_budget_inputs(parsed)
    _validate_extra(parsed.extra)
    _validate_tariff_launch(parsed)
    parsed.delivery_level = normalize_delivery_level(parsed.delivery_level)
    parsed.achievable_mode = normalize_achievable_mode(parsed.achievable_mode)
    parsed.classification_mode = normalize_classification_mode(parsed.classification_mode)
    return parsed


def _settings_from_mapping(
    blob: dict[str, Any], overrides: _SettingsOverrides
) -> PipelineSettings:
    """Decode the launch form in constructor order, before override mutation."""
    geography = (
        blob.get("geography")
        if isinstance(blob.get("geography"), Mapping)
        else {}
    )
    budget_amount, budget_currency, budget_period = _budget_fields(
        blob.get("client_budget"), overrides.client_budget
    )
    return PipelineSettings(
        geo=str(
            blob.get("geo")
            or geography.get("price_geo")
            or overrides.geo
            or ""
        ),
        vertical=str(blob.get("vertical") or overrides.vertical or ""),
        currency=(
            blob.get("currency")
            if blob.get("currency") is not None
            else overrides.currency
        ),
        client_budget=budget_amount,
        client_budget_currency=budget_currency,
        client_budget_period=budget_period,
        tariff_targets=blob.get("tariff_targets"),
        horizon=_optional_int(
            blob.get("horizon_months", blob.get("horizon")), overrides.horizon
        ),
        monotonicity=(
            bool(blob["monotonicity"])
            if "monotonicity" in blob
            else (True if overrides.monotonicity is None else bool(overrides.monotonicity))
        ),
        k=blob.get("k", overrides.k),
        gamma=(
            float(blob["gamma"])
            if blob.get("gamma") is not None
            else (DEFAULT_GAMMA if overrides.gamma is None else float(overrides.gamma))
        ),
        taxonomy=str(blob.get("taxonomy") or "b501"),
        domain_ages=blob.get("domain_ages"),
        indexed_pages=blob.get("indexed_pages"),
        site_structure=blob.get("site_structure"),
        shares=blob.get("shares"),
        potential_threshold=(
            float(blob["potential_threshold"])
            if blob.get("potential_threshold") is not None
            else None
        ),
        achievable_mode=blob.get("achievable_mode"),
        g_basis=blob.get("g_basis") or blob.get("G_basis"),
        extra={
            key: blob[key]
            for key in (
                "remaining_units",
                "ahrefs_remaining",
                "preflight_unknown",
                "preflight",
                "dept_daily_use",
            )
            if key in blob and blob[key] is not None
        },
        page_checker=blob.get("page_checker"),
        page_transport=blob.get("page_transport"),
        structure_transport=blob.get("structure_transport"),
        rdap_transport=blob.get("rdap_transport"),
        delivery_level=(
            blob.get("delivery_level")
            if blob.get("delivery_level") is not None
            else DEFAULT_DELIVERY_LEVEL
        ),
        country_code=(
            blob.get("country_code")
            or geography.get("country_code")
            or overrides.country_code
        ),
        region=(
            blob.get("region")
            if "region" in blob
            else (
                geography.get("region")
                if "region" in geography
                else overrides.region
            )
        ),
        language_code=(
            blob.get("language_code")
            or geography.get("language_code")
            or overrides.language_code
        ),
        priority_pages=blob.get("priority_pages", overrides.priority_pages),
        anchor_wishes=blob.get("anchor_wishes", overrides.anchor_wishes),
        excluded_link_types=blob.get(
            "excluded_link_types", overrides.excluded_link_types
        ),
        backlink_sample_limit=blob.get(
            "backlink_sample_limit", overrides.backlink_sample_limit
        ),
        top_pages_limit=blob.get("top_pages_limit", overrides.top_pages_limit),
        organic_keywords_limit=blob.get(
            "organic_keywords_limit", overrides.organic_keywords_limit
        ),
        exact_nonspam_row_budget=blob.get(
            "exact_nonspam_row_budget", overrides.exact_nonspam_row_budget
        )
        or 0,
        donor_reads=blob.get("donor_reads"),
        classification_mode=blob.get("classification_mode", "off"),
        classification_handoff=blob.get("classification_handoff"),
        tier_profile=_resolve_tier_profile(
            blob.get("tier_profile")
            or blob.get("tiers_config")
            or blob.get("profile")
            or overrides.tier_profile
        ),
    )


def _load_pipeline_settings(
    settings: PipelineSettings | Mapping[str, Any] | None,
    overrides: _SettingsOverrides,
) -> PipelineSettings:
    if isinstance(settings, PipelineSettings):
        return settings
    if settings is None:
        return PipelineSettings(geo=overrides.geo or "", vertical=overrides.vertical or "")
    return _settings_from_mapping(dict(settings), overrides)


def normalize_classification_mode(value: str | None) -> str:
    if value is None:
        return "off"
    if not isinstance(value, str) or value.strip().lower() not in {"off", "host"}:
        raise PipelineError("classification_mode must be off or host")
    return value.strip().lower()


def normalize_narrative_mode(value: str | None) -> str:
    """off keeps deterministic conclusions; fake/host are opt-in adapters."""
    if value is None or str(value).strip() == "":
        return "off"
    key = str(value).strip().lower()
    if key not in {"off", "fake", "host"}:
        raise PipelineError("narrative_mode must be off, fake or host")
    return key


def parse_pipeline_settings(
    settings: PipelineSettings | Mapping[str, Any] | None,
    *,
    geo: str | None = None,
    vertical: str | None = None,
    currency: str | None = None,
    client_budget: float | Decimal | None = None,
    horizon: int | None = None,
    monotonicity: bool | None = None,
    k: Decimal | float | str | None = None,
    gamma: float | None = None,
    country_code: str | None = None,
    region: str | None = None,
    language_code: str | None = None,
    priority_pages: Sequence[str] | None = None,
    anchor_wishes: Sequence[str] | None = None,
    excluded_link_types: Sequence[str] | None = None,
    backlink_sample_limit: int | None = None,
    top_pages_limit: int | None = None,
    organic_keywords_limit: int | None = None,
    exact_nonspam_row_budget: int | None = None,
    tier_profile: Any = None,
) -> PipelineSettings:
    overrides = _SettingsOverrides(
        geo=geo,
        vertical=vertical,
        currency=currency,
        client_budget=client_budget,
        horizon=horizon,
        monotonicity=monotonicity,
        k=k,
        gamma=gamma,
        country_code=country_code,
        region=region,
        language_code=language_code,
        priority_pages=priority_pages,
        anchor_wishes=anchor_wishes,
        excluded_link_types=excluded_link_types,
        backlink_sample_limit=backlink_sample_limit,
        top_pages_limit=top_pages_limit,
        organic_keywords_limit=organic_keywords_limit,
        exact_nonspam_row_budget=exact_nonspam_row_budget,
        tier_profile=tier_profile,
    )
    parsed = _load_pipeline_settings(settings, overrides)
    _apply_pipeline_overrides(parsed, overrides)
    return _normalise_pipeline_settings(parsed)


def _validate_tariff_launch(settings: PipelineSettings) -> None:
    profile = settings.tier_profile
    use_custom = profile is not None and profile is not DEFAULT_PROFILE
    if use_custom:
        pricing = profile.pricing_for_market(settings.geo)
        expected_currency = pricing.currency
        floor: Decimal | None = pricing.min_budget
        anchor_id = profile.resolved_anchor_tier
    else:
        expected_currency = default_currency(settings.geo)
        geo_key = _tariff_geo_key(settings.geo)
        floor = MIN_BUDGET.get(geo_key) if geo_key is not None else None
        anchor_id = DEFAULT_PROFILE.resolved_anchor_tier

    if (
        settings.currency is not None
        and str(settings.currency).strip().upper() != expected_currency
    ):
        raise PipelineError(
            f"launch currency {settings.currency} != geo currency {expected_currency}; "
            "no FX conversion"
        )
    if settings.client_budget is None:
        return
    if settings.client_budget_currency != expected_currency:
        raise PipelineError(
            f"client budget currency {settings.client_budget_currency} "
            f"!= geo currency {expected_currency}; no FX conversion"
        )
    if (
        settings.tariff_targets is not None
        and settings.tariff_targets[anchor_id] != settings.client_budget
    ):
        raise PipelineError(
            f"tariff_targets.{anchor_id} must equal client_budget.amount"
        )
    if floor is not None and settings.client_budget < floor:
        raise PipelineError(
            f"client budget {settings.client_budget} below geo floor {floor}"
        )


def _validate_extra(extra: Mapping[str, Any]) -> None:
    reserved = set(PipelineSettings.__dataclass_fields__) | {
        "geography",
        "price_geo",
        "budget",
        "horizon_months",
        "N",
        "G_basis",
        "country",
        "language",
        "languages",
        "max_pages_in_plan",
        "competitors",
        "approved_competitors",
        "domain",
        "client",
        "source",
        "page_checks",
        "depth",
        "row_limit",
        "row_limits",
        "backlink_limit",
        "organic_limit",
        "reference_mode",
        "force",
        "force_from",
        "stop_after",
        "run_id",
    }
    collisions = sorted(str(key) for key in extra if str(key) in reserved)
    if collisions:
        raise PipelineError(
            "extra cannot override reserved settings: " + ", ".join(collisions)
        )


# The moved helpers annotate PipelineSettings. Their module cannot import this
# class at load time. Bind it after the class exists so typing.get_type_hints
# on the re-exported functions still resolves the name.
sys.modules[_optional_code.__module__].PipelineSettings = PipelineSettings
