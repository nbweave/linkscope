# -*- coding: utf-8 -*-
"""Raw/tariff/analysis ingest and live-check indexing."""

from __future__ import annotations

import math
import re

from typing import Any, Mapping, Sequence

from linkscope.plan.constants import (
    DEFAULT_MAX_PAGES,
    SOLD_TYPES,
    TARIFF_ALIASES,
    TYPE_ALIASES,
)
from linkscope.plan.models import KeywordHit, PageCheck
from linkscope.plan.support import (
    _as_bool,
    _as_decimal,
    _as_int,
    _as_number,
    _as_str,
    _deep_merge,
    _host_of,
    _is_homepage_url,
    _norm_url,
)
from linkscope.tariffs.profiles import tier_metadata

_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


def _extract_tariff_quantities(tariffs: Mapping[str, Any]) -> dict[str, dict[str, int]]:
    block = tariffs.get("tariffs") if isinstance(tariffs.get("tariffs"), Mapping) else tariffs
    if not isinstance(block, Mapping) or not block:
        raise ValueError("tariffs must be a non-empty mapping keyed by tier ids")
    if "tariff" in block and not isinstance(block["tariff"], Mapping):
        raise ValueError("plan is keyed by tier ids, not a scalar 'tariff' field")

    meta = tier_metadata(tariffs)
    found: dict[str, Mapping[str, Any]] = {}
    for raw_key, value in block.items():
        if not isinstance(value, Mapping):
            continue
        raw_str = str(raw_key).strip()
        if not raw_str:
            continue
        alias = TARIFF_ALIASES.get(raw_str.lower())
        canonical = alias if alias is not None and alias in meta.tier_order else raw_str
        found[canonical] = value
        if alias is not None and alias not in found:
            found[alias] = value

    if not found:
        raise ValueError("tariffs mapping contains no valid tier blocks")

    ordered_keys = [key for key in meta.tier_order if key in found]
    for key in found:
        if key not in ordered_keys and key not in TARIFF_ALIASES.values():
            ordered_keys.append(key)
    if not ordered_keys:
        ordered_keys = list(found.keys())

    out: dict[str, dict[str, int]] = {}
    for key in ordered_keys:
        item = found[key]
        raw_qty = item.get("quantities") if isinstance(item.get("quantities"), Mapping) else item
        qty = {kind: 0 for kind in SOLD_TYPES}
        if isinstance(raw_qty, Mapping):
            for raw_kind, raw_value in raw_qty.items():
                kind = TYPE_ALIASES.get(str(raw_kind).strip().lower())
                if kind is None:
                    continue
                qty[kind] = max(0, int(raw_value or 0))
        out[key] = qty
    return out


def _merge_settings(
    raw: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    settings: Mapping[str, Any] | None,
) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for blob in (raw.get("settings"), tariffs.get("settings"), settings):
        if isinstance(blob, Mapping):
            merged = _deep_merge(merged, dict(blob))
    geo = merged.get("geography")
    if not isinstance(geo, Mapping) or not geo.get("price_geo"):
        raise ValueError("settings.geography.price_geo is required")
    return merged


def _snapshot_geography(geo_in: Mapping[str, Any]) -> dict[str, Any]:
    from linkscope.constants import canon_price_geo

    raw_geo = str(geo_in["price_geo"]).strip()
    try:
        price_geo = canon_price_geo(raw_geo)
    except ValueError:
        price_geo = raw_geo.lower()
    geo: dict[str, Any] = {"price_geo": price_geo}
    for key in ("country_code", "region", "language_code"):
        if key in geo_in:
            geo[key] = geo_in[key]
    return geo


def _snapshot_max_pages(settings: Mapping[str, Any], max_pages: int | None) -> int | None:
    if max_pages is not None:
        return int(max_pages)
    raw = settings.get("max_pages_in_plan")
    if raw:
        return int(raw)
    return None


def _snapshot_excluded_link_types(settings: Mapping[str, Any]) -> list[str] | None:
    excluded = settings.get("excluded_link_types")
    if not excluded:
        return None
    return [TYPE_ALIASES.get(str(item), str(item)) for item in excluded]


