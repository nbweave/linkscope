# -*- coding: utf-8 -*-
"""First-month quantities, anchors and row stamping."""

from __future__ import annotations

import math
from dataclasses import replace
from decimal import Decimal
from typing import Any, Collection, Mapping, Sequence

from linkscope.plan.constants import (
    ANCHOR_CLASSES,
    DEFAULT_HOMEPAGE_SHARE_HIGH,
    DEFAULT_HOMEPAGE_SHARE_LOW,
    DEFENCE_WEIGHT_FACTOR,
    HOMEPAGE_BACKLINKS_THRESHOLD,
    SOLD_TYPES,
    TOP_DEFENCE_HI,
    _EXACT_SEED_TYPES,
    _HOMEPAGE_TYPE_ORDER,
    _TYPE_CLASS_ORDER,
    _UNANCHORED_WORDS,
)
from linkscope.plan.models import AnchorMix, KeywordHit, SelectedPage
from linkscope.plan._priority_allocation import _restore_priority_coverage
from linkscope.pipeline.stages import PipelineError as _PipelineError
from linkscope.plan.pages import proximity_to_top
from linkscope.plan.support import (
    _as_decimal,
    _best_position,
    _brand_from_host,
    _host_of,
    _ru_page_label,
    _norm_url,
    _q2,
    _round_int,
    _scale_to_hundred,
    _split_by_shares,
    _split_by_weights,
)


class _ArticlePlanError(ValueError, _PipelineError):
    """Incompatible article evidence, caught by direct callers and the runner."""


def homepage_share(
    backlinks: int | None,
    *,
    low: Decimal | float = DEFAULT_HOMEPAGE_SHARE_LOW,
    high: Decimal | float = DEFAULT_HOMEPAGE_SHARE_HIGH,
    threshold: int = HOMEPAGE_BACKLINKS_THRESHOLD,
) -> Decimal:
    """Homepage share of the link count, not of donors.

    Exactly 100 links falls into the lower 30-50% branch. The point in the
    range is a parameter; default is the midpoint.
    """
    low_d = _as_decimal(low)
    high_d = _as_decimal(high)
    if backlinks is None or backlinks <= threshold:
        return low_d
    return high_d


def _resolve_anchor_bands(
    bands: Mapping[str, tuple[Decimal | int | float, Decimal | int | float]]
    | None = None,
) -> dict[str, tuple[Decimal, Decimal]]:
    """Resolve live default bands if empty, coerce to Decimal and validate keys."""
    if not bands:
        # Tests monkeypatch linkscope.modules.plan.ANCHOR_BANDS. Resolve at
        # call time so the facade binding is the live default. Empty
        # mapping still falls back, matching the pre-split `or` lookup.
        from linkscope.modules.plan import ANCHOR_BANDS as default_bands

        bands = default_bands
    used = {
        key: (_as_decimal(pair[0]), _as_decimal(pair[1]))
        for key, pair in bands.items()
    }
    for key in ANCHOR_CLASSES:
        if key not in used:
            raise ValueError(f"anchor band missing: {key}")
    return used


def _clamp_anchor_mix(
    used: Mapping[str, tuple[Decimal, Decimal]],
    mids: Mapping[str, Decimal],
) -> tuple[dict[str, Decimal], bool]:
    """Iteratively clamp anchor class values within target bands."""
    values = _scale_to_hundred(mids)
    adjusted = False
    pinned: dict[str, Decimal] = {}
    free = set(ANCHOR_CLASSES)

    for _ in range(len(ANCHOR_CLASSES) + 2):
        offenders = [
            key
            for key in ANCHOR_CLASSES
            if key in free and (values[key] < used[key][0] or values[key] > used[key][1])
        ]
        if not offenders:
            break
        adjusted = True
        for key in offenders:
            lo, hi = used[key]
            pinned[key] = hi if values[key] > hi else lo
            free.discard(key)
        leftover = Decimal("100") - sum(pinned.values())
        if not free:
            values = {key: pinned.get(key, values[key]) for key in ANCHOR_CLASSES}
            if leftover != 0:
                target = max(ANCHOR_CLASSES, key=lambda k: used[k][1] - values[k])
                values[target] += leftover
            break
        if leftover <= 0:
            values = {**{key: values[key] for key in free}, **pinned}
            break
        part = {key: mids[key] for key in free}
        scaled = _scale_to_hundred(part, total=leftover)
        values = {**scaled, **pinned}

    return values, adjusted


