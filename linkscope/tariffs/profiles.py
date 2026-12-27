"""Configurable tier profiles, pricing tables, and volume policies.

Leaf module inside :mod:`linkscope.tariffs` with no upward imports.
Supports loading custom 1..8 tier profiles from JSON or TOML, resolving built-in
presets, computing deterministic profile hashes, and reading tier metadata from
any emitted ``tariffs.json`` document.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import re
import tomllib
from typing import Any, Mapping, Sequence

MIN_TIERS = 1
MAX_TIERS = 8

_TIER_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_VALID_ROLES = frozenset({"anchor", "interpolated", "benchmark", "fixed", "multiplier"})

SCHEMA_TO_ASSEMBLY_KEY: Mapping[str, str] = {
    "crowd": "crowd",
    "article": "article",
    "articles": "article",
    "submit": "submit",
    "submits": "submit",
    "catalog": "catalog",
    "regional_directory": "catalog",
    "main": "main",
    "homepage": "main",
    "pbn": "pbn",
}

ASSEMBLY_TO_SCHEMA_KEY: Mapping[str, str] = {
    "crowd": "crowd",
    "article": "articles",
    "submit": "submits",
    "catalog": "regional_directory",
    "main": "homepage",
    "pbn": "pbn",
}

CURRENCY_SYMBOLS: Mapping[str, str] = {
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "CHF": "CHF",
    "CAD": "CA$",
    "AUD": "A$",
    "JPY": "¥",
    "PLN": "PLN",
    "AED": "AED",
}

DEFAULT_FALLBACK_SHARES: Mapping[str, Decimal] = {
    "crowd": Decimal("0.25"),
    "article": Decimal("0.50"),
    "submit": Decimal("0.15"),
    "catalog": Decimal("0.08"),
    "main": Decimal("0.02"),
    "pbn": Decimal("0"),
}


class TierProfileError(ValueError):
    """Invalid tier profile definition or file."""


def _dec(value: Any, *, field_name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise TierProfileError(f"{field_name} must be a finite number")
    try:
        num = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise TierProfileError(f"{field_name} is not a valid number: {value!r}") from exc
    if not num.is_finite():
        raise TierProfileError(f"{field_name} must be finite")
    return num


def _plain_num(value: Decimal) -> int | float:
    integral = value.to_integral_value()
    return int(integral) if value == integral else float(value)


def _normalize_assembly_map(
    raw: Mapping[str, Any], *, field_name: str, allow_zero: bool = False
) -> dict[str, Decimal]:
    out: dict[str, Decimal] = {}
    for key, value in raw.items():
        if value is None:
            continue
        mapped = SCHEMA_TO_ASSEMBLY_KEY.get(str(key).strip().lower())
        if mapped is None:
            raise TierProfileError(f"{field_name}: unknown link type {key!r}")
        num = _dec(value, field_name=f"{field_name}.{key}")
        if allow_zero:
            if num < 0:
                raise TierProfileError(f"{field_name}.{key} must be >= 0")
        else:
            if num <= 0:
                raise TierProfileError(f"{field_name}.{key} must be > 0")
        out[mapped] = num
    return out


def currency_symbol_for(currency: str, explicit: str | None = None) -> str:
    """Resolve a display currency symbol from an ISO-4217 code."""
    if explicit is not None and str(explicit).strip():
        return str(explicit).strip()
    code = str(currency).strip().upper()
    return CURRENCY_SYMBOLS.get(code, code)


@dataclass(frozen=True)
class TierSpec:
    """Definition of one commercial tier inside a :class:`TierProfile`."""

    id: str
    label: str
    role: str = "interpolated"
    interpolation_position: Decimal | None = None
    fixed_budget: Decimal | None = None
    budget_multiplier: Decimal | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not _TIER_ID_RE.fullmatch(self.id):
            raise TierProfileError(
                f"tier id must match {_TIER_ID_RE.pattern}, got {self.id!r}"
            )
        if not isinstance(self.label, str) or not self.label.strip():
            raise TierProfileError(f"tier {self.id!r} label must be non-empty")
        if self.role not in _VALID_ROLES:
            raise TierProfileError(
                f"tier {self.id!r} role must be one of {sorted(_VALID_ROLES)}, got {self.role!r}"
            )
        if self.interpolation_position is not None:
            pos = _dec(self.interpolation_position, field_name=f"tier.{self.id}.interpolation_position")
            if pos < 0 or pos > 1:
                raise TierProfileError(
                    f"tier {self.id!r} interpolation_position must be in [0, 1]"
                )
            object.__setattr__(self, "interpolation_position", pos)
        if self.fixed_budget is not None:
            fixed = _dec(self.fixed_budget, field_name=f"tier.{self.id}.fixed_budget")
            if fixed <= 0:
                raise TierProfileError(f"tier {self.id!r} fixed_budget must be > 0")
            object.__setattr__(self, "fixed_budget", fixed)
        if self.budget_multiplier is not None:
            mult = _dec(self.budget_multiplier, field_name=f"tier.{self.id}.budget_multiplier")
            if mult <= 0:
                raise TierProfileError(f"tier {self.id!r} budget_multiplier must be > 0")
            object.__setattr__(self, "budget_multiplier", mult)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "label": self.label,
            "role": self.role,
        }
        if self.interpolation_position is not None:
            out["interpolation_position"] = _plain_num(self.interpolation_position)
        if self.fixed_budget is not None:
            out["fixed_budget"] = _plain_num(self.fixed_budget)
        if self.budget_multiplier is not None:
            out["budget_multiplier"] = _plain_num(self.budget_multiplier)
        return out


@dataclass(frozen=True)
class PricingTable:
    """Currency, minimum monthly floor, and per-type unit prices."""

    currency: str
    min_budget: Decimal
    unit_prices: Mapping[str, Decimal]
    currency_symbol: str | None = None
    outreach_by_vertical: Mapping[str, Decimal] = field(default_factory=dict)
    homepage_uses_outreach: bool = True

    def __post_init__(self) -> None:
        code = str(self.currency).strip().upper()
        if not _CURRENCY_RE.fullmatch(code):
            raise TierProfileError(f"currency must be ISO-4217 3-letter code, got {self.currency!r}")
        object.__setattr__(self, "currency", code)
        object.__setattr__(
            self, "currency_symbol", currency_symbol_for(code, self.currency_symbol)
        )
        floor = _dec(self.min_budget, field_name="pricing.min_budget")
        if floor <= 0:
            raise TierProfileError("pricing.min_budget must be > 0")
        object.__setattr__(self, "min_budget", floor)
        prices = _normalize_assembly_map(self.unit_prices, field_name="pricing.unit_prices")
        outreach = {
            str(k).strip().lower(): _dec(v, field_name=f"pricing.outreach_by_vertical.{k}")
            for k, v in self.outreach_by_vertical.items()
        }
        for k, v in outreach.items():
            if v <= 0:
                raise TierProfileError(f"pricing.outreach_by_vertical.{k} must be > 0")
        if not prices and not outreach:
            raise TierProfileError("pricing must define at least one positive unit price")
        object.__setattr__(self, "unit_prices", prices)
        object.__setattr__(self, "outreach_by_vertical", outreach)

    def prices_for_vertical(self, vertical: str | None = None) -> dict[str, Decimal]:
        """Return assembly-keyed unit prices for the given vertical."""
        prices = dict(self.unit_prices)
        v_key = str(vertical).strip().lower() if vertical is not None else ""
        outreach: Decimal | None = None
        if v_key and v_key in self.outreach_by_vertical:
            outreach = self.outreach_by_vertical[v_key]
        elif "default" in self.outreach_by_vertical:
            outreach = self.outreach_by_vertical["default"]
        elif "standard" in self.outreach_by_vertical:
            outreach = self.outreach_by_vertical["standard"]
        if outreach is not None:
            prices["article"] = outreach
            if self.homepage_uses_outreach:
                prices["main"] = outreach
        elif self.homepage_uses_outreach and "article" in prices and "main" not in prices:
            prices["main"] = prices["article"]
        return prices

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "currency": self.currency,
            "currency_symbol": self.currency_symbol,
            "min_budget": _plain_num(self.min_budget),
            "unit_prices": {
                ASSEMBLY_TO_SCHEMA_KEY.get(k, k): _plain_num(v)
                for k, v in sorted(self.unit_prices.items())
            },
            "homepage_uses_outreach": self.homepage_uses_outreach,
        }
        if self.outreach_by_vertical:
            out["outreach_by_vertical"] = {
                k: _plain_num(v) for k, v in sorted(self.outreach_by_vertical.items())
            }
        return out


@dataclass(frozen=True)
class VolumePolicy:
    """Retention, growth cap, horizon, type caps, and fallback mix policy."""

    retention_rate_k: Decimal = Decimal("0.625")
    nature_cap_rate: Decimal = Decimal("0.15")
    default_horizon_months: int = 12
    heavy_vertical_horizon_months: int = 18
    heavy_verticals: tuple[str, ...] = ("high_competition",)
    type_caps: Mapping[str, int] = field(default_factory=lambda: {"submits": 200})
    fallback_shares: Mapping[str, Decimal] = field(
        default_factory=lambda: dict(DEFAULT_FALLBACK_SHARES)
    )

    def __post_init__(self) -> None:
        k = _dec(self.retention_rate_k, field_name="volume_policy.retention_rate_k")
        if k <= 0 or k > 1:
            raise TierProfileError("volume_policy.retention_rate_k must be in (0, 1]")
        object.__setattr__(self, "retention_rate_k", k)

        cap_rate = _dec(self.nature_cap_rate, field_name="volume_policy.nature_cap_rate")
        if cap_rate <= 0:
            raise TierProfileError("volume_policy.nature_cap_rate must be > 0")
        object.__setattr__(self, "nature_cap_rate", cap_rate)

        if isinstance(self.default_horizon_months, bool) or self.default_horizon_months < 1:
            raise TierProfileError("volume_policy.default_horizon_months must be >= 1")
        if (
            isinstance(self.heavy_vertical_horizon_months, bool)
            or self.heavy_vertical_horizon_months < 1
        ):
            raise TierProfileError("volume_policy.heavy_vertical_horizon_months must be >= 1")

        object.__setattr__(
            self,
            "heavy_verticals",
            tuple(str(v).strip().lower() for v in self.heavy_verticals if str(v).strip()),
        )

        caps: dict[str, int] = {}
        for key, value in self.type_caps.items():
            assembly_key = SCHEMA_TO_ASSEMBLY_KEY.get(str(key).strip().lower())
            if assembly_key is None:
                raise TierProfileError(f"volume_policy.type_caps: unknown link type {key!r}")
            schema_key = ASSEMBLY_TO_SCHEMA_KEY[assembly_key]
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise TierProfileError(
                    f"volume_policy.type_caps.{key} must be a positive integer"
                )
            caps[schema_key] = value
        object.__setattr__(self, "type_caps", caps)

        shares = _normalize_assembly_map(
            self.fallback_shares, field_name="volume_policy.fallback_shares", allow_zero=True
        )
        if not any(v > 0 for v in shares.values()):
            raise TierProfileError("volume_policy.fallback_shares must have a positive share")
        object.__setattr__(self, "fallback_shares", shares)

    def to_dict(self) -> dict[str, Any]:
        return {
            "retention_rate_k": _plain_num(self.retention_rate_k),
            "nature_cap_rate": _plain_num(self.nature_cap_rate),
            "default_horizon_months": self.default_horizon_months,
            "heavy_vertical_horizon_months": self.heavy_vertical_horizon_months,
            "heavy_verticals": list(self.heavy_verticals),
            "type_caps": dict(sorted(self.type_caps.items())),
            "fallback_shares": {
                ASSEMBLY_TO_SCHEMA_KEY.get(k, k): _plain_num(v)
                for k, v in sorted(self.fallback_shares.items())
            },
        }


@dataclass(frozen=True)
class TierProfile:
    """Complete commercial tier profile governing pricing, tiers, and caps."""

    id: str
    name: str
    tiers: tuple[TierSpec, ...]
    pricing: PricingTable
    volume_policy: VolumePolicy = field(default_factory=VolumePolicy)
    markets: Mapping[str, PricingTable] = field(default_factory=dict)
    market_aliases: Mapping[str, str] = field(default_factory=dict)
    anchor_tier_id: str | None = None
    benchmark_tier_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not _TIER_ID_RE.fullmatch(self.id):
            raise TierProfileError(f"profile id must match {_TIER_ID_RE.pattern}, got {self.id!r}")
        if not isinstance(self.name, str) or not self.name.strip():
            raise TierProfileError("profile name must be non-empty")
        tiers = tuple(self.tiers)
        if not (MIN_TIERS <= len(tiers) <= MAX_TIERS):
            raise TierProfileError(
                f"profile must define between {MIN_TIERS} and {MAX_TIERS} tiers, got {len(tiers)}"
            )
        seen: set[str] = set()
        for spec in tiers:
            if spec.id in seen:
                raise TierProfileError(f"duplicate tier id: {spec.id!r}")
            seen.add(spec.id)
        object.__setattr__(self, "tiers", tiers)
        object.__setattr__(self, "markets", {str(k).strip().lower(): v for k, v in self.markets.items()})
        object.__setattr__(
            self,
            "market_aliases",
            {str(k).strip().lower(): str(v).strip().lower() for k, v in self.market_aliases.items()},
        )
        if self.anchor_tier_id is not None and self.anchor_tier_id not in seen:
            raise TierProfileError(f"anchor_tier_id {self.anchor_tier_id!r} not in tiers")
        if self.benchmark_tier_id is not None and self.benchmark_tier_id not in seen:
            raise TierProfileError(f"benchmark_tier_id {self.benchmark_tier_id!r} not in tiers")

    @property
    def tier_order(self) -> tuple[str, ...]:
        return tuple(spec.id for spec in self.tiers)

    @property
    def tier_labels(self) -> dict[str, str]:
        return {spec.id: spec.label for spec in self.tiers}

    @property
    def resolved_anchor_tier(self) -> str:
        if self.anchor_tier_id is not None:
            return self.anchor_tier_id
        for spec in self.tiers:
            if spec.role == "anchor":
                return spec.id
        return self.tiers[0].id

    @property
    def resolved_benchmark_tier(self) -> str:
        if self.benchmark_tier_id is not None:
            return self.benchmark_tier_id
        for spec in reversed(self.tiers):
            if spec.role == "benchmark":
                return spec.id
        return self.tiers[-1].id

    @property
    def type_caps(self) -> dict[str, int]:
        return dict(self.volume_policy.type_caps)

    def resolve_market_key(self, geo: str | None) -> str | None:
        if geo is None:
            return None
        key = str(geo).strip().lower()
        return self.market_aliases.get(key, key)

    def pricing_for_market(self, geo: str | None = None) -> PricingTable:
        """Resolve pricing table for a market key, falling back to the primary table."""
        if not self.markets or geo is None:
            return self.pricing
        resolved = self.resolve_market_key(geo)
        if resolved is not None and resolved in self.markets:
            return self.markets[resolved]
        return self.pricing

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "tiers": [spec.to_dict() for spec in self.tiers],
            "pricing": self.pricing.to_dict(),
            "volume_policy": self.volume_policy.to_dict(),
            "anchor_tier_id": self.resolved_anchor_tier,
            "benchmark_tier_id": self.resolved_benchmark_tier,
        }
        if self.markets:
            out["markets"] = {k: v.to_dict() for k, v in sorted(self.markets.items())}
        if self.market_aliases:
            out["market_aliases"] = dict(sorted(self.market_aliases.items()))
        return out


@dataclass(frozen=True)
class TierMetadata:
    """Resolved runtime tier metadata extracted from a tariffs document."""

    tier_order: tuple[str, ...]
    tier_labels: dict[str, str]
    anchor_tier: str
    benchmark_tier: str
    currency: str
    currency_symbol: str
    type_caps: dict[str, int]


_DEFAULT_TIER1_PRICING = PricingTable(
    currency="USD",
    currency_symbol="$",
    min_budget=Decimal("500"),
    unit_prices={
        "crowd": Decimal("10"),
        "submit": Decimal("5"),
        "catalog": Decimal("10"),
    },
    outreach_by_vertical={
        "standard": Decimal("250"),
        "competitive": Decimal("300"),
        "high_competition": Decimal("350"),
    },
    homepage_uses_outreach=True,
)

_DEFAULT_TIER2_PRICING = PricingTable(
    currency="EUR",
    currency_symbol="€",
    min_budget=Decimal("400"),
    unit_prices={
        "crowd": Decimal("8"),
        "submit": Decimal("4"),
        "catalog": Decimal("8"),
    },
    outreach_by_vertical={
        "standard": Decimal("180"),
        "competitive": Decimal("220"),
        "high_competition": Decimal("260"),
    },
    homepage_uses_outreach=True,
)

_DEFAULT_EMERGING_PRICING = PricingTable(
    currency="USD",
    currency_symbol="$",
    min_budget=Decimal("250"),
    unit_prices={
        "crowd": Decimal("5"),
        "submit": Decimal("3"),
        "catalog": Decimal("5"),
    },
    outreach_by_vertical={
        "standard": Decimal("120"),
        "competitive": Decimal("160"),
        "high_competition": Decimal("200"),
    },
    homepage_uses_outreach=True,
)

DEFAULT_PROFILE = TierProfile(
    id="default",
    name="Default 4-Tier Benchmark",
    tiers=(
        TierSpec(id="starter", label="Starter", role="anchor", interpolation_position=Decimal("0")),
        TierSpec(id="standard", label="Standard", role="interpolated"),
        TierSpec(id="growth", label="Growth", role="interpolated"),
        TierSpec(id="scale", label="Scale", role="benchmark", interpolation_position=Decimal("1")),
    ),
    pricing=_DEFAULT_TIER1_PRICING,
    markets={
        "tier1": _DEFAULT_TIER1_PRICING,
        "tier2": _DEFAULT_TIER2_PRICING,
        "emerging": _DEFAULT_EMERGING_PRICING,
    },
    market_aliases={
        "tier1": "tier1",
        "tier2": "tier2",
        "emerging": "emerging",
    },
    volume_policy=VolumePolicy(
        retention_rate_k=Decimal("0.625"),
        nature_cap_rate=Decimal("0.15"),
        default_horizon_months=12,
        heavy_vertical_horizon_months=18,
        heavy_verticals=("high_competition",),
        type_caps={"submits": 200},
        fallback_shares=dict(DEFAULT_FALLBACK_SHARES),
    ),
    anchor_tier_id="starter",
    benchmark_tier_id="scale",
)

SAAS_3TIER_PROFILE = TierProfile(
    id="saas_3tier",
    name="SaaS 3-Tier EUR",
    tiers=(
        TierSpec(id="starter", label="Starter", role="anchor", interpolation_position=Decimal("0")),
        TierSpec(
            id="growth",
            label="Growth",
            role="interpolated",
            interpolation_position=Decimal("0.5"),
        ),
        TierSpec(id="scale", label="Scale", role="benchmark", interpolation_position=Decimal("1")),
    ),
    pricing=PricingTable(
        currency="EUR",
        currency_symbol="€",
        min_budget=Decimal("800"),
        unit_prices={
            "crowd": Decimal("12"),
            "submit": Decimal("6"),
            "catalog": Decimal("12"),
            "article": Decimal("220"),
            "main": Decimal("220"),
        },
        outreach_by_vertical={
            "default": Decimal("220"),
            "standard": Decimal("220"),
            "saas": Decimal("220"),
            "competitive": Decimal("280"),
            "high_competition": Decimal("320"),
        },
        homepage_uses_outreach=True,
    ),
    volume_policy=VolumePolicy(
        retention_rate_k=Decimal("0.65"),
        nature_cap_rate=Decimal("0.15"),
        default_horizon_months=12,
        heavy_vertical_horizon_months=18,
        heavy_verticals=("high_competition",),
        type_caps={"submits": 100},
        fallback_shares=dict(DEFAULT_FALLBACK_SHARES),
    ),
    anchor_tier_id="starter",
    benchmark_tier_id="scale",
)

COMPACT_2TIER_PROFILE = TierProfile(
    id="compact_2tier",
    name="Compact 2-Tier USD",
    tiers=(
        TierSpec(id="baseline", label="Baseline", role="anchor", interpolation_position=Decimal("0")),
        TierSpec(id="target", label="Target", role="benchmark", interpolation_position=Decimal("1")),
    ),
    pricing=PricingTable(
        currency="USD",
        currency_symbol="$",
        min_budget=Decimal("600"),
        unit_prices={
            "crowd": Decimal("10"),
            "submit": Decimal("5"),
            "catalog": Decimal("10"),
            "article": Decimal("250"),
            "main": Decimal("250"),
        },
        outreach_by_vertical={
            "default": Decimal("250"),
            "standard": Decimal("250"),
            "competitive": Decimal("300"),
            "high_competition": Decimal("350"),
        },
        homepage_uses_outreach=True,
    ),
    volume_policy=VolumePolicy(
        retention_rate_k=Decimal("0.625"),
        nature_cap_rate=Decimal("0.15"),
        default_horizon_months=12,
        heavy_vertical_horizon_months=18,
        heavy_verticals=("high_competition",),
        type_caps={"submits": 150},
        fallback_shares=dict(DEFAULT_FALLBACK_SHARES),
    ),
    anchor_tier_id="baseline",
    benchmark_tier_id="target",
)

PRESET_PROFILES: Mapping[str, TierProfile] = {
    DEFAULT_PROFILE.id: DEFAULT_PROFILE,
    SAAS_3TIER_PROFILE.id: SAAS_3TIER_PROFILE,
    COMPACT_2TIER_PROFILE.id: COMPACT_2TIER_PROFILE,
}


def _parse_pricing(raw: Any, *, prefix: str = "pricing") -> PricingTable:
    if not isinstance(raw, Mapping):
        raise TierProfileError(f"{prefix} must be an object")
    currency = raw.get("currency")
    if not isinstance(currency, str) or not currency.strip():
        raise TierProfileError(f"{prefix}.currency is required")
    min_budget = _dec(raw.get("min_budget"), field_name=f"{prefix}.min_budget")
    unit_prices = raw.get("unit_prices")
    if not isinstance(unit_prices, Mapping):
        raise TierProfileError(f"{prefix}.unit_prices must be an object")
    outreach_raw = raw.get("outreach_by_vertical") or {}
    if not isinstance(outreach_raw, Mapping):
        raise TierProfileError(f"{prefix}.outreach_by_vertical must be an object")
    outreach = {
        str(k).strip().lower(): _dec(v, field_name=f"{prefix}.outreach_by_vertical.{k}")
        for k, v in outreach_raw.items()
    }
    return PricingTable(
        currency=currency,
        currency_symbol=raw.get("currency_symbol"),
        min_budget=min_budget,
        unit_prices=_normalize_assembly_map(unit_prices, field_name=f"{prefix}.unit_prices"),
        outreach_by_vertical=outreach,
        homepage_uses_outreach=bool(raw.get("homepage_uses_outreach", True)),
    )


def _parse_volume_policy(raw: Any) -> VolumePolicy:
    if raw is None:
        return VolumePolicy()
    if not isinstance(raw, Mapping):
        raise TierProfileError("volume_policy must be an object")
    type_caps_raw = raw.get("type_caps")
    if type_caps_raw is None:
        type_caps: dict[str, int] = {"submits": 200}
    elif isinstance(type_caps_raw, Mapping):
        type_caps = {str(k): v for k, v in type_caps_raw.items()}
    else:
        raise TierProfileError("volume_policy.type_caps must be an object")
    shares_raw = raw.get("fallback_shares")
    if shares_raw is None:
        fallback_shares: Mapping[str, Decimal] = dict(DEFAULT_FALLBACK_SHARES)
    elif isinstance(shares_raw, Mapping):
        fallback_shares = _normalize_assembly_map(
            shares_raw, field_name="volume_policy.fallback_shares", allow_zero=True
        )
    else:
        raise TierProfileError("volume_policy.fallback_shares must be an object")
    heavy_raw = raw.get("heavy_verticals", ("high_competition",))
    if not isinstance(heavy_raw, Sequence) or isinstance(heavy_raw, (str, bytes)):
        raise TierProfileError("volume_policy.heavy_verticals must be an array of strings")
    return VolumePolicy(
        retention_rate_k=_dec(
            raw.get("retention_rate_k", Decimal("0.625")),
            field_name="volume_policy.retention_rate_k",
        ),
        nature_cap_rate=_dec(
            raw.get("nature_cap_rate", Decimal("0.15")),
            field_name="volume_policy.nature_cap_rate",
        ),
        default_horizon_months=int(raw.get("default_horizon_months", 12)),
        heavy_vertical_horizon_months=int(raw.get("heavy_vertical_horizon_months", 18)),
        heavy_verticals=tuple(str(item) for item in heavy_raw),
        type_caps=type_caps,
        fallback_shares=fallback_shares,
    )


def _parse_tier(raw: Any, index: int) -> TierSpec:
    if not isinstance(raw, Mapping):
        raise TierProfileError(f"tiers[{index}] must be an object")
    tier_id = raw.get("id")
    label = raw.get("label")
    role = raw.get("role", "interpolated")
    pos = raw.get("interpolation_position")
    fixed = raw.get("fixed_budget")
    mult = raw.get("budget_multiplier")
    return TierSpec(
        id=str(tier_id) if tier_id is not None else "",
        label=str(label) if label is not None else "",
        role=str(role),
        interpolation_position=(
            None if pos is None else _dec(pos, field_name=f"tiers[{index}].interpolation_position")
        ),
        fixed_budget=(
            None if fixed is None else _dec(fixed, field_name=f"tiers[{index}].fixed_budget")
        ),
        budget_multiplier=(
            None if mult is None else _dec(mult, field_name=f"tiers[{index}].budget_multiplier")
        ),
    )


def profile_from_mapping(raw: Mapping[str, Any]) -> TierProfile:
    """Build and validate a :class:`TierProfile` from a parsed JSON/TOML mapping."""
    if not isinstance(raw, Mapping):
        raise TierProfileError("tier profile must be a mapping")
    profile_id = raw.get("id")
    name = raw.get("name") or profile_id
    raw_tiers = raw.get("tiers")
    if not isinstance(raw_tiers, Sequence) or isinstance(raw_tiers, (str, bytes)):
        raise TierProfileError("tiers must be a non-empty list")
    tiers = tuple(_parse_tier(item, idx) for idx, item in enumerate(raw_tiers))

    markets_raw = raw.get("markets")
    markets: dict[str, PricingTable] = {}
    if markets_raw is not None:
        if not isinstance(markets_raw, Mapping):
            raise TierProfileError("markets must be an object")
        for m_key, m_val in markets_raw.items():
            markets[str(m_key).strip().lower()] = _parse_pricing(m_val, prefix=f"markets.{m_key}")

    pricing_raw = raw.get("pricing")
    if pricing_raw is not None:
        pricing = _parse_pricing(pricing_raw, prefix="pricing")
    elif markets:
        pricing = next(iter(markets.values()))
    else:
        raise TierProfileError("pricing or markets is required")

    aliases_raw = raw.get("market_aliases") or {}
    if not isinstance(aliases_raw, Mapping):
        raise TierProfileError("market_aliases must be an object")
    aliases = {str(k).strip().lower(): str(v).strip().lower() for k, v in aliases_raw.items()}

    vp_raw = raw.get("volume_policy")
    if "type_caps" in raw:
        vp_merged = dict(vp_raw) if isinstance(vp_raw, Mapping) else {}
        vp_merged.setdefault("type_caps", raw["type_caps"])
        vp_raw = vp_merged

    return TierProfile(
        id=str(profile_id) if profile_id is not None else "",
        name=str(name) if name is not None else "",
        tiers=tiers,
        pricing=pricing,
        volume_policy=_parse_volume_policy(vp_raw),
        markets=markets,
        market_aliases=aliases,
        anchor_tier_id=raw.get("anchor_tier_id"),
        benchmark_tier_id=raw.get("benchmark_tier_id"),
    )


def load_tier_profile(path_or_name: str | Path | TierProfile | Mapping[str, Any]) -> TierProfile:
    """Load a tier profile by built-in preset name, inline mapping, or JSON/TOML file."""
    if isinstance(path_or_name, TierProfile):
        return path_or_name
    if isinstance(path_or_name, Mapping):
        return profile_from_mapping(path_or_name)
    if isinstance(path_or_name, str):
        key = path_or_name.strip()
        if key.lower() in PRESET_PROFILES:
            return PRESET_PROFILES[key.lower()]
        path = Path(key)
    else:
        path = path_or_name

    if not path.is_file():
        available = ", ".join(sorted(PRESET_PROFILES))
        raise TierProfileError(
            f"tier profile {path_or_name!r} not found (presets: {available})"
        )
    text = path.read_text(encoding="utf-8")
    suffix = path.suffix.lower()
    try:
        if suffix == ".toml":
            parsed = tomllib.loads(text)
        elif suffix == ".json":
            parsed = json.loads(text)
        else:
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                parsed = tomllib.loads(text)
    except (json.JSONDecodeError, tomllib.TOMLDecodeError) as exc:
        raise TierProfileError(f"cannot parse tier profile {path}: {exc}") from exc
    return profile_from_mapping(parsed)


def profile_sha256(profile: TierProfile) -> str:
    """Deterministic SHA-256 hex digest of a canonicalized :class:`TierProfile`."""
    payload = json.dumps(
        profile.to_dict(),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _human_label(tier_id: str) -> str:
    return tier_id.replace("_", " ").replace("-", " ").title()


def tier_metadata(tariffs_doc: Mapping[str, Any] | None = None) -> TierMetadata:
    """Extract ordered tier IDs, labels, anchor/benchmark, currency symbol, and caps."""
    if not isinstance(tariffs_doc, Mapping) or not tariffs_doc:
        return TierMetadata(
            tier_order=DEFAULT_PROFILE.tier_order,
            tier_labels=dict(DEFAULT_PROFILE.tier_labels),
            anchor_tier=DEFAULT_PROFILE.resolved_anchor_tier,
            benchmark_tier=DEFAULT_PROFILE.resolved_benchmark_tier,
            currency=DEFAULT_PROFILE.pricing.currency,
            currency_symbol=DEFAULT_PROFILE.pricing.currency_symbol or "$",
            type_caps=dict(DEFAULT_PROFILE.volume_policy.type_caps),
        )

    raw_order = tariffs_doc.get("tier_order")
    tariffs_map = tariffs_doc.get("tariffs")
    order: list[str] = []
    if isinstance(raw_order, list) and raw_order:
        order = [str(item) for item in raw_order if isinstance(item, str) and item.strip()]
    elif isinstance(tariffs_map, Mapping) and tariffs_map:
        keys = [str(k) for k in tariffs_map.keys()]
        if set(keys).issubset(set(DEFAULT_PROFILE.tier_order)):
            order = [tid for tid in DEFAULT_PROFILE.tier_order if tid in keys]
        else:
            order = keys
    if not order:
        order = list(DEFAULT_PROFILE.tier_order)

    raw_labels = tariffs_doc.get("tier_labels")
    labels_in = raw_labels if isinstance(raw_labels, Mapping) else {}
    tier_labels: dict[str, str] = {}
    for tid in order:
        label = labels_in.get(tid)
        if isinstance(label, str) and label.strip():
            tier_labels[tid] = label.strip()
        else:
            tier_labels[tid] = DEFAULT_PROFILE.tier_labels.get(tid, _human_label(tid))

    raw_anchor = tariffs_doc.get("anchor_tier")
    anchor = raw_anchor if isinstance(raw_anchor, str) and raw_anchor in order else order[0]

    raw_benchmark = tariffs_doc.get("benchmark_tier")
    benchmark = (
        raw_benchmark if isinstance(raw_benchmark, str) and raw_benchmark in order else order[-1]
    )

    settings_block = tariffs_doc.get("settings")
    price_list_block = tariffs_doc.get("price_list")
    currency = None
    if isinstance(settings_block, Mapping) and settings_block.get("currency"):
        currency = str(settings_block["currency"]).strip().upper()
    elif isinstance(price_list_block, Mapping) and price_list_block.get("currency"):
        currency = str(price_list_block["currency"]).strip().upper()
    if not currency:
        currency = DEFAULT_PROFILE.pricing.currency

    raw_symbol = tariffs_doc.get("currency_symbol")
    symbol = currency_symbol_for(
        currency, raw_symbol if isinstance(raw_symbol, str) else None
    )

    if "type_caps" in tariffs_doc and isinstance(tariffs_doc["type_caps"], Mapping):
        type_caps = {
            str(k): int(v)
            for k, v in tariffs_doc["type_caps"].items()
            if not isinstance(v, bool) and isinstance(v, int) and v > 0
        }
    else:
        type_caps = dict(DEFAULT_PROFILE.volume_policy.type_caps)

    return TierMetadata(
        tier_order=tuple(order),
        tier_labels=tier_labels,
        anchor_tier=anchor,
        benchmark_tier=benchmark,
        currency=currency,
        currency_symbol=symbol,
        type_caps=type_caps,
    )