def _settings_snapshot(
    settings: Mapping[str, Any],
    *,
    max_pages: int | None,
    client_homepage_url: str | None,
) -> dict[str, Any]:
    out: dict[str, Any] = {"geography": _snapshot_geography(settings["geography"])}
    if client_homepage_url:
        out["client_homepage_url"] = client_homepage_url
    currency = settings.get("currency")
    if isinstance(currency, str) and _CURRENCY_RE.fullmatch(currency.strip().upper()):
        out["currency"] = currency.strip().upper()
    vertical = settings.get("vertical")
    if isinstance(vertical, str) and vertical.strip():
        out["vertical"] = vertical.strip().lower()
    max_pages_val = _snapshot_max_pages(settings, max_pages)
    if max_pages_val is not None:
        out["max_pages_in_plan"] = max_pages_val
    excluded = _snapshot_excluded_link_types(settings)
    if excluded is not None:
        out["excluded_link_types"] = excluded
    languages = settings.get("languages")
    if languages:
        out["languages"] = list(languages)
    priority = settings.get("priority_pages")
    if priority:
        out["priority_pages"] = list(priority)
    return out


def _resolve_max_pages(settings: Mapping[str, Any], override: int | None) -> int:
    if override is not None:
        return max(1, int(override))
    raw = settings.get("max_pages_in_plan")
    if raw:
        return max(1, int(raw))
    return DEFAULT_MAX_PAGES


def _homepage_and_domain(
    raw: Mapping[str, Any],
    settings: Mapping[str, Any],
) -> tuple[str | None, str | None]:
    client = raw.get("client") if isinstance(raw.get("client"), Mapping) else {}
    domain = (
        _as_str(client.get("domain"))
        or _as_str(raw.get("domain"))
        or _as_str(raw.get("client") if isinstance(raw.get("client"), str) else None)
    )
    priority = settings.get("priority_pages") or []
    top_pages = []
    if isinstance(client, Mapping):
        top_pages = list(client.get("top_pages") or [])
    top_pages.extend(raw.get("top_pages") or [])
    for item in top_pages:
        if isinstance(item, Mapping):
            url = item.get("url")
        else:
            url = item
        if url and _is_homepage_url(str(url), domain):
            return _norm_url(str(url)), domain or _host_of(str(url))
    for url in priority:
        if url and _is_homepage_url(str(url), domain):
            return _norm_url(str(url)), domain or _host_of(str(url))
    if domain:
        return _norm_url(f"https://{domain.strip('/')}/"), domain
    keywords = _extract_keywords(raw)
    if keywords:
        host = _host_of(keywords[0].url)
        if host:
            return _norm_url(f"https://{host}/"), host
    return None, domain