def _adjust_anchor_drift(
    percent: dict[str, Decimal],
    used: Mapping[str, tuple[Decimal, Decimal]],
) -> dict[str, Decimal]:
    """Absorb two-decimal-place rounding drift into the anchor class with max room."""
    drift = Decimal("100") - sum(percent.values())
    if drift == 0:
        return percent
    fit = [
        key
        for key in ANCHOR_CLASSES
        if used[key][0] <= percent[key] + drift <= used[key][1]
    ]
    target = max(fit or ANCHOR_CLASSES, key=lambda k: used[k][1] - percent[k])
    adjusted_percent = dict(percent)
    adjusted_percent[target] = _q2(adjusted_percent[target] + drift)
    return adjusted_percent


def normalise_anchor_mix(
    bands: Mapping[str, tuple[Decimal | int | float, Decimal | int | float]]
    | None = None,
) -> AnchorMix:
    """Band midpoints, scale to 100, pin to the bound, repeat.

    If at least one type was pinned to a bound, adjusted=True and the
    caller sets ANCHOR_MIX_ADJUSTED.
    """
    used = _resolve_anchor_bands(bands)
    mids = {key: (used[key][0] + used[key][1]) / Decimal("2") for key in ANCHOR_CLASSES}
    values, adjusted = _clamp_anchor_mix(used, mids)
    percent = {key: _q2(values[key]) for key in ANCHOR_CLASSES}
    percent = _adjust_anchor_drift(percent, used)
    shares = {key: percent[key] / Decimal("100") for key in ANCHOR_CLASSES}
    return AnchorMix(shares=shares, percent=percent, adjusted=adjusted)


def _build_month(
    *,
    quantities: Mapping[str, int],
    pages: Sequence[SelectedPage],
    mix: AnchorMix,
    homepage_url: str | None,
    homepage_ratio: Decimal,
    brand: str,
    existing_anchors: set[str],
    visibility: bool,
    checks_supplied: bool,
    fallback_checked_at: str,
    language_code: str | None = None,
    required_urls: Sequence[str] = (),
) -> dict[str, Any]:
    total = sum(int(quantities.get(kind, 0) or 0) for kind in SOLD_TYPES)
    if total <= 0 or not pages:
        return {
            "rows": [],
            "anchor_mix": mix.as_unit_interval(),
            "_mix_realisation_adjusted": False,
        }
    if int(quantities.get("articles", 0) or 0) > 0 and not any_article_anchor(
        pages, existing_anchors
    ):
        raise _ArticlePlanError("articles require an eligible own-page measured ranking query")

    allocations = _distribute_quantities(
        quantities=quantities,
        pages=pages,
        homepage_url=homepage_url,
        homepage_ratio=homepage_ratio,
        total=total,
        required_urls=required_urls,
    )
    rows, realised, realisation_adjusted = _assign_anchors(
        allocations=allocations,
        pages=pages,
        mix=mix,
        brand=brand,
        existing_anchors=existing_anchors,
        visibility=visibility,
        total=total,
        language_code=language_code,
    )
    stamped = [
        _stamp_row(
            row,
            pages=pages,
            checks_supplied=checks_supplied,
            fallback_checked_at=fallback_checked_at,
        )
        for row in rows
        if int(row["quantity"]) > 0
    ]
    stamped.sort(
        key=lambda row: (
            SOLD_TYPES.index(row["link_type"]),
            row["url"],
            ANCHOR_CLASSES.index(row.get("anchor_class") or "unanchored"),
            row["anchor"],
        )
    )
    return {
        "rows": stamped,
        "anchor_mix": {key: float(realised[key]) for key in ANCHOR_CLASSES},
        "_mix_realisation_adjusted": realisation_adjusted,
    }


def _find_home_page(
    pages: Sequence[SelectedPage],
    homepage_url: str | None,
) -> SelectedPage | None:
    """Find the SelectedPage matching normalized homepage_url, if present."""
    if not homepage_url:
        return None
    home = _norm_url(homepage_url)
    return next((page for page in pages if page.url == home), None)


def _calculate_home_quota(
    home_page: SelectedPage | None,
    has_others: bool,
    homepage_ratio: Decimal,
    total: int,
) -> int:
    """Calculate target link count quota for the homepage."""
    if home_page is None:
        return 0
    if not has_others:
        return total
    return min(total, max(1, _round_int(Decimal(total) * homepage_ratio)))


