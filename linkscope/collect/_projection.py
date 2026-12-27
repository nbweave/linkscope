"""Raw row projection, independent of collection admission and transport.

The order of optional fields is part of the serialized raw contract. The two
site-structure input dialects intentionally differ: only a sourced mapping
carries path/depth metadata and can explicitly declare an unavailable result.
"""

from __future__ import annotations

import math
from typing import Any, Callable, Mapping, Sequence

from linkscope.collect.models import Scratch
from linkscope.sources.base import (
    AnchorRow,
    ClassificationBacklink,
    DofollowSample,
    HomepageUrlRating,
    OrganicCompetitor,
    OrganicKeyword,
    TopPage,
)


_DONOR_OPTIONAL_FIELDS = (
    "is_content", "link_type", "is_dofollow", "page_type_source",
    "page_category_source", "powered_by", "is_spam", "domain_rating_source",
)


def _donor(row: Any, scratch: Any, subject: str, link_types: Any) -> dict[str, Any] | None:
    if not row.url_from or not row.root_name_source:
        scratch.partial(subject, "donor without url_from or root_name_source")
        return None
    if not _classification_row_live(row):
        scratch.partial(subject, "classification row violates history=live")
        return None
    out = {"url_from": row.url_from, "root_name_source": row.root_name_source}
    for name in _DONOR_OPTIONAL_FIELDS:
        value = getattr(row, name)
        if value is None:
            continue
        if name == "link_type" and value not in link_types:
            value = None
            scratch.partial(subject, "donor link_type unknown")
        elif name == "powered_by":
            value = [item for item in value if item]
        out[name] = value
    return out


def _structure_page(row: Any, *, metadata: bool) -> dict[str, Any] | None:
    if isinstance(row, str) and row.strip():
        return {"url": row.strip()}
    if not isinstance(row, Mapping) or not row.get("url"):
        return None
    page = {"url": str(row["url"])}
    if metadata:
        if row.get("path") is not None:
            page["path"] = str(row["path"])
        if row.get("depth") is not None:
            try:
                page["depth"] = int(row["depth"])
            except (TypeError, ValueError, OverflowError):
                pass
    return page


def _apply_site_structure(profile: dict[str, Any], injected: Any, sources: Any) -> None:
    if injected is None:
        return
    sourced = isinstance(injected, Mapping) and injected.get("source") in sources
    if not sourced and not isinstance(injected, list):
        return
    rows = (injected.get("pages") or []) if sourced else injected
    pages = []
    for row in rows:
        page = _structure_page(row, metadata=sourced)
        if page is not None:
            pages.append(page)
    if not sourced and not pages:
        return
    structure = {
        "available": bool(injected.get("available", bool(pages))) if sourced else True,
        "source": injected["source"] if sourced else "sitemap",
    }
    if pages:
        structure["pages"] = pages
    profile["site_structure"] = structure


def optional_number(value: Any, *, reason: str | None = None) -> dict[str, Any]:
    # Validate the projected float, not only inputs already represented as float.
    # A string or Decimal NaN/Infinity otherwise reached raw.json as a literal
    # NaN/Infinity token, which is not valid JSON. Conversion failures keep
    # their historical exception families rather than becoming absences.
    number = None if value is None or isinstance(value, bool) else float(value)
    if number is None or not math.isfinite(number):
        out: dict[str, Any] = {"available": False, "value": None}
        if reason:
            out["absence_reason"] = reason
        return out
    return {"available": True, "value": number}


def map_top_page(page: TopPage) -> dict[str, Any] | None:
    if page.url is None:
        return None
    out: dict[str, Any] = {"url": page.url}
    if page.ur is not None:
        out["url_rating"] = page.ur
    if page.sum_traffic is not None:
        out["sum_traffic"] = page.sum_traffic
    if page.keywords is not None:
        out["keywords"] = page.keywords
    return out


def unique_classification_rows(
    rows: Sequence[ClassificationBacklink], *, normalize: Callable[[str], str],
) -> tuple[ClassificationBacklink, ...]:
    """Keep the first backlink for each normalized donor domain."""
    unique: list[ClassificationBacklink] = []
    seen: set[str] = set()
    for row in rows:
        if not _classification_row_live(row):
            continue
        donor = normalize(row.root_name_source or "")
        if not donor or donor in seen:
            continue
        seen.add(donor)
        unique.append(row)
    return tuple(unique)


