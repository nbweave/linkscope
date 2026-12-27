# -*- coding: utf-8 -*-
"""Parsers and collect-mapping fragments for pipeline settings."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Sequence

from linkscope.constants import (
    MVP_CLASSIFICATION_SAMPLE_LIMIT,
    MVP_ORGANIC_KEYWORDS_LIMIT,
    MVP_TOP_PAGES_LIMIT,
    SOLD_LINK_TYPES,
    canon_price_geo,
)
from linkscope.pipeline.stages import PipelineError
from linkscope.tariffs.constants import PRICE_GEO_TO_GEO
from linkscope.tariffs.models import TariffsInputError
from linkscope.tariffs.prices import GEO_ALIASES
from linkscope.tariffs.support import budget_fields, exact_tariff_targets, positive_money

if TYPE_CHECKING:
    # Annotation only. A runtime import cycles through settings.
    from linkscope.pipeline.settings import PipelineSettings


def _add_collect_identity(
    out: dict[str, Any],
    settings: PipelineSettings,
) -> None:
    if settings.country_code is not None:
        out["geography"]["country_code"] = settings.country_code
        out["country_code"] = settings.country_code
    if settings.region is not None:
        out["geography"]["region"] = settings.region
        out["region"] = settings.region
    if settings.language_code is not None:
        out["geography"]["language_code"] = settings.language_code
        out["language_code"] = settings.language_code


def _add_collect_sequences(
    out: dict[str, Any],
    settings: PipelineSettings,
) -> None:
    if settings.priority_pages is not None:
        out["priority_pages"] = settings.priority_pages
    if settings.anchor_wishes is not None:
        out["anchor_wishes"] = settings.anchor_wishes
    if settings.excluded_link_types is not None:
        out["excluded_link_types"] = settings.excluded_link_types


def _add_collect_limits(
    out: dict[str, Any],
    limits: tuple[int | None, int | None, int | None],
) -> None:
    for key, value in zip(
        (
            "backlink_sample_limit",
            "top_pages_limit",
            "organic_keywords_limit",
        ),
        limits,
        strict=True,
    ):
        if value is not None:
            out[key] = value


def _add_collect_input_evidence(
    out: dict[str, Any],
    settings: PipelineSettings,
    currency: str,
) -> None:
    if settings.horizon is not None:
        out["horizon_months"] = int(settings.horizon)
    if settings.client_budget is not None:
        out["client_budget"] = {
            "amount": float(settings.client_budget),
            "currency": settings.client_budget_currency or currency,
            "period": settings.client_budget_period,
        }
    if settings.domain_ages is not None:
        out["domain_ages"] = dict(settings.domain_ages)
    if settings.indexed_pages is not None:
        out["indexed_pages"] = dict(settings.indexed_pages)
    if settings.site_structure is not None:
        out["site_structure"] = settings.site_structure


def _add_collect_model_controls(
    out: dict[str, Any],
    settings: PipelineSettings,
) -> None:
    if settings.k is not None:
        out["k"] = settings.k
    if settings.shares is not None:
        out["shares"] = dict(settings.shares)
    if settings.g_basis is not None:
        out["g_basis"] = settings.g_basis
    if int(settings.exact_nonspam_row_budget or 0) > 0:
        out["exact_nonspam_row_budget"] = int(settings.exact_nonspam_row_budget)
    if settings.structure_transport is not None:
        out["structure_transport"] = settings.structure_transport
    if settings.rdap_transport is not None:
        out["rdap_transport"] = settings.rdap_transport


def _facade():
    """The settings module, imported when a helper runs.

    Sibling parsers stay bound on linkscope.pipeline.settings. A call through this
    module sees a monkeypatch of that name. Importing settings at load time
    would cycle, because settings imports this leaf while it is loading.
    """
    import linkscope.pipeline.settings as settings

    return settings


def _normalise_depth_caps(
    backlink_sample_limit: Any,
    top_pages_limit: Any,
    organic_keywords_limit: Any,
) -> tuple[int | None, int | None, int | None]:
    """Normalise direct settings and enforce configured collection depth caps."""
    depth_cap = _facade()._depth_cap
    return (
        depth_cap(
            backlink_sample_limit,
            "backlink_sample_limit",
            MVP_CLASSIFICATION_SAMPLE_LIMIT,
        ),
        depth_cap(top_pages_limit, "top_pages_limit", MVP_TOP_PAGES_LIMIT),
        depth_cap(
            organic_keywords_limit,
            "organic_keywords_limit",
            MVP_ORGANIC_KEYWORDS_LIMIT,
        ),
    )


def _tariff_geo_key(geo: str) -> str | None:
    """Resolve a launch market key to a built-in tariff geo (tier1 / tier2 / emerging), or None."""
    key = str(geo).strip().lower()
    direct = GEO_ALIASES.get(key)
    if direct is not None:
        return direct
    try:
        price_geo = canon_price_geo(key)
    except ValueError:
        return None
    return PRICE_GEO_TO_GEO.get(price_geo)


def _normalise_launch_identity(parsed: PipelineSettings) -> None:
    facade = _facade()
    if not str(parsed.geo).strip():
        raise PipelineError("geo is required")
    if not str(parsed.vertical).strip():
        raise PipelineError("vertical is required")
    parsed.country_code = facade._optional_code(
        parsed.country_code, "country_code", lengths={2}, uppercase=True
    )
    parsed.language_code = facade._optional_code(
        parsed.language_code, "language_code", lengths={2, 3}, uppercase=False
    )
    parsed.region = facade._optional_text(parsed.region)
    parsed.priority_pages = facade._optional_text_sequence(
        parsed.priority_pages, "priority_pages"
    )
    parsed.anchor_wishes = facade._optional_text_sequence(
        parsed.anchor_wishes, "anchor_wishes"
    )
    parsed.excluded_link_types = facade._optional_text_sequence(
        parsed.excluded_link_types, "excluded_link_types"
    )
    if parsed.excluded_link_types is not None:
        unknown = set(parsed.excluded_link_types) - SOLD_LINK_TYPES
        if unknown:
            raise PipelineError(
                "excluded_link_types contains unsupported values: "
                + ", ".join(sorted(unknown))
            )


def _normalise_collection_controls(parsed: PipelineSettings) -> None:
    facade = _facade()
    parsed.exact_nonspam_row_budget = facade._exact_nonspam_row_budget(
        parsed.exact_nonspam_row_budget
    )
    parsed.backlink_sample_limit = facade._depth_or_default(
        parsed.backlink_sample_limit,
        "backlink_sample_limit",
        MVP_CLASSIFICATION_SAMPLE_LIMIT,
        MVP_CLASSIFICATION_SAMPLE_LIMIT,
    )
    parsed.top_pages_limit = facade._depth_or_default(
        parsed.top_pages_limit,
        "top_pages_limit",
        MVP_TOP_PAGES_LIMIT,
        MVP_TOP_PAGES_LIMIT,
    )
    parsed.organic_keywords_limit = facade._depth_or_default(
        parsed.organic_keywords_limit,
        "organic_keywords_limit",
        MVP_ORGANIC_KEYWORDS_LIMIT,
        MVP_ORGANIC_KEYWORDS_LIMIT,
    )


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _optional_code(
    value: Any,
    name: str,
    *,
    lengths: set[int],
    uppercase: bool,
) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if len(text) not in lengths or not text.isascii() or not text.isalpha():
        allowed = " or ".join(str(length) for length in sorted(lengths))
        raise PipelineError(f"{name} must contain {allowed} letters")
    return text.upper() if uppercase else text.lower()


def _optional_text_sequence(
    value: Sequence[str] | None,
    name: str,
) -> tuple[str, ...] | None:
    if value is None:
        return None
    if isinstance(value, (str, bytes)):
        raise PipelineError(f"{name} must be a sequence, not a string")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        text = str(item).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return tuple(result)


def _optional_positive_int(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise PipelineError(f"{name} must be a positive integer")
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise PipelineError(f"{name} must be a positive integer") from exc
    if not number.is_finite() or number != number.to_integral_value() or number < 1:
        raise PipelineError(f"{name} must be a positive integer")
    return int(number)


def _depth_cap(value: Any, name: str, cap: int) -> int | None:
    parsed = _facade()._optional_positive_int(value, name)
    if parsed is not None and parsed > cap:
        raise PipelineError(f"{name} must be at most {cap}")
    return parsed


def _exact_nonspam_row_budget(value: Any) -> int:
    """Normalise the exact non-spam row ceiling. Zero, the default, disables it."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return 0
    if isinstance(value, bool):
        raise PipelineError("exact_nonspam_row_budget must be an integer")
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise PipelineError(
            "exact_nonspam_row_budget must be an integer"
        ) from exc
    if not number.is_finite() or number != number.to_integral_value():
        raise PipelineError("exact_nonspam_row_budget must be an integer")
    parsed = int(number)
    if parsed < 0:
        raise PipelineError("exact_nonspam_row_budget must be >= 0")
    return parsed


def _depth_or_default(value: Any, name: str, default: int, cap: int) -> int:
    parsed = _facade()._depth_cap(value, name, cap)
    result = default if parsed is None else parsed
    return result


def _budget_fields(
    raw: Any, fallback: float | Decimal | None
) -> tuple[Any, str | None, str]:
    if raw is None:
        return fallback, None, "month"
    try:
        return budget_fields(raw)
    except TariffsInputError as exc:
        raise PipelineError(str(exc)) from exc


def _positive_money(value: Any, name: str) -> Decimal:
    try:
        return positive_money(value, name)
    except TariffsInputError as exc:
        raise PipelineError(str(exc)) from exc


def _tariff_targets(
    value: Any,
    *,
    tier_order: Sequence[str] | None = None,
) -> dict[str, Decimal] | None:
    try:
        return exact_tariff_targets(value, tier_order=tier_order)
    except TariffsInputError as exc:
        raise PipelineError(str(exc)) from exc


def _optional_int(raw: Any, fallback: int | None) -> int | None:
    if raw is None:
        return fallback
    try:
        return int(raw)
    except (TypeError, ValueError, InvalidOperation):
        return fallback
