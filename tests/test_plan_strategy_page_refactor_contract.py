# -*- coding: utf-8 -*-
"""Contract tests for the strategy page seam: queries and check evidence.

Covers the behaviour the surrounding page-selection tests do not reach:
keyword-source precedence, the sort key's treatment of an unknown versus a
zero position, the authored Russian page name used when no query exists, and
conditional check-field emission with its published key order.
"""

from __future__ import annotations

from decimal import Decimal

from linkscope.plan.models import KeywordHit, PageCheck, SelectedPage
from linkscope.plan.pages import _strategy_page

HOME = "https://example.com/"
PAGE = "https://example.com/catalog/steel-pipes"
STAMP = "2026-08-26T12:00:00Z"


def _hit(keyword: str, *, url: str = PAGE, position: int | None = None, volume: int = 0) -> KeywordHit:
    return KeywordHit(keyword=keyword, url=url, position=position, volume=volume)


def _page(*, url: str = PAGE, keywords: list[KeywordHit] | None = None, check: PageCheck | None = None) -> SelectedPage:
    return SelectedPage(url=url, role="push", score=Decimal("1"), keywords=list(keywords or []), check=check)


def test_page_keywords_take_precedence_over_globals() -> None:
    page = _page(keywords=[_hit("own", position=2, volume=5)])
    globals_ = [_hit("global", position=1, volume=900)]

    assert _strategy_page(PAGE, page, globals_, False)["queries"] == [
        {"keyword": "own", "position": 2, "volume": 5}
    ]


def test_empty_page_keywords_fall_back_to_globals_by_normalised_url() -> None:
    page = _page(keywords=[])
    globals_ = [
        # A missing scheme, repeated trailing slashes and a fragment all
        # normalise onto the page url; a different path does not.
        _hit("matched", url="Example.com/catalog/steel-pipes///#frag", position=3, volume=10),
        _hit("other", url="https://example.com/blog", position=1, volume=99),
    ]

    assert _strategy_page(PAGE, page, globals_, False)["queries"] == [
        {"keyword": "matched", "position": 3, "volume": 10}
    ]


def test_unknown_position_sorts_after_a_zero_position() -> None:
    page = _page(keywords=[_hit("unknown", position=None, volume=5), _hit("zero", position=0, volume=5)])

    assert _strategy_page(PAGE, page, [], False)["queries"] == [
        {"keyword": "zero", "position": 0, "volume": 5},
        {"keyword": "unknown", "volume": 5},
    ]


def test_known_positions_lead_then_position_ascending_then_volume_descending() -> None:
    page = _page(
        keywords=[
            _hit("none", position=None, volume=5000),
            _hit("low-volume", position=2, volume=1),
            _hit("high-volume", position=2, volume=999),
            _hit("deep", position=9, volume=1),
        ]
    )

    assert [item["keyword"] for item in _strategy_page(PAGE, page, [], False)["queries"]] == [
        "high-volume",
        "low-volume",
        "deep",
        "none",
    ]


def test_empty_keyword_text_is_skipped_and_yields_a_russian_page_name() -> None:
    page = _page(keywords=[_hit("", position=1, volume=5)])

    # The slug is not covered by the Russian lexicon, so the page keeps its
    # identity through its address, says its name is missing, and carries no
    # metrics; it is never named by a transliteration.
    assert _strategy_page(PAGE, page, [], False)["queries"] == [
        {"keyword": "Название страницы не задано, адрес /catalog/steel-pipes"}
    ]


def test_homepage_fallback_is_named_in_russian_not_by_the_host_slug() -> None:
    assert _strategy_page(HOME, None, [], False, home=HOME)["queries"] == [
        {"keyword": "Главная страница"}
    ]


def test_check_evidence_omits_unmeasured_fields_and_keeps_key_order() -> None:
    check = PageCheck(url=PAGE, response_code=200, indexable=None, has_redirect=False, checked_at=STAMP)
    page = _page(keywords=[_hit("k", position=2, volume=8)], check=check)

    result = _strategy_page(PAGE, page, [], True)

    assert list(result) == ["url", "queries", "response_code", "has_redirect", "checked_at"]


def test_blank_checked_at_is_omitted() -> None:
    check = PageCheck(url=PAGE, response_code=200, checked_at="")
    page = _page(keywords=[_hit("k", position=2, volume=8)], check=check)

    assert list(_strategy_page(PAGE, page, [], True)) == ["url", "queries", "response_code"]


def test_check_evidence_is_withheld_unless_checks_were_supplied() -> None:
    check = PageCheck(url=PAGE, response_code=200, indexable=True, has_redirect=False, checked_at=STAMP)
    page = _page(keywords=[_hit("k", position=2, volume=8)], check=check)

    assert list(_strategy_page(PAGE, page, [], False)) == ["url", "queries"]
