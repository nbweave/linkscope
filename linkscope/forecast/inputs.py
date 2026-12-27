"""Resolve supported analysis and tariff document dialects for forecasting."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from linkscope.forecast.constants import TARIFF_ALIASES
from linkscope.forecast.formulas import compute_age_difference, donor_ratio_at_month
from linkscope.forecast.models import AgeDifference, ForecastFailed, ForecastSettings
from linkscope.tariffs.profiles import tier_metadata


@dataclass
class ResolvedInputs:
    current: float
    mean_traffic: float
    age_diff: float | None
    age_excluded: tuple[str, ...]
    age_missing: bool
    client_age_missing: bool
    assortment_d: float | None
    pages_missing: bool
    client_donors: float
    mean_donors: float
    t_median: float
    k_retention: float | None
    d_growth: dict[str, float]
    run_id: str

    def ratio_at(self, month: int, d_growth: float, cfg: ForecastSettings) -> float:
        return donor_ratio_at_month(
            self.client_donors,
            self.mean_donors,
            month,
            d_growth,
            t_median=self.t_median,
            growing_denominator=cfg.growing_denominator,
        )


def resolve_inputs(
    analysis: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    cfg: ForecastSettings,
) -> ResolvedInputs:
    bag = _forecast_bag(analysis)
    current = _first_number(
        bag.get("client_organic_traffic"),
        _metric_from_subject(analysis, client=True, key="url_traffic"),
    )
    mean_traffic = _first_number(
        bag.get("average_competitor_organic_traffic"),
        _average_metric(analysis, "url_traffic"),
        _mean_competitor_metric(analysis, "url_traffic"),
    )
    if current is None:
        raise ForecastFailed("client current organic traffic is missing; forecast cannot run")
    if mean_traffic is None:
        raise ForecastFailed("competitor average organic traffic is missing; forecast cannot run")
    if mean_traffic == 0:
        raise ForecastFailed(
            "competitor average organic traffic is zero; comparison is meaningless (FAILED)",
        )
    if current < 0 or mean_traffic < 0:
        raise ForecastFailed("organic traffic cannot be negative")

    age = _resolve_age(analysis, bag)
    assortment_d, pages_missing = _resolve_assortment(analysis, bag)

    client_donors, mean_donors, _ = _resolve_donors(analysis, bag)
    if mean_donors == 0:
        raise ForecastFailed(
            "competitor average referring domains is zero; comparison is meaningless (FAILED)",
        )

    volume = tariffs.get("volume")
    k_retention = _first_number(
        cfg.k_retention,
        volume.get("k") if isinstance(volume, Mapping) else None,
        tariffs.get("k"),
        tariffs.get("retention_k"),
    )
    t_median = _first_number(
        volume.get("T_median") if isinstance(volume, Mapping) else None,
        tariffs.get("T_median"),
        0.0,
    )
    assert t_median is not None
    d_growth = _resolve_d_growth(tariffs, k_retention)

    run_id = (
        cfg.run_id
        or _as_text(analysis.get("run_id"))
        or _as_text(tariffs.get("run_id"))
        or "forecast"
    )
    return ResolvedInputs(
        current=float(current),
        mean_traffic=float(mean_traffic),
        age_diff=age.years,
        age_excluded=age.excluded_domains,
        age_missing=age.years is None or bool(age.excluded_domains) or age.client_age_missing,
        client_age_missing=age.client_age_missing,
        assortment_d=assortment_d,
        pages_missing=pages_missing,
        client_donors=client_donors,
        mean_donors=mean_donors,
        t_median=float(t_median),
        k_retention=k_retention,
        d_growth=d_growth,
        run_id=run_id,
    )


def _resolve_age(
    analysis: Mapping[str, Any],
    bag: Mapping[str, Any],
) -> AgeDifference:
    given = optional_float(bag.get("age_difference_years"), allow_metric=True)
    if given is None:
        given = optional_float(bag.get("age_difference"), allow_metric=True)
    excluded_listed = tuple(
        str(item) for item in (bag.get("age_excluded_subjects") or ()) if item
    )
    client_age = optional_float(bag.get("client_age_years"), allow_metric=True)
    if client_age is None:
        client_age = _subject_age(analysis, client=True)
    competitor_ages = _competitor_ages(analysis, bag)
    computed = compute_age_difference(client_age, competitor_ages)
    excluded = computed.excluded_domains or excluded_listed
    if given is not None:
        return AgeDifference(
            years=max(0.0, float(given)),
            excluded_domains=excluded,
            client_age_missing=False,
        )
    if computed.years is not None:
        return AgeDifference(
            years=computed.years,
            excluded_domains=excluded,
            client_age_missing=False,
        )
    return AgeDifference(
        years=None,
        excluded_domains=excluded,
        client_age_missing=computed.client_age_missing or client_age is None,
    )


def _resolve_assortment(
    analysis: Mapping[str, Any],
    bag: Mapping[str, Any],
) -> tuple[float | None, bool]:
    ratio = optional_float(bag.get("assortment_ratio"), allow_metric=True)
    if ratio is not None:
        return float(ratio), False
    client_pages = optional_float(bag.get("client_indexed_pages"), allow_metric=True)
    if client_pages is None:
        client_pages = _subject_pages(analysis, client=True)
    mean_pages = optional_float(
        bag.get("average_competitor_indexed_pages"),
        allow_metric=True,
    )
    if mean_pages is None:
        mean_pages = _mean_competitor_pages(analysis, bag)
    if client_pages is None or mean_pages is None or mean_pages == 0:
        return None, True
    return float(client_pages) / float(mean_pages), False


def _mean_competitor_pages(
    analysis: Mapping[str, Any],
    bag: Mapping[str, Any],
) -> float | None:
    """Average the competitors' indexed pages, or return None when unknown.

    Per-subject pages come first; the listed ``competitor_indexed_pages`` map
    is a fallback consulted only when the subject sweep found nothing at all,
    and it holds plain numbers rather than metric objects. Note that
    :func:`_subject_pages_from_body` reports a genuine zero as absent, so a
    competitor with zero indexed pages does not contribute here.
    """
    pages: list[float] = []
    for _domain, body in _iter_competitors(analysis):
        value = _subject_pages_from_body(body)
        if value is not None:
            pages.append(value)
    listed_pages = bag.get("competitor_indexed_pages")
    if not pages and isinstance(listed_pages, Mapping):
        for value in listed_pages.values():
            parsed = optional_float(value)
            if parsed is not None:
                pages.append(parsed)
    return sum(pages) / len(pages) if pages else None


def _resolve_donors(
    analysis: Mapping[str, Any],
    bag: Mapping[str, Any],
) -> tuple[float, float, float]:
    client = _first_number(
        bag.get("client_donors"),
        bag.get("client_referring_domains"),
        _metric_from_subject(analysis, client=True, key="referring_domains"),
    )
    mean = _first_number(
        bag.get("average_competitor_donors"),
        bag.get("average_competitor_referring_domains"),
        _average_metric(analysis, "referring_domains"),
        _mean_competitor_metric(analysis, "referring_domains"),
    )
    ratio = optional_float(bag.get("link_mass_ratio"), allow_metric=True)
    if ratio is None:
        ratio = optional_float(
            bag.get("link_mass_ratio_referring_domains"),
            allow_metric=True,
        )
    if ratio is None:
        ratio = optional_float(
            bag.get("link_mass_ratio_non_spam"),
            allow_metric=True,
        )
    if client is not None and mean is not None:
        if mean == 0:
            return float(client), 0.0, 0.0
        return float(client), float(mean), float(client) / float(mean)
    if ratio is not None and mean is not None:
        return float(ratio) * float(mean), float(mean), float(ratio)
    if ratio is not None and client is not None and ratio != 0:
        return float(client), float(client) / float(ratio), float(ratio)
    if ratio is not None:
        return float(ratio), 1.0, float(ratio)
    raise ForecastFailed("link mass ratio is missing; K_links cannot be computed")


def _resolve_d_growth(
    tariffs: Mapping[str, Any],
    k_retention: float | None,
) -> dict[str, float]:
    raw_map = _tariff_map(tariffs)
    meta = tier_metadata(tariffs)
    order = meta.tier_order
    return {
        tariff_id: _d_growth_one(raw_map.get(tariff_id), k_retention)
        for tariff_id in order
    }


def _tariff_map(tariffs: Mapping[str, Any]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    inner = tariffs.get("tariffs")
    if isinstance(inner, Mapping):
        for key, value in inner.items():
            raw_key = str(key).strip()
            canonical = TARIFF_ALIASES.get(raw_key.lower(), raw_key)
            found[canonical] = value
            found[raw_key] = value
    packages = tariffs.get("packages")
    if isinstance(packages, Mapping):
        block = packages.get("standard_types") or packages.get("with_other_types")
        if isinstance(block, Mapping):
            for key, value in block.items():
                raw_key = str(key).strip()
                canonical = TARIFF_ALIASES.get(raw_key.lower(), raw_key)
                if canonical not in found:
                    found[canonical] = value
                if raw_key not in found:
                    found[raw_key] = value
    for key, value in tariffs.items():
        canonical = TARIFF_ALIASES.get(str(key).strip().lower())
        if canonical and canonical not in found and key not in {
            "volume",
            "tariffs",
            "packages",
            "k",
        }:
            found[canonical] = value
    return found


def _d_growth_one(tariff: Any, k_retention: float | None) -> float:
    if tariff is None:
        return 0.0
    if is_number(tariff):
        if k_retention is None:
            return 0.0
        return float(tariff) * float(k_retention)
    if not isinstance(tariff, Mapping):
        return 0.0
    monthly = optional_float(tariff.get("D_monthly"))
    if monthly is not None:
        return float(monthly)
    links = optional_float(tariff.get("L"))
    if links is None:
        links = _quantity_sum(tariff)
    if links is None or k_retention is None:
        return 0.0
    return float(links) * float(k_retention)


def _quantity_sum(tariff: Mapping[str, Any]) -> float | None:
    quantities = tariff.get("quantities")
    if isinstance(quantities, Mapping):
        total = 0.0
        seen = False
        for value in quantities.values():
            quantity = (
                optional_float(value.get("quantity"))
                if isinstance(value, Mapping)
                else optional_float(value)
            )
            if quantity is not None:
                total += quantity
                seen = True
        return total if seen else None
    types = tariff.get("types")
    if isinstance(types, Mapping):
        total = 0.0
        seen = False
        for value in types.values():
            if isinstance(value, Mapping):
                quantity = optional_float(value.get("quantity"))
                if quantity is not None:
                    total += quantity
                    seen = True
        return total if seen else None
    return None


def _forecast_bag(analysis: Mapping[str, Any]) -> Mapping[str, Any]:
    bag = analysis.get("forecast_inputs")
    return bag if isinstance(bag, Mapping) else analysis


def _iter_competitors(
    analysis: Mapping[str, Any],
) -> Iterable[tuple[str, Mapping[str, Any]]]:
    """Yield ``(domain, body)`` from the first competitor dialect present.

    The three dialects are mutually exclusive and tried in a fixed order: an
    explicit ``competitors`` list, an explicit ``competitors`` mapping, then
    the ``metrics`` block with the client row filtered out. Yield order is
    observable, because the domains of competitors whose age cannot be parsed
    reach the client-facing age diagnostic as a joined string, so each dialect
    helper preserves its source order exactly.
    """
    competitors = analysis.get("competitors")
    metrics = analysis.get("metrics")
    if isinstance(competitors, list):
        yield from _competitors_from_list(competitors, metrics)
        return
    if isinstance(competitors, Mapping):
        yield from _competitors_from_mapping(competitors)
        return
    if isinstance(metrics, Mapping):
        yield from _competitors_from_metrics(metrics, analysis.get("client"))


def _competitors_from_list(
    competitors: list[Any],
    metrics: Any,
) -> Iterable[tuple[str, Mapping[str, Any]]]:
    """Yield from the list dialect, whose items may be domains or subjects.

    A string item carries no body of its own and borrows the matching
    ``metrics`` row when there is one. A mapping item is itself the body.
    Any other item type is skipped silently.
    """
    for item in competitors:
        if isinstance(item, str):
            body: Mapping[str, Any] = {}
            if isinstance(metrics, Mapping) and isinstance(metrics.get(item), Mapping):
                body = {"metrics": metrics[item]}
            yield item, body
        elif isinstance(item, Mapping):
            domain = str(item.get("domain") or item.get("host") or "")
            yield domain, item


def _competitors_from_mapping(
    competitors: Mapping[str, Any],
) -> Iterable[tuple[str, Mapping[str, Any]]]:
    """Yield from the domain-keyed dialect, coercing a non-mapping body to empty."""
    for domain, body in competitors.items():
        yield str(domain), body if isinstance(body, Mapping) else {}


def _competitors_from_metrics(
    metrics: Mapping[str, Any],
    client: Any,
) -> Iterable[tuple[str, Mapping[str, Any]]]:
    """Yield from the metrics-only dialect, dropping the client's own row.

    The client may be named directly or by a ``domain`` field. When it is
    neither, no row is filtered.
    """
    client_name = client if isinstance(client, str) else None
    if isinstance(client, Mapping):
        client_name = client.get("domain")
    for domain, body in metrics.items():
        if domain == client_name:
            continue
        if isinstance(body, Mapping):
            yield str(domain), {"metrics": body}


def _client_subject(analysis: Mapping[str, Any]) -> Mapping[str, Any]:
    client = analysis.get("client")
    if isinstance(client, Mapping):
        return client
    if isinstance(client, str):
        metrics = analysis.get("metrics")
        if isinstance(metrics, Mapping) and isinstance(metrics.get(client), Mapping):
            return {"domain": client, "metrics": metrics[client]}
        return {"domain": client}
    return {}


def _metric_from_subject(
    analysis: Mapping[str, Any],
    *,
    client: bool,
    key: str,
) -> float | None:
    if client:
        return _metric_from_body(_client_subject(analysis), key)
    return None


def _metric_from_body(body: Mapping[str, Any], key: str) -> float | None:
    metrics = body.get("metrics")
    if isinstance(metrics, Mapping):
        if key in metrics:
            return optional_float(metrics.get(key), allow_metric=True)
        return optional_float(metrics.get(key), allow_metric=True)
    return optional_float(body.get(key), allow_metric=True)


def _average_metric(analysis: Mapping[str, Any], key: str) -> float | None:
    averages = analysis.get("averages")
    if not isinstance(averages, Mapping):
        return None
    if key in averages:
        return optional_float(averages.get(key), allow_metric=True)
    values = averages.get("values")
    if isinstance(values, Mapping):
        return optional_float(values.get(key), allow_metric=True)
    return None


def _mean_competitor_metric(analysis: Mapping[str, Any], key: str) -> float | None:
    values: list[float] = []
    for _domain, body in _iter_competitors(analysis):
        parsed = _metric_from_body(body, key)
        if parsed is not None:
            values.append(parsed)
    return sum(values) / len(values) if values else None


def _subject_age(analysis: Mapping[str, Any], *, client: bool) -> float | None:
    if not client:
        return None
    body = _client_subject(analysis)
    return optional_float(body.get("age_years"), allow_metric=True) or optional_float(
        body.get("domain_age"),
        allow_metric=True,
    )


def _subject_pages(analysis: Mapping[str, Any], *, client: bool) -> float | None:
    if not client:
        return None
    return _subject_pages_from_body(_client_subject(analysis))


def _subject_pages_from_body(body: Mapping[str, Any]) -> float | None:
    return optional_float(body.get("indexed_pages"), allow_metric=True) or optional_float(
        body.get("pages"),
        allow_metric=True,
    )


def _competitor_ages(
    analysis: Mapping[str, Any],
    bag: Mapping[str, Any],
) -> list[tuple[str, float | None]]:
    output: list[tuple[str, float | None]] = []
    listed = bag.get("competitor_age_years")
    if isinstance(listed, Mapping):
        for domain, value in listed.items():
            output.append((str(domain), optional_float(value, allow_metric=True)))
        return output
    if isinstance(listed, list):
        for item in listed:
            if isinstance(item, Mapping):
                output.append(
                    (
                        str(item.get("domain") or ""),
                        optional_float(
                            item.get("age_years") or item.get("domain_age"),
                            allow_metric=True,
                        ),
                    )
                )
        if output:
            return output
    for domain, body in _iter_competitors(analysis):
        if "age_years" not in body and "domain_age" not in body:
            continue
        age = optional_float(body.get("age_years"), allow_metric=True)
        if age is None:
            age = optional_float(body.get("domain_age"), allow_metric=True)
        output.append((domain, age))
    return output


def optional_float(value: Any, *, allow_metric: bool = False) -> float | None:
    if value is None:
        return None
    if is_number(value):
        try:
            number = float(value)
        except OverflowError as exc:
            raise ForecastFailed("forecast input number exceeds finite range") from exc
        if not math.isfinite(number):
            raise ForecastFailed("forecast input number is not finite")
        return number
    if allow_metric and isinstance(value, Mapping):
        if value.get("available") is False:
            return None
        return optional_float(value.get("value"), allow_metric=False)
    return None


def _first_number(*values: Any) -> float | None:
    for value in values:
        parsed = optional_float(value, allow_metric=True)
        if parsed is not None:
            return parsed
    return None


def is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _as_text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None