def _whole_number(value: Any) -> int | None:
    """An integer or an integral finite float; never a bool, string or other float."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    return None


def _extract_keywords(raw: Mapping[str, Any]) -> list[KeywordHit]:
    client = raw.get("client") if isinstance(raw.get("client"), Mapping) else {}
    rows = []
    for blob in (client.get("organic_keywords"), raw.get("organic_keywords")):
        if isinstance(blob, Sequence) and not isinstance(blob, (str, bytes)):
            rows.extend(blob)
    hits: list[KeywordHit] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        keyword = row.get("keyword")
        if not keyword:
            continue
        url = row.get("best_position_url") or row.get("url")
        if not url:
            continue
        position = row.get("best_position")
        if position is None:
            position = row.get("position")
        pos = _whole_number(position)
        if pos is not None and pos < 1:
            pos = None
        vol = _whole_number(row.get("volume"))
        hits.append(
            KeywordHit(
                keyword=str(keyword),
                url=_norm_url(str(url)),
                position=pos,
                volume=None if vol is None or vol < 0 else vol,
            )
        )
    return hits


def _extract_structure_urls(raw: Mapping[str, Any]) -> list[str]:
    client = raw.get("client") if isinstance(raw.get("client"), Mapping) else {}
    blobs = [client.get("site_structure"), raw.get("site_structure")]
    urls: list[str] = []
    for blob in blobs:
        if not isinstance(blob, Mapping):
            continue
        pages = blob.get("pages") or []
        if blob.get("available") is False:
            continue
        for item in pages:
            if isinstance(item, Mapping) and item.get("url"):
                urls.append(_norm_url(str(item["url"])))
            elif isinstance(item, str) and item:
                urls.append(_norm_url(item))
    return list(dict.fromkeys(urls))


def _homepage_ur_below_competitors(analysis: Mapping[str, Any] | None) -> bool:
    """Return True when client root-URL rating is below the competitor mean."""

    if not isinstance(analysis, Mapping):
        return False
    client = analysis.get("client")
    client_ur = _extract_url_rating(client if isinstance(client, Mapping) else None)
    if client_ur is None:
        return False
    competitors = analysis.get("competitors")
    if not isinstance(competitors, Sequence) or isinstance(competitors, (str, bytes)):
        return False
    values: list[float] = []
    for item in competitors:
        if not isinstance(item, Mapping):
            continue
        ur = _extract_url_rating(item)
        if ur is not None:
            values.append(ur)
    if not values:
        return False
    mean = sum(values) / len(values)
    return client_ur < mean


def _extract_url_rating(block: Mapping[str, Any] | None) -> float | None:
    if not isinstance(block, Mapping):
        return None
    metrics = block.get("metrics")
    if not isinstance(metrics, Mapping):
        return None
    return _as_number(metrics.get("url_rating"))


def _extract_analysis_backlink_candidates(analysis: Mapping[str, Any] | None) -> list[Any]:
    if not isinstance(analysis, Mapping):
        return []
    candidates: list[Any] = []
    client = analysis.get("client")
    if isinstance(client, Mapping):
        metrics = client.get("metrics") if isinstance(client.get("metrics"), Mapping) else client
        candidates.append(metrics.get("backlinks") if isinstance(metrics, Mapping) else None)
    metrics_map = analysis.get("metrics")
    if isinstance(metrics_map, Mapping):
        domain = (
            _as_str(analysis.get("client"))
            if not isinstance(analysis.get("client"), Mapping)
            else analysis["client"].get("domain")
        )
        if domain and isinstance(metrics_map.get(domain), Mapping):
            candidates.append(metrics_map[domain].get("backlinks"))
    return candidates


def _extract_raw_backlink_candidates(raw: Mapping[str, Any]) -> list[Any]:
    candidates: list[Any] = []
    client = raw.get("client") if isinstance(raw.get("client"), Mapping) else {}
    if isinstance(client, Mapping):
        metrics = client.get("metrics") if isinstance(client.get("metrics"), Mapping) else client
        if isinstance(metrics, Mapping):
            candidates.append(metrics.get("backlinks"))
    candidates.append(raw.get("backlinks"))
    domains = raw.get("domains")
    if isinstance(domains, Mapping):
        domain = _as_str(client.get("domain")) if isinstance(client, Mapping) else None
        if domain and isinstance(domains.get(domain), Mapping):
            candidates.append(domains[domain].get("backlinks"))
    return candidates


def _extract_backlinks(
    raw: Mapping[str, Any],
    analysis: Mapping[str, Any] | None,
) -> int | None:
    candidates = _extract_analysis_backlink_candidates(analysis) + _extract_raw_backlink_candidates(raw)
    for item in candidates:
        number = _as_int(item)
        if number is not None:
            return number
    return None


def _extract_existing_anchors(raw: Mapping[str, Any]) -> set[str]:
    client = raw.get("client") if isinstance(raw.get("client"), Mapping) else {}
    rows = []
    for blob in (client.get("anchors"), raw.get("anchors")):
        if isinstance(blob, Sequence) and not isinstance(blob, (str, bytes)):
            rows.extend(blob)
    texts: set[str] = set()
    for row in rows:
        if isinstance(row, Mapping) and row.get("anchor"):
            texts.add(str(row["anchor"]).strip().lower())
        elif isinstance(row, str) and row.strip():
            texts.add(row.strip().lower())
    return texts


def _index_checks(
    page_checks: Sequence[Mapping[str, Any]] | None,
) -> tuple[dict[str, PageCheck], bool]:
    if not page_checks:
        return {}, False
    index: dict[str, PageCheck] = {}
    for row in page_checks:
        if not isinstance(row, Mapping) or not row.get("url"):
            continue
        url = _norm_url(str(row["url"]))
        gap = row.get("page_gap")
        checked_at = row.get("checked_at")
        index[url] = PageCheck(
            url=url,
            response_code=_as_int(row.get("response_code")),
            indexable=_as_bool(row.get("indexable")),
            has_redirect=_as_bool(row.get("has_redirect")),
            redirect_target=_as_str(row.get("redirect_target")),
            # Keep timestamp evidence byte-for-byte. Unlike descriptive text,
            # trimming here could turn an invalid supplied value into an
            # RFC3339 instant and authorize a client page.
            checked_at=checked_at if isinstance(checked_at, str) else None,
            is_commercial=_as_bool(row.get("is_commercial")),
            is_informational=_as_bool(row.get("is_informational")),
            page_gap=_as_decimal(gap) if gap is not None else None,
        )
    return index, True