def _add_allocation(
    assigned: dict[tuple[str, str], int],
    kind: str,
    url: str,
    qty: int,
) -> None:
    """Accumulate positive allocation into assigned dict."""
    if qty <= 0:
        return
    key = (kind, url)
    assigned[key] = assigned.get(key, 0) + qty


def _allocate_homepage_units(
    assigned: dict[tuple[str, str], int],
    leftover: dict[str, int],
    home_url: str,
    quota: int,
) -> None:
    """Allocate homepage links adhering to _HOMEPAGE_TYPE_ORDER."""
    remaining = quota
    for kind in _HOMEPAGE_TYPE_ORDER:
        if remaining <= 0:
            break
        if kind == "articles":
            continue  # Articles were reserved only on a measured homepage query.
        take = min(leftover[kind], remaining)
        if take <= 0:
            continue
        _add_allocation(assigned, kind, home_url, take)
        leftover[kind] -= take
        remaining -= take


def _distribute_kind_to_pages(
    assigned: dict[tuple[str, str], int],
    kind: str,
    qty: int,
    pages: Sequence[SelectedPage],
    weights: Sequence[Decimal],
) -> None:
    """Distribute units of a single link type across pages by weights."""
    if qty <= 0:
        return
    parts = _split_by_weights(qty, weights)
    for page, part in zip(pages, parts):
        _add_allocation(assigned, kind, page.url, part)


def _allocate_remaining_units(
    assigned: dict[tuple[str, str], int],
    leftover: Mapping[str, int],
    others: Sequence[SelectedPage],
    home_url: str | None,
) -> None:
    """Allocate remaining units across other pages or fall back to homepage."""
    if not others:
        if home_url is not None:
            for kind in SOLD_TYPES:
                _add_allocation(assigned, kind, home_url, leftover[kind])
        return

    weights = [_page_weight(page) for page in others]
    for kind in SOLD_TYPES:
        eligible = (
            [page for page in others if exact_base(page.url, page, set()) is not None]
            if kind == "articles" else list(others)
        )
        if leftover[kind] > 0 and not eligible:
            raise _ArticlePlanError("articles require an eligible own-page measured ranking query within the homepage quota")
        kind_weights = [_page_weight(page) for page in eligible] if kind == "articles" else weights
        _distribute_kind_to_pages(assigned, kind, leftover[kind], eligible, kind_weights)


def _distribute_quantities(
    *,
    quantities: Mapping[str, int],
    pages: Sequence[SelectedPage],
    homepage_url: str | None,
    homepage_ratio: Decimal,
    total: int,
    required_urls: Sequence[str] = (),
) -> list[tuple[str, str, int]]:
    """Allocate units across pages. Per-type sum equals the tariff quantity."""
    home_page = _find_home_page(pages, homepage_url)
    others = [page for page in pages if page is not home_page]
    quota = _calculate_home_quota(home_page, bool(others), homepage_ratio, total)

    leftover = {kind: int(quantities.get(kind, 0) or 0) for kind in SOLD_TYPES}
    assigned: dict[tuple[str, str], int] = {}

    if home_page is not None and quota > 0:
        # Reserve an article before cheaper types consume the homepage quota.
        # If the homepage is the only eligible article destination, use its
        # available quota for articles and reject an unplaceable remainder.
        home_articles = 0
        if exact_base(home_page.url, home_page, set()) is not None:
            other_article_pages = [page for page in others if exact_base(page.url, page, set()) is not None]
            non_articles = sum(qty for kind, qty in leftover.items() if kind != "articles")
            article_quota = quota if not other_article_pages else max(1, quota - non_articles)
            home_articles = min(leftover["articles"], article_quota)
        if home_articles:
            _add_allocation(assigned, "articles", home_page.url, home_articles)
            leftover["articles"] -= home_articles
        _allocate_homepage_units(assigned, leftover, home_page.url, quota - home_articles)

    home_url = home_page.url if home_page is not None else None
    _allocate_remaining_units(assigned, leftover, others, home_url)

    _ensure_must_have_pages(assigned, pages, home_page, required_urls=required_urls)
    return [(kind, url, qty) for (kind, url), qty in assigned.items() if qty > 0]


