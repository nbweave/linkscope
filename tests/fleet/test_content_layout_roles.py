# -*- coding: utf-8 -*-
"""Offline tests: attributes of <html> and <body> never give the link a container role.

Synthetic HTML only. The failure: a page-layout class on <body> (a WordPress
"sidebar-primary" layout on 2026-09-27) made every link without a closer
labelled container read as a widget. The shapes below pin that document-wide
roles are gone, and that real nested sidebars, comments, cards, ads inside
the article body, and occurrence conflicts keep their precedence. No page of
an earlier run is used or rescored here.
"""

from __future__ import annotations

import pytest

from tools.content_evidence import categorize, extract_link_evidence

TARGET = "https://client.example/"
PAGE = "https://donor.example/blog/post"
SCHEMA = "https://schema.org/"
LINK = f"<a href='{TARGET}'>Client</a>"
PROP_LINK = f"<a itemprop='url' href='{TARGET}'>Client</a>"
QA_PAGE = '<script type="application/ld+json">{"@type": "QAPage"}</script>'


def _run(body: str, *, body_attrs: str = "", html_attrs: str = "", head: str = "",
         page_type: str | None = None) -> tuple[dict, dict]:
    html = f"<!doctype html><html lang='ru' {html_attrs}><head>{head}</head><body {body_attrs}>{body}</body></html>"
    evidence = extract_link_evidence(html, PAGE, [TARGET])
    return evidence, categorize(evidence, page_type_source=page_type)


LAYOUT = [
    ("class='post-template-default single sidebar-primary'", ""),
    ("class='sidebar-left widget-area'", ""),
    ("id='footer-fixed' class='menu-open'", ""),
    ("class='comments-open'", ""),
    ("class='listing-page profile-view'", ""),
    ("class='entry-content'", ""),
    ("", "class='sidebar-open'"),
    ("", "id='comments'"),
]


# ---- the failure: a page-wide token decides a link with no closer container ---

@pytest.mark.parametrize(("body_attrs", "html_attrs"), LAYOUT)
def test_a_page_wide_token_never_locates_a_link(body_attrs: str, html_attrs: str) -> None:
    body = f"<main><article><div class='x-content'><p>Text {LINK}</p></div></article></main>"
    evidence, result = _run(body, body_attrs=body_attrs, html_attrs=html_attrs, page_type="/Article")
    [occurrence] = evidence["occurrences"]
    assert occurrence["nearest_roles"] == [] and occurrence["outer_roles"] == []
    assert result == {"hypothesis": "unknown", "basis": ["location:unlocated"], "conflicts": []}


@pytest.mark.parametrize(("body_attrs", "html_attrs"), LAYOUT)
def test_an_article_body_link_on_a_sidebar_layout_is_an_article(body_attrs: str, html_attrs: str) -> None:
    body = f"<main><div class='entry-content'><p>Text {LINK}</p></div></main><aside class='sidebar'>Other</aside>"
    _, result = _run(body, body_attrs=body_attrs, html_attrs=html_attrs, page_type="/Article")
    assert result == {"hypothesis": "articles", "basis": ["location:editorial", "page:corroborated"], "conflicts": []}


@pytest.mark.parametrize("body_attrs", ["class='sidebar-primary'", "class='comments-open'", "id='footer'"])
def test_a_page_wide_token_never_overrides_a_card_or_an_answer(body_attrs: str) -> None:
    card = f"<div itemscope itemtype='{SCHEMA}Organization'>{PROP_LINK}</div>"
    _, result = _run(card, body_attrs=body_attrs, page_type="/Listing/Business")
    assert result == {"hypothesis": "submits", "basis": ["location:listing", "page:corroborated"], "conflicts": []}
    answer = f"<div itemscope itemtype='{SCHEMA}Answer'><div class='x-text'>{LINK}</div></div>"
    _, result = _run(answer, body_attrs=body_attrs, head=QA_PAGE)
    assert result == {"hypothesis": "crowd", "basis": ["location:answer", "page:qa"], "conflicts": []}


