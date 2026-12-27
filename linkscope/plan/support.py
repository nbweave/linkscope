# -*- coding: utf-8 -*-
"""Shared coerce, URL and merge helpers for the plan package."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse, urlunparse

from linkscope.plan.constants import (
    ANCHOR_CLASSES,
    _HOME_PAGE_TITLE,
    _PAGE_NAME_MISSING,
)
from linkscope.plan.models import SelectedPage

def _split_by_shares(total: int, shares: Mapping[str, Decimal]) -> dict[str, int]:
    return {
        key: value
        for key, value in zip(
            ANCHOR_CLASSES,
            _split_by_weights(total, [shares[key] for key in ANCHOR_CLASSES]),
        )
    }


def _split_by_weights(total: int, weights: Sequence[Decimal]) -> list[int]:
    if total <= 0:
        return [0] * len(weights)
    if not weights:
        return []
    cleaned = [max(Decimal("0"), _as_decimal(item)) for item in weights]
    mass = sum(cleaned)
    if mass <= 0:
        base, extra = divmod(total, len(cleaned))
        return [base + (1 if index < extra else 0) for index in range(len(cleaned))]
    exact = [Decimal(total) * item / mass for item in cleaned]
    floors = [int(item.to_integral_value(rounding=ROUND_DOWN)) for item in exact]
    leftover = total - sum(floors)
    order = sorted(
        range(len(cleaned)),
        key=lambda index: (exact[index] - floors[index], exact[index]),
        reverse=True,
    )
    for index in order[:leftover]:
        floors[index] += 1
    return floors


def _scale_to_hundred(
    values: Mapping[str, Decimal],
    *,
    total: Decimal = Decimal("100"),
) -> dict[str, Decimal]:
    mass = sum(values.values())
    if mass == 0:
        even = total / Decimal(len(values))
        return {key: even for key in values}
    return {key: total * values[key] / mass for key in values}


def _formulated_query(url: str, brand: str) -> str:
    path = urlparse(url).path.strip("/")
    if not path:
        return brand
    slug = path.split("/")[-1].replace("-", " ").replace("_", " ").strip()
    return slug or brand


def _slug_tokens(url: str) -> list[str]:
    path = urlparse(url).path.strip("/")
    if not path:
        return []
    slug = path.split("/")[-1].replace("_", "-")
    return [token for token in slug.split("-") if token]


def _ru_page_label(url: str) -> str | None:
    """Return None: URL slugs are not expanded into client-facing keywords."""
    _ = url
    return None


def _ru_page_title(url: str, *, is_home: bool) -> str:
    """Client-facing page name. Never a query and never a transliterated name.

    A URL slug supplies an address only. The label preserves that address and
    says that the name is missing; historical transliteration dictionaries do
    not establish the page's actual subject or a measured keyword.
    """
    if is_home:
        return _HOME_PAGE_TITLE
    parsed = urlparse(url)
    address = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    return _PAGE_NAME_MISSING.format(path=address)


def _is_cyrillic(text: str) -> bool:
    return any("\u0430" <= char.lower() <= "\u044f" or char == "\u0451" for char in text)


def _is_homepage_url(url: str, domain: str | None) -> bool:
    parsed = urlparse(_norm_url(url))
    path = parsed.path or "/"
    if path not in {"", "/"}:
        return False
    if not domain:
        return True
    host = (parsed.netloc or "").lower().removeprefix("www.")
    return host == domain.lower().removeprefix("www.")


def _brand_from_host(host: str) -> str:
    host = host.lower().removeprefix("www.")
    if not host:
        return "site"
    return host.split(".")[0]


def _host_of(url: str | None) -> str | None:
    if not url:
        return None
    parsed = urlparse(url if "://" in url else f"https://{url}")
    host = (parsed.netloc or "").lower().removeprefix("www.")
    return host or None


def _norm_url(url: str) -> str:
    text = url.strip()
    if not text:
        return text
    if "://" not in text:
        text = "https://" + text
    parsed = urlparse(text)
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    # Collapse repeated trailing slashes in one pass so /// and // share
    # the homepage identity. Mid-path slashes stay as written.
    path = (parsed.path or "/").rstrip("/") or "/"
    return urlunparse((scheme, netloc, path, "", parsed.query, ""))


def _best_position(page: SelectedPage) -> int | None:
    positions = [hit.position for hit in page.keywords if hit.position is not None]
    return min(positions) if positions else None


def _unique_diagnostics(items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[Any, ...]] = set()
    out: list[dict[str, Any]] = []
    for item in items:
        key = (item.get("code"), item.get("tariff"), item.get("detail"))
        if key in seen:
            continue
        seen.add(key)
        out.append(dict(item))
    return out


def _deep_merge(left: dict[str, Any], right: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(left)
    for key, value in right.items():
        if isinstance(value, Mapping) and isinstance(out.get(key), Mapping):
            out[key] = _deep_merge(dict(out[key]), value)
        else:
            out[key] = value
    return out


def _now_stamp() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _as_decimal(value: Decimal | int | float | str) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Mapping):
        if value.get("available") is False:
            return None
        if "value" in value:
            return _as_int(value["value"])
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Mapping):
        if value.get("available") is False:
            return None
        if "value" in value:
            return _as_number(value["value"])
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    return None


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _q2(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _round_int(value: Decimal) -> int:
    return int(value.to_integral_value(rounding=ROUND_HALF_UP))
