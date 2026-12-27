"""Launch-form normalization and URL handling for collection."""

from __future__ import annotations

import math
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

from linkscope.collect.constants import (
    BACKLINK_SAMPLE_LIMIT,
    CURRENCIES,
    CURRENCY_ALIASES,
    INVALID_URL_SCHEMES,
    ORGANIC_KEYWORDS_LIMIT,
    PRICE_GEO_ALIASES,
    SOLD_LINK_TYPES,
    TOP_PAGES_LIMIT,
    VERTICALS,
    VERTICAL_ALIASES,
)
from linkscope.collect.models import CollectError, CollectSourceError
from linkscope.sources.base import MetricSource, normalize_host
from linkscope.sources.fixture import FixtureSource


def resolve_source(source: Any | None) -> MetricSource:
    """Use fixtures by default and reject a bare transport without a key."""
    if source is None:
        return FixtureSource()
    if isinstance(source, MetricSource):
        return source
    if hasattr(source, "domain_rating") and hasattr(source, "backlink_stats"):
        return source
    raise CollectSourceError(
        "source must be a MetricSource (FixtureSource or AhrefsSource); "
        "this module does not wrap a transport and does not read a key"
    )


def is_empty_or_invalid_url(value: str | None) -> bool:
    """Blank input, unsafe scheme, or empty parsed host."""
    text = (value or "").strip()
    if not text:
        return True
    if (urlsplit(text).scheme or "").lower() in INVALID_URL_SCHEMES:
        return True
    return not bool(normalize_host(text))


def split_host(raw: str) -> tuple[str, str]:
    """Return normalized host and unchanged trimmed input."""
    original = (raw or "").strip()
    if is_empty_or_invalid_url(original):
        return "", original
    return normalize_host(original), original


def as_mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


_SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


def normalize_price_geo(value: Any, country: str | None) -> str | None:
    if value is not None and str(value).strip():
        key = str(value).strip().lower()
        if key in PRICE_GEO_ALIASES:
            return PRICE_GEO_ALIASES[key]
        if _SLUG_RE.fullmatch(key):
            return key
    return "tier1" if country else None


def normalize_currency(value: Any) -> str | None:
    if value is None or str(value).strip() == "":
        return None
    text = str(value).strip()
    if text in CURRENCIES:
        return text
    aliased = CURRENCY_ALIASES.get(text.lower())
    if aliased is not None:
        return aliased
    upper = text.upper()
    if _CURRENCY_RE.fullmatch(upper):
        return upper
    return None


def normalize_vertical(value: Any) -> str | None:
    if value is None or str(value).strip() == "":
        return None
    text = str(value).strip()
    if text in VERTICALS:
        return text
    aliased = VERTICAL_ALIASES.get(text.lower())
    if aliased is not None:
        return aliased
    lower = text.lower()
    if _SLUG_RE.fullmatch(lower):
        return lower
    return None


def _text_items(value: Any, name: str) -> list[str]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise CollectError(f"settings.{name} must be an array")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        text = str(item).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise CollectError(f"settings.{name} must be a positive integer")
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise CollectError(
            f"settings.{name} must be a positive integer"
        ) from exc
    if not number.is_finite() or number != number.to_integral_value() or number < 1:
        raise CollectError(f"settings.{name} must be a positive integer")
    return int(number)


def _positive_int_capped(value: Any, name: str, cap: int) -> int:
    """Reject an over-cap collection depth per depth-cap policy (fail closed)."""
    number = _positive_int(value, name)
    if number > cap:
        raise CollectError(f"settings.{name} must be at most {cap}")
    return number