def test_page_wide_tokens_are_still_counted_for_audit() -> None:
    evidence, _ = _run(f"<p>{LINK}</p>", body_attrs="class='sidebar-primary x-theme'")
    assert evidence["occurrences"][0]["unknown_class_tokens"] == 1  # x-theme; sidebar-primary names a role, now unused
    assert "sidebar" not in str(evidence)


# ---- preserved: real nested containers on a page with a layout token -------

SIDEBAR_LAYOUT = "class='single sidebar-primary comments-open'"


@pytest.mark.parametrize("container", [
    "<aside>{link}</aside>",
    "<div class='sidebar'><div class='x-w'>{link}</div></div>",
    "<div class='widget widget_text'><p>{link}</p></div>",
    "<footer><ul><li>{link}</li></ul></footer>",
    "<nav>{link}</nav>",
])
def test_a_real_nested_widget_stays_outside_the_editorial_body(container: str) -> None:
    _, result = _run(container.format(link=LINK), body_attrs=SIDEBAR_LAYOUT, page_type="/Article")
    assert result == {"hypothesis": "unknown", "basis": ["location:outside_editorial"], "conflicts": []}


def test_a_real_comment_stays_crowd() -> None:
    body = (f"<article><div class='entry-content'><p>Text</p></div>"
            f"<ol class='commentlist'><li class='comment'><div class='x-body'>{LINK}</div></li></ol></article>")
    _, result = _run(body, body_attrs=SIDEBAR_LAYOUT, page_type="/Article")
    assert result == {"hypothesis": "crowd", "basis": ["location:comment"], "conflicts": []}


def test_a_card_in_a_real_sidebar_stays_the_sidebar() -> None:
    body = f"<aside><div itemscope itemtype='{SCHEMA}Organization'>{PROP_LINK}</div></aside>"
    _, result = _run(body, body_attrs=SIDEBAR_LAYOUT, page_type="/Listing/Business")
    assert result["basis"] == ["location:outside_editorial"]


@pytest.mark.parametrize(("inner", "basis"), [
    ("<div class='ad-slot'>{link}</div>", ["location:editorial", "unlabelled_region_between"]),
    ("<aside class='promo'>{link}</aside>", ["location:outside_editorial"]),
    ("<div class='widget'>{link}</div>", ["location:outside_editorial"]),
])
def test_an_ad_nested_in_the_article_body_never_reads_as_the_article(inner: str, basis: list[str]) -> None:
    body = f"<div class='entry-content'><p>Text</p>{inner.format(link=LINK)}</div>"
    _, result = _run(body, body_attrs=SIDEBAR_LAYOUT, page_type="/Article")
    assert result["hypothesis"] == "unknown" and result["basis"] == basis


def test_occurrences_in_the_article_and_a_sidebar_still_disagree() -> None:
    body = f"<div class='entry-content'><p>{LINK}</p></div><aside>{LINK}</aside>"
    _, result = _run(body, body_attrs=SIDEBAR_LAYOUT, page_type="/Article")
    assert result == {"hypothesis": "unknown", "basis": ["occurrences_disagree"], "conflicts": ["editorial", "widget"]}


def test_two_occurrences_in_the_article_body_agree() -> None:
    body = f"<div class='entry-content'><p>{LINK}</p><p>Again {LINK}</p></div>"
    _, result = _run(body, body_attrs=SIDEBAR_LAYOUT, page_type="/Article")
    assert result["hypothesis"] == "articles"


@pytest.mark.parametrize(("body_attrs", "html_attrs", "page_type"), [
    (f"itemscope itemtype='{SCHEMA}DiscussionForumPosting'", "", None),
    ("itemprop='articleBody'", f"itemscope itemtype='{SCHEMA}Article'", "/Article"),
])
def test_page_wide_microdata_gives_no_role_either(body_attrs: str, html_attrs: str, page_type: str | None) -> None:
    """Deliberate: a whole-page posting or article body is the page, not a container; the link abstains."""
    evidence, result = _run(f"<div class='x'><p>{LINK}</p></div>", body_attrs=body_attrs, html_attrs=html_attrs,
                            page_type=page_type)
    assert evidence["occurrences"][0]["nearest_roles"] == []
    assert result == {"hypothesis": "unknown", "basis": ["location:unlocated"], "conflicts": []}