def _classification_row_live(row: ClassificationBacklink) -> bool:
    # The normal request already enforces history=live. Explicit lost flags
    # in an offline/adapter row must never be stripped into an apparently live
    # schema-valid donor by the ten-field projection.
    return getattr(row, "extra", {}).get("is_lost") is not True \
        and getattr(row, "extra", {}).get("is_redirect_lost") is not True


def retained_classification_rows(
    rows: Sequence[ClassificationBacklink], *, normalize: Callable[[str], str],
    donor_limit: int,
) -> tuple[ClassificationBacklink, ...]:
    """Retain all returned rows for the bounded donor prefix, in source order.

    The classifier, not this projection, reduces a donor to one classified
    record. Do not union page types or flags into a synthetic representative.
    Dofollow sampling keeps its existing unique-row path separately.
    """
    from linkscope.modules.classify import resolve_donor_domain

    if type(donor_limit) is not int or donor_limit < 0:
        raise ValueError("classification donor limit must be a nonnegative integer")
    allowed: set[str] = set()
    kept = []
    for row in rows:
        if not _classification_row_live(row) or not row.url_from or not row.root_name_source:
            kept.append(row)  # partial diagnostics, without spending a live donor slot
            continue
        donor = resolve_donor_domain({"url_from": row.url_from,
                                      "root_name_source": normalize(row.root_name_source or "")})
        if not donor:
            # Let _donor report malformed source identities; do not silently
            # turn their removal into a complete classification sample.
            kept.append(row)
            continue
        if donor not in allowed and len(allowed) < donor_limit:
            allowed.add(donor)
        if donor in allowed:
            kept.append(row)
    return tuple(kept)


def map_dofollow(sample: DofollowSample) -> dict[str, Any]:
    if sample.total <= 0 and sample.sampled <= 0:
        return {
            "available": False,
            "dofollow_count": None,
            "nofollow_count": None,
            "sample_size": 0,
        }
    return {
        "available": not sample.partial,
        "dofollow_count": sample.dofollow,
        "nofollow_count": sample.nofollow,
        "sample_size": sample.total if sample.total else sample.sampled,
    }


_KEYWORD_OPTIONAL = ("best_position", "best_position_url", "volume", "sum_traffic", "is_branded")


def map_keyword(row: OrganicKeyword) -> dict[str, Any]:
    """A field the vendor omitted stays absent; an explicit vendor null stays null."""
    out: dict[str, Any] = {"keyword": row.keyword}
    for name in _KEYWORD_OPTIONAL:
        value = getattr(row, name)
        if value is not None or name not in row.omitted:
            out[name] = value
    return out


def map_anchor(row: AnchorRow, scratch: Scratch, subject: str) -> dict[str, Any] | None:
    if row.anchor is None:
        scratch.partial(subject, "anchors row without anchor")
        return None
    out: dict[str, Any] = {"anchor": row.anchor}
    if row.links_to_target is not None:
        out["links_to_target"] = row.links_to_target
    if row.refdomains is not None:
        out["refdomains"] = row.refdomains
    if row.dofollow_links is not None:
        out["dofollow_links"] = row.dofollow_links
    return out


def map_candidate(
    row: OrganicCompetitor, *, normalize: Callable[[str], str],
) -> dict[str, Any] | None:
    if not row.domain:
        return None
    host = normalize(row.domain)
    if not host:
        return None
    out: dict[str, Any] = {"domain": host}
    if row.keywords_common is not None:
        out["keywords_common"] = row.keywords_common
    if row.domain_rating is not None:
        out["domain_rating"] = row.domain_rating
    if row.traffic is not None:
        out["traffic"] = float(row.traffic)
    return out


def homepage_metric(rating: HomepageUrlRating) -> tuple[dict[str, Any], str | None]:
    # Sources preserve a legacy zero placeholder for a matched homepage with
    # no usable UR/history. Its partial flag distinguishes absence from a
    # measured zero; neither that placeholder nor "missing" is numeric evidence.
    if (rating.source == "missing" or rating.partial) and rating.url_rating in (None, 0, 0.0):
        return optional_number(None, reason="API_PARTIAL_DATA"), rating.url
    return optional_number(rating.url_rating, reason="API_PARTIAL_DATA"), rating.url
