# -*- coding: utf-8 -*-
"""Characterization and contract tests for plan page selection refactoring."""

from __future__ import annotations

from decimal import Decimal

from linkscope.plan.models import KeywordHit, PageCheck, SelectedPage
from linkscope.plan.pages import (
    _order_candidate_pages,
    _select_pages,
    _strategy_page,
    _sync_page_check_evidence,
    _truncate_selected_pages,
)

HOME = "https://example.com/"
PAGE_A = "https://example.com/a"
PAGE_B = "https://example.com/b"
PAGE_C = "https://example.com/c"
PAGE_D = "https://example.com/d"
STAMP = "2026-08-26T12:00:00Z"


def _check(url: str, *, code: int = 200, is_comm: bool | None = None, gap: int | None = None) -> PageCheck:
    return PageCheck(
        url=url,
        response_code=code,
        indexable=True,
        has_redirect=False,
        checked_at=STAMP,
        is_commercial=is_comm,
        page_gap=gap,
    )


def test_order_candidate_pages_priority_ordering() -> None:
    p_home = SelectedPage(url=HOME, role="homepage", score=Decimal("0"))
    p_def = SelectedPage(url=PAGE_A, role="defence", score=Decimal("100"))
    p_push = SelectedPage(url=PAGE_B, role="push", score=Decimal("50"))
    p_pri = SelectedPage(url=PAGE_C, role="priority", score=Decimal("10"))
    p_struct = SelectedPage(url=PAGE_D, role="structure", score=Decimal("1"))

    pages = [p_def, p_struct, p_push, p_pri, p_home]
    ordered = _order_candidate_pages(pages, home=HOME)
    assert [p.url for p in ordered] == [HOME, PAGE_C, PAGE_B, PAGE_A, PAGE_D]


def test_truncate_selected_pages_bounds_and_homepage_restoration() -> None:
    p_home = SelectedPage(url=HOME, role="homepage", score=Decimal("0"))
    p_pri = SelectedPage(url=PAGE_A, role="priority", score=Decimal("10"))
    p_push1 = SelectedPage(url=PAGE_B, role="push", score=Decimal("50"))
    p_push2 = SelectedPage(url=PAGE_C, role="push", score=Decimal("40"))

    by_url = {HOME: p_home, PAGE_A: p_pri, PAGE_B: p_push1, PAGE_C: p_push2}
    ordered = [p_home, p_pri, p_push1, p_push2]

    # max_pages=3 -> must=[p_home, p_pri], rest=[p_push1]
    truncated = _truncate_selected_pages(ordered, max_pages=3, home=HOME, by_url=by_url)
    assert [p.url for p in truncated] == [HOME, PAGE_A, PAGE_B]


def test_sync_page_check_evidence_populates_fields() -> None:
    check = _check(PAGE_A, is_comm=True, gap=15)
    page = SelectedPage(url=PAGE_A, role="push", score=Decimal("10"), check=check)
    assert page.is_commercial is None
    assert page.page_gap is None

    _sync_page_check_evidence([page])
    assert page.is_commercial is True
    assert page.page_gap == 15


def test_select_pages_eligibility_filter_runs_before_truncation() -> None:
    keywords = [
        KeywordHit(keyword="kw_a", position=5, volume=5000, url=PAGE_A),
        KeywordHit(keyword="kw_b", position=6, volume=1000, url=PAGE_B),
    ]
    checks = {
        HOME: _check(HOME),
        PAGE_A: _check(PAGE_A, code=404),
        PAGE_B: _check(PAGE_B, is_comm=True, gap=5),
    }
    pages = _select_pages(
        keywords=keywords,
        homepage_url=HOME,
        priority_urls=[],
        structure_urls=[],
        max_pages=2,
        checks_index=checks,
        checks_supplied=True,
    )
    assert [p.url for p in pages] == [HOME, PAGE_B]
    assert pages[1].is_commercial is True
    assert pages[1].page_gap == 5


def test_duplicate_keyword_rows_keep_metadata_for_strategy_ranking() -> None:
    keywords = [
        KeywordHit(keyword="same", position=4, volume=10, url="Example.com/a/"),
        KeywordHit(keyword="same", position=4, volume=999, url=PAGE_A),
    ]
    pages = _select_pages(
        keywords=keywords,
        homepage_url=None,
        priority_urls=[],
        structure_urls=[],
        max_pages=2,
        checks_index={},
        checks_supplied=False,
    )

    assert [hit.volume for hit in pages[0].keywords] == [10, 999]
    strategy_page = _strategy_page(PAGE_A, pages[0], keywords, False)
    assert strategy_page["queries"] == [
        {"keyword": "same", "position": 4, "volume": 999}
    ]