def _ensure_must_have_pages(
    assigned: dict[tuple[str, str], int],
    pages: Sequence[SelectedPage],
    home_page: SelectedPage | None,
    *,
    required_urls: Sequence[str] = (),
) -> None:
    """Keep explicit priority membership without inventing placements."""
    by_url = {page.url: page for page in pages}
    required = list(dict.fromkeys(_norm_url(url) for url in required_urls if url))
    ordered = ([home_page.url] if home_page is not None else []) + required + [
        page.url for page in pages if page.role in {"homepage", "priority"}
    ]
    must = [by_url[url] for url in dict.fromkeys(ordered) if url in by_url]
    must_urls = {page.url for page in must}

    def have(url: str) -> int:
        return sum(qty for (_, target), qty in assigned.items() if target == url)

    def steal(url: str) -> None:
        page = next((page for page in pages if page.url == url), None)
        donors = sorted(
            (
                (kind, target, qty)
                for (kind, target), qty in assigned.items()
                if target != url and qty > 0
                # Explicit priorities can displace an inferred singleton page.
                # Calls without explicit membership retain historical behavior.
                and (qty > 1 or url in required)
                and (target not in must_urls or have(target) > 1)
                and (kind != "articles" or exact_base(url, page, set()) is not None)
                # Keep the sole eligible homepage article reserved by allocation.
                and not (kind == "articles" and home_page is not None
                         and target == home_page.url and qty == 1)
            ),
            key=lambda item: item[2],
            reverse=True,
        )
        if not donors:
            # Scarce units or article eligibility can make coverage impossible.
            return
        kind, target, qty = donors[0]
        assigned[(kind, target)] = qty - 1
        assigned[(kind, url)] = assigned.get((kind, url), 0) + 1

    for page in must:
        if have(page.url) == 0:
            steal(page.url)
    if required:
        _restore_priority_coverage(
            assigned, [url for url in required if url in by_url], required=must_urls,
            article_eligible={page.url for page in pages if exact_base(page.url, page, set()) is not None},
            homepage=home_page.url if home_page is not None else None,
        )


def _page_weight(page: SelectedPage) -> Decimal:
    # Take the page gap only when it was passed in the page_checks input.
    if page.page_gap is not None:
        best = _best_position(page)
        return max(Decimal("0"), page.page_gap) * (
            proximity_to_top(best) if best is not None else Decimal("1")
        )
    if page.role == "defence":
        return max(page.score * DEFENCE_WEIGHT_FACTOR, Decimal("0"))
    if page.score > 0:
        return page.score
    return Decimal("1")


def band_overflow(month: Mapping[str, Any]) -> dict[str, dict[str, Decimal]]:
    """Realised shares above their active ceilings, never renormalised away."""
    rows = list(month.get("rows") or [])
    total = sum(int(row.get("quantity") or 0) for row in rows)
    if total <= 0:
        return {}
    bands = _resolve_anchor_bands(None)
    out: dict[str, dict[str, Decimal]] = {}
    for cls in ANCHOR_CLASSES:
        qty = sum(int(row.get("quantity") or 0) for row in rows if row.get("anchor_class") == cls)
        share = (Decimal(qty) * Decimal("100") / Decimal(total)).quantize(Decimal("0.1"))
        ceiling = bands[cls][1]
        if share > ceiling:
            out[cls] = {"share": share, "ceiling": ceiling}
    return out


def exact_band_shortfall(
    month: Mapping[str, Any],
    worded_urls: Collection[str] | None = None,
    *,
    home: str | None = None,
    defended: Collection[str] = (),
) -> dict[str, Any] | None:
    """Missed exact floor with truthful wording, defence or integer constraints.

    The historical cap/saturation keys remain for downstream consumers; no
    active per-page cap exists after the owner's 2026-10-07 policy choice.
    """
    rows = list(month.get("rows") or [])
    total = sum(int(row.get("quantity") or 0) for row in rows)
    if total <= 0:
        return None
    exact_by_url: dict[str, int] = {}
    pages: set[str] = set()
    home_key = _norm_url(home) if home else None
    # Defended TOP-1-3 pages take no exact anchor by rule, so they are neither
    # counted as pages without a query nor as unsaturated pages.
    left_out = {_norm_url(url) for url in defended}
    defended_linked = False
    for row in rows:
        url = _norm_url(str(row.get("url") or ""))
        if url in left_out:
            defended_linked = True
            continue
        if not url or url == home_key:
            continue
        pages.add(url)
        if row.get("anchor_class") == "exact":
            exact_by_url[url] = exact_by_url.get(url, 0) + int(row.get("quantity") or 0)
    exact = sum(
        int(row.get("quantity") or 0)
        for row in rows
        if row.get("anchor_class") == "exact"
    )
    floor = _resolve_anchor_bands(None)["exact"][0]
    share = (Decimal(exact) * Decimal("100") / Decimal(total)).quantize(Decimal("0.1"))
    if share >= floor:
        return None
    out: dict[str, Any] = {
        "exact": exact,
        "total": total,
        "share": share,
        "floor": floor,
        "cap": None,
        "saturated": False,
    }
    if worded_urls is not None:
        worded = pages & {_norm_url(url) for url in worded_urls}
        reason = "defended" if not pages and defended_linked else _shortfall_reason(
            needed=math.ceil(Decimal(total) * floor / Decimal("100")),
            pages=len(pages),
            worded=len(worded),
            worded_exact=sum(exact_by_url.get(url, 0) for url in worded),
        )
        out.update(pages=len(pages), worded=len(worded), reason=reason)
    return out


