"""Select and normalize link-type shares from competitor evidence or profile defaults."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Mapping, Sequence

from linkscope.constants import NO_ELIGIBLE_MEASURED_QUERY
from linkscope.tariffs.assembly import EXAMPLE_NONSPAM_SHARES
from linkscope.tariffs.constants import ASSEMBLY_TO_SCHEMA, SCHEMA_TO_ASSEMBLY, ZERO
from linkscope.tariffs.inputs import Subjects
from linkscope.tariffs.models import TariffSettings, TariffsInputError
from linkscope.tariffs.prices import TYPE_KEYS
from linkscope.tariffs.support import optional_money


def _fallback_shares_for(settings: TariffSettings) -> dict[str, Decimal]:
    if settings.tier_profile is not None:
        return dict(settings.tier_profile.volume_policy.fallback_shares)
    return dict(EXAMPLE_NONSPAM_SHARES)


def resolve_shares(
    analysis: Mapping[str, Any],
    subjects_value: Subjects,
    settings: TariffSettings,
    *,
    paces_by_domain: Mapping[str, Decimal | None],
) -> dict[str, Decimal]:
    fallback = _fallback_shares_for(settings)
    if settings.shares is not None:
        mapped = to_assembly_shares(settings.shares, fallback=fallback)
        return apply_exclusions(mapped, settings.excluded_link_types, fallback=fallback)
    extracted = shares_from_analysis(analysis, subjects_value, paces_by_domain)
    if extracted:
        mapped = to_assembly_shares(extracted, fallback=fallback)
    else:
        mapped = dict(fallback)
    return apply_exclusions(mapped, settings.excluded_link_types, fallback=fallback)


def _chosen_share_domains(
    subjects_value: Subjects,
    paces_by_domain: Mapping[str, Decimal | None],
) -> list[str]:
    groups: dict[str, list[str]] = {"growing": [], "flat": [], "shrinking": []}
    for domain, _metrics in subjects_value.competitors:
        pace = paces_by_domain.get(domain)
        if pace is None:
            continue
        if pace > ZERO:
            groups["growing"].append(domain)
        elif pace == ZERO:
            groups["flat"].append(domain)
        else:
            groups["shrinking"].append(domain)
    return groups["growing"] or groups["flat"] or groups["shrinking"]


def _shares_from_by_domain(
    without: Mapping[str, Any],
    domains: Sequence[str],
) -> dict[str, Decimal] | None:
    by_domain = without.get("by_domain")
    if not isinstance(by_domain, Mapping):
        return None
    maps = []
    for domain in domains:
        cell = by_domain.get(domain)
        if isinstance(cell, Mapping):
            maps.append(cell)
    return mean_share_maps(maps) if maps else None


def _shares_from_competitor_rows(
    without: Mapping[str, Any],
    chosen_set: set[str],
) -> dict[str, Decimal] | None:
    competitors_block = without.get("competitors")
    if not isinstance(competitors_block, list):
        return None
    maps = []
    for item in competitors_block:
        if not isinstance(item, Mapping):
            continue
        domain = item.get("domain")
        if chosen_set and domain not in chosen_set:
            continue
        cats = item.get("categories", item)
        if isinstance(cats, Mapping):
            maps.append(cats)
    return mean_share_maps(maps) if maps else None


def shares_from_analysis(
    analysis: Mapping[str, Any],
    subjects_value: Subjects,
    paces_by_domain: Mapping[str, Decimal | None],
) -> dict[str, Decimal] | None:
    type_shares = analysis.get("type_shares")
    if not isinstance(type_shares, Mapping):
        return None
    without = type_shares.get("without_spam")
    if not isinstance(without, Mapping):
        return None

    chosen = _chosen_share_domains(subjects_value, paces_by_domain)
    domains = chosen or [domain for domain, _ in subjects_value.competitors]
    by_domain = _shares_from_by_domain(without, domains)
    if by_domain is not None:
        return by_domain

    competitor_rows = _shares_from_competitor_rows(without, set(chosen))
    if competitor_rows is not None:
        return competitor_rows

    average = without.get("competitor_average")
    if isinstance(average, Mapping):
        return flatten_share_cells(average)
    return None


def apply_exclusions(
    shares: Mapping[str, Decimal],
    excluded: Sequence[str],
    *,
    fallback: Mapping[str, Decimal] | None = None,
) -> dict[str, Decimal]:
    """Zero every excluded type, on the given shares and on the fallback alike."""
    base_fallback = EXAMPLE_NONSPAM_SHARES if fallback is None else fallback
    requested = {SCHEMA_TO_ASSEMBLY.get(raw, raw) for raw in excluded}
    excluded_keys = requested & (set(shares) | set(base_fallback))
    out = {key: (ZERO if key in excluded_keys else value) for key, value in shares.items()}
    positive = {key: value for key, value in out.items() if value > ZERO}
    if positive:
        return positive
    if not excluded_keys:
        return dict(base_fallback)
    filtered_fallback = {
        key: value
        for key, value in base_fallback.items()
        if key not in excluded_keys and value > ZERO
    }
    if filtered_fallback:
        return filtered_fallback
    raise TariffsInputError(
        "every link type with a positive share is excluded "
        f"({', '.join(sorted(excluded_keys))}); no type is left to carry the budget"
    )


def purchase_receivers(
    shares: Mapping[str, Decimal],
    prices: Mapping[str, Decimal],
    excluded: Sequence[str] = (),
) -> frozenset[str]:
    """Assembly keys that may receive a unit once a type is withheld."""
    banned = {SCHEMA_TO_ASSEMBLY.get(raw, raw) for raw in excluded}
    return frozenset(
        key
        for key, value in shares.items()
        if value > ZERO and prices.get(key, ZERO) > ZERO and key not in banned
    )


def withhold_articles(
    shares: Mapping[str, Decimal],
    prices: Mapping[str, Decimal],
    excluded: Sequence[str] = (),
) -> tuple[dict[str, Decimal], tuple[dict[str, Any], ...]]:
    """Assembly shares without articles, plus the record of what was withheld."""
    withheld = shares.get("article", ZERO)
    if withheld <= ZERO:
        return dict(shares), ()
    remaining = {key: value for key, value in shares.items() if key != "article"}
    if not purchase_receivers(remaining, prices, excluded):
        raise TariffsInputError(
            "articles are withheld because no selected plan page has an eligible "
            "own-page measured query, and no other permitted link type with a "
            "positive share and a price is left to carry the budget"
        )
    record = {
        "type": ASSEMBLY_TO_SCHEMA["article"],
        "reason": NO_ELIGIBLE_MEASURED_QUERY,
        "withheld_share": withheld,
    }
    return remaining, (record,)


def to_assembly_shares(
    raw: Mapping[str, Any],
    *,
    fallback: Mapping[str, Decimal] | None = None,
) -> dict[str, Decimal]:
    base_fallback = EXAMPLE_NONSPAM_SHARES if fallback is None else fallback
    out: dict[str, Decimal] = {key: ZERO for key in TYPE_KEYS}
    for key, value in raw.items():
        assembly_key = SCHEMA_TO_ASSEMBLY.get(str(key))
        if assembly_key is None:
            continue
        number = share_value(value)
        if number is None:
            continue
        out[assembly_key] = number
    if any(value > ZERO for value in out.values()):
        return out
    return dict(base_fallback)


def mean_share_maps(maps: Sequence[Mapping[str, Any]]) -> dict[str, Decimal]:
    acc: dict[str, Decimal] = {}
    n = Decimal(len(maps))
    for item in maps:
        flat = flatten_share_cells(item)
        for key, value in flat.items():
            acc[key] = acc.get(key, ZERO) + value
    return {key: value / n for key, value in acc.items()}


def flatten_share_cells(raw: Mapping[str, Any]) -> dict[str, Decimal]:
    out: dict[str, Decimal] = {}
    for key, value in raw.items():
        number = share_value(value)
        if number is None:
            continue
        out[str(key)] = number
    return out


def share_value(value: Any) -> Decimal | None:
    if isinstance(value, Mapping):
        if "share" in value:
            return optional_money(value.get("share"))
        if "value" in value:
            return optional_money(value.get("value"))
        return None
    return optional_money(value)
