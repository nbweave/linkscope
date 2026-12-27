# -*- coding: utf-8 -*-
"""Compact regression tests for first-month plan extraction in month.py."""

from __future__ import annotations

from decimal import Decimal

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

import linkscope.modules.plan as plan_mod
from linkscope.plan.constants import (
    SOLD_TYPES,
    _UNANCHORED_WORDS,
)
from linkscope.plan.models import KeywordHit, SelectedPage
from linkscope.plan.month import (
    _anchor_text,
    _assign_anchors,
    _build_month,
    _ensure_must_have_pages,
    exact_base,
    normalise_anchor_mix,
)

PROP_SETTINGS = settings(
    max_examples=40,
    deadline=None,
    suppress_health_check=(HealthCheck.too_slow, HealthCheck.filter_too_much),
)


def test_normalise_anchor_mix_falsy_fallback_and_key_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty mapping must dynamically fall back to facade default; missing keys must raise."""
    monkeypatch.setattr(
        plan_mod,
        "ANCHOR_BANDS",
        {
            "unanchored": (Decimal("50"), Decimal("50")),
            "brand": (Decimal("25"), Decimal("25")),
            "exact": (Decimal("15"), Decimal("15")),
            "partial": (Decimal("10"), Decimal("10")),
        },
    )
    assert normalise_anchor_mix({}) == normalise_anchor_mix(None)

    with pytest.raises(ValueError, match="anchor band missing: exact"):
        normalise_anchor_mix({"unanchored": (1, 2), "brand": (1, 2), "partial": (1, 2)})


def test_distribute_quantities_isolated_page_and_stealing_limits() -> None:
    """Priority pages steal 1 unit from highest donor > 1; no-op when all donors == 1."""
    p_must = SelectedPage(url="https://example.com/prio", role="priority", score=Decimal("0.1"))
    pages = [
        SelectedPage(url="https://example.com/d1", role="push", score=Decimal("10")),
        SelectedPage(url="https://example.com/d2", role="push", score=Decimal("5")),
        p_must,
    ]
    assigned = {("crowd", "https://example.com/d1"): 5, ("crowd", "https://example.com/d2"): 2}
    _ensure_must_have_pages(assigned, pages, home_page=None)
    assert assigned[("crowd", "https://example.com/d1")] == 4
    assert assigned[("crowd", "https://example.com/prio")] == 1

    unit_assigned = {("crowd", "https://example.com/d1"): 1, ("crowd", "https://example.com/d2"): 1}
    _ensure_must_have_pages(unit_assigned, pages, home_page=None)
    assert ("crowd", "https://example.com/prio") not in unit_assigned


def test_assign_anchors_strict_articles_keyword_guard_and_rotation() -> None:
    """Articles remain exact and wording rotation remains deterministic."""
    url = "https://example.com/page"
    page = SelectedPage(
        url=url,
        role="push",
        score=Decimal("10"),
        keywords=[KeywordHit(keyword="target kw", url=url, position=5, volume=1000)],
    )
    rows, _, _ = _assign_anchors(
        allocations=[("articles", url, 10)],
        pages=[page],
        mix=normalise_anchor_mix(),
        brand="Brand",
        existing_anchors=set(),
        visibility=True,
        total=10,
    )
    exact_rows = [r for r in rows if r["anchor_class"] == "exact"]
    assert sum(r["quantity"] for r in exact_rows) == 10
    assert sum(r["quantity"] for r in rows) == 10

    # Unanchored rotation (already % 5 == 3) and brand alternation (already % 2 == 0 vs 1)
    assert _anchor_text(cls="unanchored", url=url, page=None, brand="B", existing_anchors=set(), visibility=True, already=3) in _UNANCHORED_WORDS
    assert _anchor_text(cls="brand", url=url, page=None, brand="MyBrand", existing_anchors=set(), visibility=True, already=0) == "MyBrand"
    assert _anchor_text(cls="brand", url=url, page=None, brand="MyBrand", existing_anchors=set(), visibility=True, already=1) == "example.com"


@st.composite
def _st_plan_inputs(draw: st.DrawFn) -> tuple[dict[str, int], list[SelectedPage]]:
    quantities = {kind: draw(st.integers(min_value=0, max_value=20)) for kind in SOLD_TYPES}
    if sum(quantities.values()) == 0:
        quantities["crowd"] = draw(st.integers(min_value=1, max_value=10))
    n_pages = draw(st.integers(min_value=1, max_value=5))
    pages = [
        SelectedPage(
            url=f"https://example.com/p{i}",
            role=draw(st.sampled_from(["homepage", "priority", "push", "defence"])),
            score=Decimal(str(draw(st.integers(min_value=0, max_value=30)))),
            keywords=[KeywordHit(keyword=f"kw{i}", url=f"https://example.com/p{i}", position=draw(st.sampled_from([None, 1, 5])), volume=100)],
        )
        for i in range(n_pages)
    ]
    return quantities, pages


@given(inputs=_st_plan_inputs())
@PROP_SETTINGS
def test_prop_quantity_conservation_and_defence_purity(
    inputs: tuple[dict[str, int], list[SelectedPage]],
) -> None:
    """Total and per-type quantities strictly conserved; defence pages receive only unanchored."""
    quantities, pages = inputs
    kwargs = dict(
        quantities=quantities,
        pages=pages,
        mix=normalise_anchor_mix(),
        homepage_url=pages[0].url,
        homepage_ratio=Decimal("0.40"),
        brand="Brand",
        existing_anchors=set(),
        visibility=True,
        checks_supplied=False,
        fallback_checked_at="2026-08-27T00:00:00Z",
    )
    eligible = [page for page in pages if exact_base(page.url, page, set()) is not None]
    home_quota = sum(quantities.values()) if len(pages) == 1 else max(1, int(Decimal(sum(quantities.values())) * Decimal(".40") + Decimal(".5")))
    incompatible_articles = quantities["articles"] > 0 and (
        not eligible or (eligible == [pages[0]] and quantities["articles"] > home_quota)
    )
    if incompatible_articles:
        with pytest.raises(ValueError, match="articles.*measured"):
            _build_month(**kwargs)
        return
    res = _build_month(**kwargs)
    rows = res["rows"]
    assert sum(r["quantity"] for r in rows) == sum(quantities.values())
    for kind in SOLD_TYPES:
        assert sum(r["quantity"] for r in rows if r["link_type"] == kind) == quantities[kind]
    for p in pages:
        if p.role == "defence":
            assert all(r["anchor_class"] == "unanchored" for r in rows if r["url"] == p.url)
    assert all(r["anchor_class"] == "exact" for r in rows if r["link_type"] == "articles")