def _shortfall_reason(*, needed: int, pages: int, worded: int, worded_exact: int) -> str:
    """The binding cause of a missed exact floor; see exact_band_shortfall."""
    if pages == 0:
        return "home_only"
    if worded == 0:
        return "wording"
    return "wording_and_allocation" if worded < pages else "allocation"


def _redistribute_unfillable_exact(
    remaining: dict[str, int], *, capacity: int, total: int
) -> None:
    """Redistribute unsupported exact units within the active custom/default bands."""
    surplus = remaining.get("exact", 0) - capacity
    if surplus <= 0:
        return
    remaining["exact"] = capacity
    bands = _resolve_anchor_bands(None)
    for key in ("partial", "brand", "unanchored"):
        if surplus <= 0:
            break
        ceiling = int(Decimal(total) * bands[key][1] / Decimal("100"))
        take = min(surplus, max(0, ceiling - remaining.get(key, 0)))
        remaining[key] = remaining.get(key, 0) + take
        surplus -= take
    if surplus > 0:
        remaining["unanchored"] = remaining.get("unanchored", 0) + surplus


def _seed_exact_allocations(
    allocations: Sequence[tuple[str, str, int]],
    state: "_AnchorState",
) -> list[tuple[str, str, int]]:
    """Place strict articles first, then the remaining measured exact budget."""
    rest: list[tuple[str, str, int]] = []
    for kind, url, qty in allocations:
        left = qty
        page = state.by_url.get(url)
        if kind == "articles":
            if not state.exact_allowed(url, page):
                raise _ArticlePlanError("articles require an eligible own-page measured ranking query")
            state.put(kind, url, "exact", state.text_for("exact", url, page), left)
            continue
        if kind in _EXACT_SEED_TYPES:
            take = min(left, state.exact_capacity(url, page), max(0, state.remaining.get("exact", 0)))
            if take > 0:
                state.put(kind, url, "exact", state.text_for("exact", url, page), take)
                left -= take
        if left > 0:
            rest.append((kind, url, left))
    return rest


class _AnchorState:
    """Encapsulates state and bucket tracking for first-month anchor assignment."""

    def __init__(
        self,
        *,
        pages: Sequence[SelectedPage],
        mix: AnchorMix,
        brand: str,
        existing_anchors: set[str],
        visibility: bool,
        total: int,
        language_code: str | None = None,
    ) -> None:
        self.by_url: dict[str, SelectedPage] = {page.url: page for page in pages}
        self.brand = brand
        self.existing_anchors = existing_anchors
        self.visibility = visibility
        self.language_code = language_code
        self.mix = mix
        self.total = total
        self.remaining: dict[str, int] = dict(_split_by_shares(total, mix.shares))
        self.exact_used: dict[str, int] = {}
        # Placements per (url, class). Anchor wording varies on this counter, so
        # one page does not fill a whole tariff with a single repeated string.
        self.text_used: dict[tuple[str, str], int] = {}
        self.class_qty: dict[str, int] = {key: 0 for key in ANCHOR_CLASSES}
        self.buckets: dict[tuple[str, str, str, str], int] = {}

    def text_for(self, cls: str, url: str, page: SelectedPage | None) -> str:
        return _anchor_text(
            cls=cls,
            url=url,
            page=page,
            brand=self.brand,
            existing_anchors=self.existing_anchors,
            visibility=self.visibility,
            already=self.text_used.get((url, cls), 0),
            language_code=self.language_code,
        )

    def anchorable(self, url: str, page: SelectedPage | None) -> bool:
        """True when this page has wording a diluted anchor may use."""
        return anchor_base(url, page, self.existing_anchors) is not None

    def exact_allowed(self, url: str, page: SelectedPage | None) -> bool:
        """True only when the page has a measured ranking query of its own."""
        return exact_base(url, page, self.existing_anchors) is not None

    def class_order(self, kind: str, url: str, page: SelectedPage | None) -> tuple[str, ...]:
        order = _class_order_for(kind, page)
        if not self.anchorable(url, page):
            return tuple(cls for cls in order if cls in {"unanchored", "brand"})
        if not self.exact_allowed(url, page):
            return tuple(cls for cls in order if cls != "exact")
        return order

    def put(self, kind: str, url: str, cls: str, text: str, qty: int) -> None:
        if qty <= 0:
            return
        key = (kind, url, cls, text)
        self.text_used[(url, cls)] = self.text_used.get((url, cls), 0) + 1
        self.buckets[key] = self.buckets.get(key, 0) + qty
        self.class_qty[cls] += qty
        self.remaining[cls] = self.remaining.get(cls, 0) - qty
        if cls == "exact":
            self.exact_used[url] = self.exact_used.get(url, 0) + qty

    def exact_capacity(self, url: str, page: SelectedPage | None) -> int:
        if not self.exact_allowed(url, page):
            return 0
        return max(0, self.total - self.exact_used.get(url, 0))

    def build_result(self) -> tuple[list[dict[str, Any]], dict[str, Decimal], bool]:
        rows = [
            {
                "link_type": kind,
                "url": url,
                "anchor": text,
                "quantity": qty,
                "anchor_class": cls,
            }
            for (kind, url, cls, text), qty in self.buckets.items()
            if qty > 0
        ]
        realised_total = sum(self.class_qty.values()) or 1
        realised = {
            key: Decimal(self.class_qty[key]) / Decimal(realised_total)
            for key in ANCHOR_CLASSES
        }
        return rows, realised, self.mix.adjusted