def client_budget(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise CollectError("settings.client_budget must be an object or null")
    amount = value.get("amount")
    currency = normalize_currency(value.get("currency"))
    period = value.get("period", "month")
    if not isinstance(amount, (int, float)) or isinstance(amount, bool):
        raise CollectError("settings.client_budget.amount must be a positive number")
    if not math.isfinite(float(amount)) or float(amount) <= 0:
        raise CollectError("settings.client_budget.amount must be a positive number")
    if currency is None:
        raise CollectError("settings.client_budget.currency must be a 3-letter ISO-4217 code (e.g. USD, EUR, GBP)")
    if period != "month":
        raise CollectError("settings.client_budget.period must be 'month'")
    return {"amount": float(amount), "currency": currency, "period": "month"}


def _country_code(geo: Mapping[str, Any], src: Mapping[str, Any]) -> str | None:
    raw = geo.get("country_code") or src.get("country_code") or src.get("country")
    if not raw:
        return None
    country = str(raw).strip().upper()
    if len(country) != 2 or not country.isascii() or not country.isalpha():
        raise CollectError("settings.geography.country_code must contain 2 letters")
    return country


def _language_code(raw: Any) -> str | None:
    if not raw:
        return None
    code = str(raw).strip().lower()
    if len(code) not in {2, 3} or not code.isascii() or not code.isalpha():
        raise CollectError(
            "settings.geography.language_code must contain 2 or 3 letters"
        )
    return code


def _geography(src: Mapping[str, Any]) -> dict[str, Any]:
    geo = as_mapping(src.get("geography") or src.get("geo"))
    country = _country_code(geo, src)
    language_raw = (
        geo.get("language_code") or src.get("language_code") or src.get("language")
    )
    missing = object()
    region = geo["region"] if "region" in geo else src.get("region", missing)
    price_geo = normalize_price_geo(
        geo.get("price_geo") or src.get("price_geo"), country
    )
    if price_geo is None:
        raise CollectError("settings.geography.price_geo is required")

    result: dict[str, Any] = {"price_geo": price_geo}
    if country:
        result["country_code"] = country
    if region is not missing:
        if region is None:
            result["region"] = None
        elif not isinstance(region, str):
            raise CollectError("settings.geography.region must be text or null")
        else:
            result["region"] = region.strip() or None
    language = _language_code(language_raw)
    if language:
        result["language_code"] = language
    return result


def _core_settings(src: Mapping[str, Any]) -> dict[str, Any]:
    currency = normalize_currency(src.get("currency"))
    if currency is None:
        raise CollectError("settings.currency is required")
    vertical = normalize_vertical(src.get("vertical"))
    if vertical is None:
        raise CollectError("settings.vertical is required")
    horizon = src.get("horizon_months", src.get("horizon", 12))
    try:
        horizon_i = int(horizon)
    except (TypeError, ValueError) as exc:
        raise CollectError("settings.horizon_months must be a positive integer") from exc
    if horizon_i < 1:
        raise CollectError("settings.horizon_months must be a positive integer")
    if "monotonicity" not in src:
        raise CollectError("settings.monotonicity is required")
    monotonicity = src["monotonicity"]
    if not isinstance(monotonicity, bool):
        raise CollectError("settings.monotonicity must be a boolean")
    return {
        "currency": currency,
        "vertical": vertical,
        "horizon_months": horizon_i,
        "monotonicity": monotonicity,
    }


def _add_optional_settings(out: dict[str, Any], src: Mapping[str, Any]) -> None:
    if "client_budget" in src:
        out["client_budget"] = client_budget(src.get("client_budget"))
    if src.get("max_pages_in_plan") is not None:
        out["max_pages_in_plan"] = int(src["max_pages_in_plan"])

    excluded = src.get("excluded_link_types")
    if excluded:
        items = _text_items(excluded, "excluded_link_types")
        unknown = set(items) - SOLD_LINK_TYPES
        if unknown:
            raise CollectError(
                "settings.excluded_link_types contains unsupported values: "
                + ", ".join(sorted(unknown))
            )
        out["excluded_link_types"] = items

    languages = src.get("languages")
    if languages:
        items = [str(item).strip() for item in languages if str(item).strip()]
        items = [item for item in items if 2 <= len(item) <= 3][:3]
        if items:
            out["languages"] = items

    for key in ("priority_pages", "anchor_wishes"):
        value = src.get(key)
        if value:
            out[key] = _text_items(value, key)


def _add_collection_limits(out: dict[str, Any], src: Mapping[str, Any]) -> None:
    for key, cap in (
        ("backlink_sample_limit", BACKLINK_SAMPLE_LIMIT),
        ("top_pages_limit", TOP_PAGES_LIMIT),
        ("organic_keywords_limit", ORGANIC_KEYWORDS_LIMIT),
    ):
        if src.get(key) is not None:
            out[key] = _positive_int_capped(src[key], key, cap)


def build_settings(settings: Mapping[str, Any] | None) -> dict[str, Any]:
    """Normalize the raw launch form into the raw-schema settings snapshot."""
    src = as_mapping(settings)
    out: dict[str, Any] = {
        "geography": _geography(src),
        **_core_settings(src),
    }
    _add_optional_settings(out, src)
    _add_collection_limits(out, src)
    return out