def _allocation_sort_key(
    item: tuple[str, str, int],
    by_url: Mapping[str, SelectedPage],
) -> tuple[int, int, float, str]:
    kind, url, _ = item
    tier = 0 if kind == "articles" else (1 if kind == "crowd" else 2)
    type_idx = SOLD_TYPES.index(kind)
    page = by_url.get(url)
    weight = -float(_page_weight(page)) if page is not None else 0.0
    return (tier, type_idx, weight, url)


def _segregate_defence_allocations(
    allocations: Sequence[tuple[str, str, int]],
    state: _AnchorState,
) -> list[tuple[str, str, int]]:
    rest: list[tuple[str, str, int]] = []
    for kind, url, qty in allocations:
        page = state.by_url.get(url)
        if _page_is_defended(page, state.existing_anchors):
            text = state.text_for("unanchored", url, page)
            state.put(kind, url, "unanchored", text, qty)
            continue
        rest.append((kind, url, qty))
    return rest


def _assign_item_primary(
    kind: str,
    url: str,
    qty: int,
    page: SelectedPage | None,
    state: _AnchorState,
) -> int:
    left = qty
    for cls in state.class_order(kind, url, page):
        if left <= 0:
            break
        take = min(left, max(0, state.remaining.get(cls, 0)))
        if cls == "exact":
            take = min(take, state.exact_capacity(url, page))
        if take <= 0:
            continue
        text = state.text_for(cls, url, page)
        state.put(kind, url, cls, text, take)
        left -= take
    return left


def _fill_primary_allocations(
    allocations: Sequence[tuple[str, str, int]],
    state: _AnchorState,
) -> list[tuple[str, str, int]]:
    leftovers: list[tuple[str, str, int]] = []
    for kind, url, qty in allocations:
        page = state.by_url.get(url)
        left = _assign_item_primary(kind, url, qty, page, state)
        if left > 0:
            leftovers.append((kind, url, left))
    return leftovers


def _assign_item_leftover(
    kind: str,
    url: str,
    qty: int,
    page: SelectedPage | None,
    state: _AnchorState,
) -> int:
    left = qty
    for cls in state.class_order(kind, url, page):
        if left <= 0:
            break
        take = left
        if cls == "exact":
            take = min(take, state.exact_capacity(url, page))
        if take <= 0:
            continue
        text = state.text_for(cls, url, page)
        state.put(kind, url, cls, text, take)
        left -= take
    return left


def _assign_item_fallback(
    kind: str,
    url: str,
    left: int,
    page: SelectedPage | None,
    state: _AnchorState,
) -> None:
    if kind == "articles":
        raise _ArticlePlanError("articles require an eligible own-page measured ranking query")
    cls = "unanchored"
    text = state.text_for(cls, url, page)
    state.put(kind, url, cls, text, left)


def _fill_leftover_allocations(
    leftovers: Sequence[tuple[str, str, int]],
    state: _AnchorState,
) -> None:
    for kind, url, qty in leftovers:
        page = state.by_url.get(url)
        left = _assign_item_leftover(kind, url, qty, page, state)
        if left > 0:
            _assign_item_fallback(kind, url, left, page, state)


def _assign_anchors(
    *,
    allocations: Sequence[tuple[str, str, int]],
    pages: Sequence[SelectedPage],
    mix: AnchorMix,
    brand: str,
    existing_anchors: set[str],
    visibility: bool,
    total: int,
    language_code: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Decimal], bool]:
    state = _AnchorState(
        pages=pages,
        mix=mix,
        brand=brand,
        existing_anchors=existing_anchors,
        visibility=visibility,
        total=total,
        language_code=language_code,
    )
    if any(kind == "articles" and not state.exact_allowed(url, state.by_url.get(url))
           for kind, url, qty in allocations if qty > 0):
        raise _ArticlePlanError("articles require an eligible own-page measured ranking query")
    _redistribute_unfillable_exact(
        state.remaining,
        capacity=sum(qty for _, url, qty in allocations if state.exact_allowed(url, state.by_url.get(url))),
        total=total,
    )
    rest = _segregate_defence_allocations(allocations, state)
    ordered = sorted(
        rest,
        key=lambda item: _allocation_sort_key(item, state.by_url),
    )
    ordered = _seed_exact_allocations(ordered, state)
    leftovers = _fill_primary_allocations(ordered, state)
    if leftovers:
        _fill_leftover_allocations(leftovers, state)
    return state.build_result()


def _class_order_for(kind: str, page: SelectedPage | None) -> tuple[str, ...]:
    base = _TYPE_CLASS_ORDER.get(kind, ANCHOR_CLASSES)
    if page is not None and page.role == "defence":
        # TOP-1-3 is defended with unanchored, not the main volume.
        return ("unanchored",) + tuple(cls for cls in base if cls != "unanchored")
    return base


def _brand_forms(url: str, brand: str) -> tuple[str, ...]:
    """Brand and vital forms. The bare host label alone reads as a stray slug."""
    host = _host_of(url)
    if not host:
        return (brand,) if brand else ("сайт",)
    forms = [host, f"сайт {host}"]
    if brand and brand != _brand_from_host(host):
        forms.insert(0, brand)
    return tuple(forms)


def _partial_forms(
    base: str, url: str, brand: str, *, language_code: str | None = None,
) -> tuple[str, ...]:
    """Add context without inflecting or prefixing a measured query.

    A supported configured language plus compatible letters allow simple
    language-specific glue. ASCII alone does not prove English. Missing or
    unsupported language, mixed scripts and incompatible letters keep a neutral
    host attachment. A verb is never prepended to an already verbal query, and
    punctuation-ending queries are not followed by dangling prepositions.
    """
    host = _host_of(url) or brand or "сайт"
    letters = [char for char in base if char.isalpha()]
    language = (language_code or "").lower()
    neutral = f"{base} - {host}", f"{host}: {base}"
    if base.rstrip().endswith(("?", "!", ".", ":", ";")):
        return neutral
    if language == "en" and letters and all("a" <= char.lower() <= "z" for char in letters):
        return f"{base} on {host}", f"{base} - {host}"
    if language == "ru" and letters and all("а" <= char.lower() <= "я" or char.lower() == "ё" for char in letters):
        return f"{base} на сайте {host}", f"{base} - {host}"
    return neutral


def measured_query(url: str, page: SelectedPage | None, existing_anchors: set[str]) -> str | None:
    """A measured organic keyword of this very page with a known position, or None.

    Only hits whose own URL is the page count, so a query that ranks another
    page never becomes this page's query, whatever list it was attached to.
    """
    if page is None or _norm_url(page.url) != _norm_url(url):
        return None
    own = [hit for hit in page.keywords if _norm_url(hit.url) == _norm_url(page.url)]
    if not own:
        return None
    return _pick_keyword(replace(page, keywords=own), existing_anchors, prefer_fresh=False)


def exact_base(url: str, page: SelectedPage | None, existing_anchors: set[str]) -> str | None:
    """The measured ranking query an exact anchor repeats, or None. : exact anchors are only queries the page really ranks for,
    from the export, so authored wording never qualifies. A defended TOP-1-3
    page keeps unanchored links only, so it takes no exact
    anchor either. Unsupported exact units retain honest mix disclosure.
    """
    if page is not None and page.role == "defence":
        return None
    eligible = replace(page, keywords=[
        hit for hit in page.keywords
        if hit.position is not None and hit.position > TOP_DEFENCE_HI
    ]) if page is not None else None
    return measured_query(url, eligible, existing_anchors)


def any_article_anchor(pages: Sequence[SelectedPage], existing_anchors: set[str]) -> bool:
    """Whether any selected page has the measured query an article anchor needs.

    The single article-eligibility predicate: the month refusal above and the
    tariff-time withholding check (linkscope.plan.engine.article_query_available)
    both call it, so the two decisions cannot diverge. existing_anchors does
    not change eligibility (measured_query uses prefer_fresh=False); it is
    passed through only to keep the call identical to exact_base's contract.
    """
    return any(exact_base(page.url, page, existing_anchors) is not None for page in pages)


def _page_is_defended(page: SelectedPage | None, existing_anchors: set[str]) -> bool:
    """One protection predicate for allocation and its client-facing disclosure."""
    return page is not None and (
        page.role == "defence" or (
            measured_query(page.url, page, existing_anchors) is not None
            and exact_base(page.url, page, existing_anchors) is None
        )
    )


def anchor_base(url: str, page: SelectedPage | None, existing_anchors: set[str]) -> str | None:
    """Text a diluted anchor may be built from, or None.

    An eligible same-page ranking query wins over protected query wording.
    Explicit custom profiles may retain historical authored Russian wording
    for partial anchors only. That wording
    never qualifies as a measured query or an exact article anchor; the default
    profile assigns no partial units.
    """
    return (
        exact_base(url, page, existing_anchors)
        or measured_query(url, page, existing_anchors)
        or _ru_page_label(url)
    )


def _anchor_text(
    *,
    cls: str,
    url: str,
    page: SelectedPage | None,
    brand: str,
    existing_anchors: set[str],
    visibility: bool,
    already: int,
    language_code: str | None = None,
) -> str:
    if cls == "unanchored":
        if already % 5 == 3:
            return _UNANCHORED_WORDS[(already // 5) % len(_UNANCHORED_WORDS)]
        return url
    if cls == "brand":
        forms = _brand_forms(url, brand)
        return forms[already % len(forms)]
    if cls == "exact":
        # Callers gate exact on exact_base; this is the last guard against
        # authored wording or an invented query reaching an exact anchor.
        return exact_base(url, page, existing_anchors) or url
    base = anchor_base(url, page, existing_anchors)
    if base is None:
        # Callers gate partial on anchor_base; this is the last guard against a
        # slug or an invented query reaching the client sheet.
        return url
    forms = _partial_forms(base, url, brand, language_code=language_code)
    return forms[already % len(forms)]


def _pick_keyword(
    page: SelectedPage | None,
    existing_anchors: set[str],
    *,
    prefer_fresh: bool,
) -> str | None:
    if page is None:
        return None
    ranked = _ranking_keywords(page)
    if not ranked:
        return None
    ranked = sorted(
        ranked,
        key=lambda hit: (
            -(hit.volume or 0),
            hit.position or 10**6,
            prefer_fresh and hit.keyword.lower() in existing_anchors,
        ),
    )
    return ranked[0].keyword


def _ranking_keywords(page: SelectedPage) -> list[KeywordHit]:
    return [
        hit
        for hit in page.keywords
        if hit.keyword and hit.position is not None and hit.position >= 1
    ]


def _stamp_row(
    row: Mapping[str, Any],
    *,
    pages: Sequence[SelectedPage],
    checks_supplied: bool,
    fallback_checked_at: str,
) -> dict[str, Any]:
    page = next((item for item in pages if item.url == row["url"]), None)
    check = page.check if page is not None else None
    out = {
        "link_type": row["link_type"],
        "url": row["url"],
        "anchor": row["anchor"],
        "quantity": int(row["quantity"]),
        "anchor_class": row["anchor_class"],
        "check_status": "not_checked",
        "response_code": None,
        "indexable": None,
        "has_redirect": None,
        "checked_at": None,
    }
    if check is None or not checks_supplied:
        return out
    failed = (
        check.response_code != 200
        or check.indexable is not True
        or check.has_redirect is not False
    )
    out["check_status"] = "excluded" if failed else "passed"
    out["response_code"] = check.response_code
    out["indexable"] = check.indexable
    out["has_redirect"] = check.has_redirect
    out["checked_at"] = check.checked_at or fallback_checked_at
    if check.redirect_target:
        out["redirect_target"] = check.redirect_target
    return out
