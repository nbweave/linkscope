# -*- coding: utf-8 -*-
"""Offline tests for the experimental tools.content_evidence prototype.

Synthetic HTML only. Each fixture pins one case: the exact target link
decides, an ancestor article alone never makes an article, conflicting,
indirect, near or noscript evidence gives unknown, unsafe targets are
excluded and never rewritten, identity is strict, the isolated html5lib parse
keeps its size, depth, time and memory bounds, and no page text or network
access is involved.
"""

from __future__ import annotations

import ast
import json
import sys
import time
from pathlib import Path

import pytest

import tools.content_evidence as ce
from tools.content_evidence import (
    MAX_DEPTH,
    MAX_OCCURRENCES,
    EvidenceError,
    categorize,
    exact_key,
    extract_link_evidence,
    target_safety,
)

TARGET = "https://client.example/services"
PAGE = "https://donor.example/blog/post-1"
REPO = Path(__file__).resolve().parents[2]
# The parser lives in linkscope/pagereads/evidence.py; tools/content_evidence.py is an alias of that module object.
MODULE = REPO / "linkscope" / "pagereads" / "evidence.py"


def _page(body: str, head: str = "") -> str:
    return f"<!doctype html><html lang='ru-RU'><head>{head}</head><body>{body}</body></html>"


def _run(body: str, *, head: str = "", targets: list[str] | None = None, page_type: str | None = None,
         **kwargs: object) -> tuple[dict, dict]:
    evidence = extract_link_evidence(_page(body, head), PAGE, targets or [TARGET], **kwargs)
    return evidence, categorize(evidence, page_type_source=page_type)


def _link(href: str = TARGET, text: str = "Client") -> str:
    return f"<a href='{href}'>{text}</a>"


# ---- location of the exact link --------------------------------------------

def test_a_comment_nested_under_an_article_is_crowd_not_article() -> None:
    evidence, result = _run(
        f"<article class='post'><div class='entry-content'><p>Text</p></div>"
        f"<ol class='commentlist'><li class='comment'><div class='comment-body'>{_link()}</div></li></ol>"
        f"</article>", page_type="/Article")
    [occurrence] = evidence["occurrences"]
    assert occurrence["nearest_roles"] == ["comment"] and occurrence["landmarks"] == {"article": 1}
    assert result["hypothesis"] == "crowd"


def test_a_link_in_the_article_body_is_an_article_only_when_corroborated() -> None:
    body = f"<article><div class='entry-content'><p>Text {_link()}</p></div></article>"
    assert _run(body, page_type="/Article")[1]["hypothesis"] == "articles"
    assert _run(body)[1] == {"hypothesis": "unknown", "basis": ["location:editorial", "uncorroborated"],
                             "conflicts": []}


def test_a_sidebar_inside_main_is_outside_the_editorial_body() -> None:
    evidence, result = _run(
        f"<main><article><div class='entry-content'>Text</div></article>"
        f"<div class='sidebar'><div class='widget widget_links'>{_link()}</div></div></main>",
        page_type="/Article")
    [occurrence] = evidence["occurrences"]
    assert occurrence["landmarks"] == {"main": 1} and occurrence["nearest_roles"] == ["widget"]
    assert result == {"hypothesis": "unknown", "basis": ["location:outside_editorial"], "conflicts": []}


def test_a_shared_widget_inside_an_article_wrapper_is_not_editorial() -> None:
    _, result = _run(f"<article><div class='entry-content'>Text</div><aside>{_link()}</aside></article>",
                     page_type="/Article")
    assert result["basis"] == ["location:outside_editorial"]


def test_client_links_in_distinct_regions_give_unknown_and_keep_each() -> None:
    evidence, result = _run(
        f"<article><div class='entry-content'>{_link()}</div>"
        f"<div id='comments'><div class='comment'>{_link('https://CLIENT.example/services')}</div></div>"
        f"</article><footer>{_link(TARGET + '#top')}</footer>", page_type="/Article")
    assert evidence["matches"] == 3 and len(evidence["occurrences"]) == 3
    assert result["conflicts"] == ["comment", "editorial", "widget"]


def test_repeated_links_in_one_region_agree() -> None:
    evidence, result = _run(f"<div class='comment'>{_link()} {_link()}</div>")
    assert evidence["matches"] == 2 and result["hypothesis"] == "crowd"


def test_an_unrelated_comment_schema_does_not_move_the_link() -> None:
    head = ('<script type="application/ld+json">{"@context":"https://schema.org",'
            '"@graph":[{"@type":"Article"},{"@type":"Comment","text":"x"}]}</script>')
    evidence, result = _run(f"<div class='entry-content'>{_link()}</div>"
                            "<div itemscope itemtype='https://schema.org/Comment'>Other text</div>", head=head)
    assert {"article", "comment"} <= set(evidence["page"]["schema_types"])
    assert evidence["occurrences"][0]["nearest_roles"] == ["editorial"]
    assert result["hypothesis"] == "articles"


def test_schema_anywhere_on_the_page_is_not_link_location() -> None:
    _, result = _run(f"<div>{_link()}</div>", head='<script type="application/ld+json">{"@type": "Comment"}</script>')
    assert result == {"hypothesis": "unknown", "basis": ["location:unlocated"], "conflicts": []}


@pytest.mark.parametrize("fake", ["commentary", "xcomment", "nocomments", "my-comment", "comments2",
                                  "sidebarless", "Profiles"])
def test_near_miss_class_names_are_counted_not_trusted(fake: str) -> None:
    evidence, result = _run(f"<div class='{fake}'>{_link()}</div>")
    [occurrence] = evidence["occurrences"]
    assert occurrence["nearest_roles"] == [] and occurrence["unknown_class_tokens"] == 1
    assert result["hypothesis"] == "unknown"


def test_a_container_that_declares_two_roles_is_a_conflict() -> None:
    _, result = _run(f"<div class='comment entry-content'>{_link()}</div>", page_type="/Article")
    assert result["basis"] == ["location:conflicting_container"]


def test_listing_and_profile_need_page_level_corroboration() -> None:
    listing = f"<div class='company-card'>{_link()}</div>"
    assert _run(listing)[1]["basis"] == ["location:listing", "uncorroborated"]
    assert _run(listing, page_type="/Listing/Business")[1]["hypothesis"] == "submits"
    assert _run(listing, page_type="/Directory")[1]["hypothesis"] == "unknown"  # not observed, not reviewed
    profile = f"<div class='user-profile'>{_link()}</div>"
    assert _run(profile)[1]["hypothesis"] == "unknown"
    assert _run(profile, page_type="/Profile")[1]["hypothesis"] == "unknown"  # not observed, not reviewed
    profile_page = '<script type="application/ld+json">{"@type": "ProfilePage"}</script>'
    assert _run(profile, head=profile_page)[1]["hypothesis"] == "submits"


def test_an_address_country_is_page_metadata_and_never_geography() -> None:
    head = '<script type="application/ld+json">{"@type":"LocalBusiness","address":{"addressCountry":"RU"}}</script>'
    evidence, result = _run(f"<div class='listing'>{_link()}</div>", head=head)
    assert evidence["page"]["address_country_present"] is True and "RU" not in json.dumps(evidence)
    # classifier spec §4.3: a place-bound listing is regional or a submit only against a target market, never guessed.
    assert result == {"hypothesis": "unknown", "basis": ["location:listing", "page:corroborated",
                                                          "market_binding_required"],
                      "conflicts": ["regional_directory", "submits"]}


@pytest.mark.parametrize("body", [
    "<article><div class='discussion'><div class='c-item'>{link}</div></div></article>",
    "<article><h1>Post</h1><section><article><p>{link}</p></article></section></article>",
    "<article><p>{link}</p></article>",
])
def test_an_article_ancestor_alone_never_makes_an_article(body: str) -> None:
    assert _run(body.format(link=_link()), page_type="/Article")[1]["hypothesis"] == "unknown"


@pytest.mark.parametrize("inner", ["<div class='discussion'>{link}</div>",
                                   "<section><article>{link}</article></section>",
                                   "<figure class='promo-box'>{link}</figure>",
                                   "<blockquote class='sponsored-note'>{link}</blockquote>",
                                   "<span class='ad-slot'>{link}</span>",
                                   "<table><tr><td>{link}</td></tr></table>"])
def test_an_unlabelled_region_inside_the_editorial_body_gives_unknown(inner: str) -> None:
    _, result = _run(f"<div class='entry-content'>{inner.format(link=_link())}</div>", page_type="/Article")
    assert result["basis"] == ["location:editorial", "unlabelled_region_between"]


def test_plain_inline_and_list_markup_inside_the_body_stays_editorial() -> None:
    _, result = _run(f"<div class='entry-content'><ul><li><p><strong>{_link()}</strong></p></li></ul></div>",
                     page_type="/Article")
    assert result["hypothesis"] == "articles"


@pytest.mark.parametrize(("page_type", "head"), [
    ("/Listing/Business", '<script type="application/ld+json">{"@type": "Article"}</script>'),
    ("/Article", '<script type="application/ld+json">{"@type": "LocalBusiness"}</script>'),
])
def test_page_signals_that_disagree_give_unknown(page_type: str, head: str) -> None:
    _, result = _run(f"<div class='entry-content'>{_link()}</div>", head=head, page_type=page_type)
    assert result["basis"] == ["location:editorial", "page_signals_disagree"]


def test_a_page_signal_for_another_reading_is_a_disagreement() -> None:
    _, result = _run(f"<div class='entry-content'>{_link()}</div>", page_type="/Listing/Business")
    assert result == {"hypothesis": "unknown", "basis": ["location:editorial", "page_signals_disagree"],
                      "conflicts": ["listing"]}


@pytest.mark.parametrize("body", [
    "<aside><div itemscope itemtype='https://schema.org/LocalBusiness'>{link}</div></aside>",
    "<div itemscope itemtype='https://schema.org/LocalBusiness'>{link}</div>",
])
def test_an_elements_own_itemtype_never_corroborates_its_reading(body: str) -> None:
    evidence, result = _run(body.format(link=_link()))
    assert evidence["page"]["itemtypes"] == ["localbusiness"] and evidence["page"]["schema_types"] == []
    assert result["hypothesis"] == "unknown"


def test_json_ld_is_the_page_level_schema_that_corroborates() -> None:
    head = '<script type="application/ld+json">{"@type": "LocalBusiness"}</script>'
    body = "<div itemscope itemtype='https://schema.org/LocalBusiness'>{link}</div>"
    # Corroborated, but a LocalBusiness is place-bound, so the category waits for market binding.
    assert _run(body.format(link=_link()), head=head)[1]["basis"] == [
        "location:listing", "page:corroborated", "market_binding_required"]
    profile = '<script type="application/ld+json">{"@type": "ProfilePage"}</script>'
    body = "<div itemscope itemtype='https://schema.org/Person'>{link}</div>"
    assert _run(body.format(link=_link()), head=profile)[1]["hypothesis"] == "submits"


def test_unread_occurrences_make_the_result_unknown() -> None:
    body = f"<div class='comment'>{_link() * MAX_OCCURRENCES}</div><div class='entry-content'>{_link() * 5}</div>"
    evidence, result = _run(body)
    assert {o["nearest_roles"][0] for o in evidence["occurrences"]} == {"comment"}
    assert evidence["truncated"] is True and result["basis"] == ["occurrences_truncated"]


def test_a_void_element_never_becomes_the_container_of_a_later_link() -> None:
    evidence, _ = _run(f"<div class='entry-content'><img class='comment-icon' src='a.png'><br class='widget'>"
                       f"{_link()}</div>")
    assert evidence["occurrences"][0]["nearest_roles"] == ["editorial"]


# ---- strict identity -------------------------------------------------------

@pytest.mark.parametrize("href", [
    "HTTPS://CLIENT.EXAMPLE/services",          # scheme and host case
    "https://client.example:443/services",      # the scheme's default port
    "https://client.example/serv%69ces",        # an escape of an unreserved character
    "https://client.example/services#reviews",  # the fragment is never sent
    "//client.example/services",                # scheme-relative on an https page
    "https://client.example/a/../services",     # dot segments
    "https://client.example/./services",
    "https:\\\\client.example\\services",       # the URL standard reads a backslash as a slash
    "https://client.example/ser\nvices",        # the URL standard drops tab and newline
])
def test_standards_equivalent_hrefs_are_the_same_resource(href: str) -> None:
    evidence, _ = _run(_link(href))
    assert evidence["status"] == "found" and evidence["occurrences"][0]["target"] == TARGET


@pytest.mark.parametrize(("href", "differences"), [
    ("https://www.client.example/services", ["www"]),
    ("http://client.example/services", ["scheme"]),
    ("https://client.example/services/", ["trailing_slash"]),
    ("https://client.example./services", ["trailing_dot"]),
    ("https://client.example:8443/services", ["port"]),
    ("https://client.example:80/services", ["port"]),  # 80 is not the https default
    ("https://client.example/services?utm_source=x", ["query"]),
    ("https://client.example/services?", ["query"]),
    ("HTTP://WWW.client.example/services/", ["scheme", "www", "trailing_slash"]),
])
def test_other_forms_are_near_matches_never_exact(href: str, differences: list[str]) -> None:
    evidence, result = _run(f"<div class='comment'>{_link(href)}</div>")
    assert evidence["status"] == "absent" and evidence["occurrences"] == []
    assert [n["differences"] for n in evidence["near_matches"]] == [differences]
    assert result == {"hypothesis": "unknown", "basis": ["status:absent", "near_matches_only"], "conflicts": []}


def test_the_default_port_belongs_to_its_scheme() -> None:
    evidence, _ = _run(_link("http://client.example:443/services"), targets=["http://client.example/services"])
    assert evidence["status"] == "absent" and evidence["near_matches"][0]["differences"] == ["port"]
    assert _run(_link("http://client.example:80/services"), targets=["http://client.example/services"]
                )[0]["status"] == "found"


def test_a_target_that_cannot_be_compared_is_excluded_by_reason() -> None:
    evidence = extract_link_evidence(_page(_link()), PAGE, ["https://client.example/\ud800"])
    assert evidence["status"] == "excluded_pending_review"
    assert evidence["excluded"] == ["a URL that cannot be compared"]


@pytest.mark.parametrize(("target", "href"), [
    ("https://www.client.example/services", TARGET),
    ("https://client.example/services/", TARGET),
    ("http://client.example/services", TARGET),
])
def test_identity_is_strict_in_both_directions(target: str, href: str) -> None:
    evidence, _ = _run(_link(href), targets=[target])
    assert evidence["status"] == "absent" and len(evidence["near_matches"]) == 1


@pytest.mark.parametrize("href", [
    "https://client.example/Services",
    "https://client.example/services/more",
    "https://sub.client.example/services",
    "https://client.example.evil.example/services",
    "ftp://client.example/services",
    "https://user@client.example/services",
    "https://client.example/a%2Fservices",
])
def test_different_resources_are_neither_exact_nor_near(href: str) -> None:
    evidence, _ = _run(_link(href))
    assert evidence["status"] == "absent" and evidence["near_matches"] == []


def test_a_near_match_elsewhere_never_changes_the_exact_reading() -> None:
    body = f"<div class='comment'>{_link()}</div><footer>{_link('https://www.client.example/services')}</footer>"
    evidence, result = _run(body)
    assert len(evidence["occurrences"]) == 1 and len(evidence["near_matches"]) == 1
    assert result["hypothesis"] == "crowd"


def test_two_targets_in_different_forms_are_not_merged() -> None:
    targets = ["https://client.example/a", "https://www.client.example/a"]
    evidence, _ = _run(_link(targets[0]) + _link(targets[1]), targets=targets)
    assert sorted(o["target"] for o in evidence["occurrences"]) == sorted(targets)
    assert evidence["near_matches"] == []


def test_a_query_bearing_href_is_never_stripped_into_an_exact_match() -> None:
    evidence, _ = _run(_link(TARGET + "?utm_source=mail&utm_campaign=s3cr3t"))
    assert evidence["status"] == "absent" and evidence["near_matches"][0]["differences"] == ["query"]
    assert "s3cr3t" not in json.dumps(evidence)


def test_a_fragment_is_recorded_on_the_occurrence() -> None:
    evidence, _ = _run(_link(TARGET + "#reviews"))
    assert evidence["occurrences"][0]["fragment_present"] is True


@pytest.mark.parametrize(("href", "target", "status"), [
    ("https://strasse.de/", "https://strasse.de/", "found"),
    ("https://straße.de/", "https://strasse.de/", "absent"),  # IDNA2003 would map it
    ("https://client.example/a%2Fb", "https://client.example/a/b", "absent"),
    ("https://client.example/%ff", "https://client.example/%FF", "found"),  # escape case only
    ("https://client.example/%FF", "https://client.example/%FE", "absent"),
    ("https://client.example/%FF", "https://client.example/%EF%BF%BD", "absent"),
    ("https://client.example/услуги", "https://client.example/%D1%83%D1%81%D0%BB%D1%83%D0%B3%D0%B8", "found"),
])
def test_encoded_url_forms(href: str, target: str, status: str) -> None:
    assert extract_link_evidence(_page(_link(href)), PAGE, [target])["status"] == status


def test_an_idn_target_matches_its_punycode_form() -> None:
    evidence = extract_link_evidence(_page(_link("https://xn--80aswg.xn--p1ai/")), PAGE, ["https://сайт.рф"])
    assert evidence["status"] == "found"


def test_relative_hrefs_resolve_against_the_final_url_or_base() -> None:
    target = "https://donor.example/partners/client"
    after = extract_link_evidence(_page(_link("client")), "https://donor.example/old", [target],
                                  final_url="https://donor.example/partners/")
    assert after["status"] == "found" and after["page_redirected"] is True
    based = extract_link_evidence(_page(_link("client"), head="<base href='https://donor.example/partners/'>"),
                                  PAGE, [target])
    assert based["status"] == "found" and based["page_redirected"] is False
    relative_base = extract_link_evidence(_page(_link("client"), head="<base href='/partners/'>"), PAGE, [target])
    assert relative_base["status"] == "found"


@pytest.mark.parametrize("wrapped", ["https://donor.example/go?url=https%3A%2F%2Fclient.example%2Fservices",
                                     "https://donor.example/go?to=%2F%2Fclient.example%2Fservices"])
def test_a_redirect_wrapper_is_indirect_and_never_decides(wrapped: str) -> None:
    evidence, result = _run(f"<div class='comment'>{_link(wrapped)}</div>")
    assert evidence["occurrences"][0]["via"] == "query_parameter"
    assert result["basis"] == ["location:indirect"]


def test_an_absent_target_is_unknown() -> None:
    evidence, result = _run("<article><p>No links</p></article>", page_type="/Article")
    assert evidence["status"] == "absent" and evidence["occurrences"] == [] and evidence["near_matches"] == []
    assert result["basis"] == ["status:absent"]


def test_exact_key_refuses_what_it_cannot_compare() -> None:
    assert exact_key("mailto:a@client.example") is None
    assert exact_key("javascript:alert(1)") is None
    assert exact_key("https://user:pw@client.example/") is None
    assert exact_key("https://client.example") == "https://client.example/"
    assert exact_key("https://client.example/?") != exact_key("https://client.example/")
    assert exact_key("https://client.example/?b=2&a=1") != exact_key("https://client.example/?a=1&b=2")


# ---- parser: the HTML5 tree builder ----------------------------------------

def test_malformed_html_is_read_without_losing_the_link_context() -> None:
    body = (f"<article><div class='entry-content'><p>Unclosed <b>bold</span>"
            f"<div class='comment'><p>{_link()}</article>"
            f"<footer><a href={TARGET} class=x>bare</a></footer></div></div>")
    evidence, result = _run(body)
    first, second = evidence["occurrences"]
    assert first["nearest_roles"] == ["comment"]
    assert second["nearest_roles"] == ["widget"] and "article" not in second["ancestor_tags"]
    assert result["conflicts"] == ["comment", "widget"]


@pytest.mark.parametrize("junk", ["<a href='http://[::1'>x</a>", "<a href='https://a.example:99999/'>x</a>",
                                  "<a href>x</a>", "<<<>>>", "<div class='comment'>", "</div></div>"])
def test_broken_markup_and_hrefs_never_raise(junk: str) -> None:
    assert _run(junk + _link())[0]["status"] == "found"


def test_an_unterminated_tag_swallows_the_next_anchor_and_reads_as_absent() -> None:
    evidence, result = _run("<div class='comment'" + _link())
    assert evidence["status"] == "absent" and result["hypothesis"] == "unknown"


@pytest.mark.parametrize(("body", "expected"), [
    ("<div class='entry-content'><a class='reply' href='#'>Reply{link}</div>", ["editorial"]),
    ("<ul><li class='comment'>Text<li class='entry-content'>{link}</ul>", ["editorial"]),
    ("<p class='comment'>Text<div class='entry-content'>{link}</div>", ["editorial"]),
    ("<div class='entry-content'><b><p class='comment'>x</b>{link}</p></div>", ["comment"]),  # adoption agency
])
def test_implicit_end_tags_close_the_way_a_browser_does(body: str, expected: list[str]) -> None:
    assert _run(body.format(link=_link()))[0]["occurrences"][0]["nearest_roles"] == expected


def test_a_duplicate_href_keeps_the_first_value() -> None:
    assert _run(f"<a href='https://other.example/' href='{TARGET}'>x</a>")[0]["status"] == "absent"


@pytest.mark.parametrize("cells", ["<td class='entry-content'>Text<td class='links'>{link}",
                                   "<td class='entry-content'>Text<td>{link}",
                                   "<td class='entry-content'>Text<tr><td>{link}"])
def test_an_unclosed_table_cell_ends_where_a_browser_ends_it(cells: str) -> None:
    evidence, result = _run(f"<table><tr>{cells.format(link=_link())}</table>", page_type="/Article")
    assert evidence["occurrences"][0]["nearest_roles"] == [] and result["hypothesis"] == "unknown"


@pytest.mark.parametrize("close", ["</table>", "</tr></table>", "</tbody></table>"])
def test_a_table_end_tag_closes_past_an_open_cell(close: str) -> None:
    evidence, result = _run(f"<table><tbody><tr><td class='entry-content'>Text{close}<div>{_link()}</div>",
                            page_type="/Article")
    occurrence = evidence["occurrences"][0]
    assert "table" not in occurrence["ancestor_tags"] and occurrence["nearest_roles"] == []
    assert result["hypothesis"] == "unknown"


def test_a_phrasing_end_tag_never_closes_past_a_block() -> None:
    body = f"<div class='entry-content'><span><div class='discussion'>x</span>{_link()}</div></div>"
    evidence, result = _run(body, page_type="/Article")
    assert evidence["occurrences"][0]["unlabelled_regions_between"] == 1
    assert result["basis"] == ["location:editorial", "unlabelled_region_between"]


def test_a_block_end_tag_never_closes_past_a_table_cell() -> None:
    body = f"<div class='comment'><table><tr><td class='entry-content'></div>{_link()}</td></tr></table></div>"
    assert _run(body)[0]["occurrences"][0]["nearest_roles"] == ["editorial"]


def test_content_misplaced_in_a_table_is_fostered_out_of_it() -> None:
    evidence, _ = _run(f"<table class='entry-content'><tr><div class='comment'>{_link()}</div><td>c</td></tr></table>")
    occurrence = evidence["occurrences"][0]
    assert "table" not in occurrence["ancestor_tags"] and occurrence["nearest_roles"] == ["comment"]


def test_a_nested_table_keeps_its_own_cell_context() -> None:
    body = (f"<div class='comment'><table><tr><td><table><tr><td class='entry-content'>{_link()}"
            f"</td></tr></table></td></tr></table></div>")
    evidence, _ = _run(body)
    assert evidence["occurrences"][0]["nearest_roles"] == ["editorial"]
    assert evidence["occurrences"][0]["outer_roles"] == ["comment"]


def test_a_large_table_without_cell_end_tags_is_not_too_deep() -> None:
    evidence, _ = _run("<table><tr>" + "<td>x" * (MAX_DEPTH * 2) + "<td class='comment'>" + _link() + "</table>")
    assert evidence["status"] == "found" and evidence["occurrences"][0]["nearest_roles"] == ["comment"]


# ---- contexts: noscript, template, foreign content --------------------------

def test_a_link_inside_noscript_is_seen_and_never_decides() -> None:
    evidence, result = _run(f"<noscript><div class='comment'>{_link()}</div></noscript>")
    assert evidence["occurrences"][0]["context"] == ["noscript"]
    assert result["basis"] == ["location:noscript"]


def test_a_noscript_in_the_head_does_not_hide_a_link_that_breaks_out_of_it() -> None:
    evidence, _ = _run("", head=f"<noscript>{_link()}</noscript>")
    assert evidence["status"] == "found" and evidence["occurrences"][0]["context"] == []


def test_a_link_inside_a_template_is_inert_and_never_decides() -> None:
    evidence, result = _run(f"<template><div class='comment'>{_link()}</div></template>")
    assert evidence["status"] == "found" and evidence["occurrences"][0]["context"] == ["template"]
    assert result["basis"] == ["location:template"]


@pytest.mark.parametrize(("foreign", "kind"), [("<math><mi>{link}</mi></math>", "foreign:math"),
                                              ("<svg><foreignObject>{link}</foreignObject></svg>", "foreign:svg")])
def test_an_html_anchor_at_an_integration_point_counts_with_its_foreign_kind(foreign: str, kind: str) -> None:
    evidence, _ = _run(foreign.format(link=_link()))
    assert evidence["status"] == "found" and kind in evidence["occurrences"][0]["ancestor_tags"]


def test_custom_element_names_are_reported_by_kind_only() -> None:
    evidence, _ = _run(f"<ivan-petrov-widget><blink2>{_link()}</blink2></ivan-petrov-widget>")
    assert evidence["occurrences"][0]["ancestor_tags"][-2:] == ["custom-element", "unknown-element"]
    assert "ivan" not in json.dumps(evidence)


def test_an_svg_anchor_is_never_counted() -> None:
    assert _run(f"<svg><a href='{TARGET}'><text>x</text></a></svg>")[0]["status"] == "absent"


# ---- bounds ----------------------------------------------------------------

def test_excessive_input_is_refused_before_parsing() -> None:
    evidence = extract_link_evidence("x" * 101, PAGE, [TARGET], max_bytes=100)
    assert evidence == {"version": ce.EVIDENCE_VERSION, "status": "input_too_large", "bytes": 101}
    assert categorize(evidence)["basis"] == ["status:input_too_large"]


def test_occurrences_are_capped_and_the_cap_is_visible() -> None:
    evidence, _ = _run(_link() * (MAX_OCCURRENCES + 5))
    assert len(evidence["occurrences"]) == MAX_OCCURRENCES
    assert evidence["matches"] == MAX_OCCURRENCES + 5 and evidence["truncated"] is True


def test_deep_nesting_keeps_a_bounded_ancestor_chain() -> None:
    evidence, _ = _run("<div>" * 400 + "<div class='comment'>" + _link())
    occurrence = evidence["occurrences"][0]
    assert len(occurrence["ancestor_tags"]) == 12 and occurrence["nearest_roles"] == ["comment"]


def test_nesting_beyond_the_depth_bound_is_refused() -> None:
    evidence, result = _run("<div>" * (MAX_DEPTH + 10) + _link())
    assert evidence["status"] == "input_too_deep" and result["basis"] == ["status:input_too_deep"]


def test_a_parse_over_its_time_limit_is_refused() -> None:
    start = time.monotonic()
    evidence, result = _run("<div>" * 200_000 + _link(), time_limit=2.0)
    assert evidence["status"] == "input_too_complex" and result["hypothesis"] == "unknown"
    assert time.monotonic() - start < 8


def test_a_parse_over_its_memory_limit_is_refused() -> None:
    hostile = ("<b><i><u><s><p>x</b>" * 60_000)[:MAX_OCCURRENCES * 100_000]
    evidence, _ = _run(hostile, memory_limit=192 << 20, time_limit=20.0)
    assert evidence["status"] == "input_too_complex" and evidence["limit"] in {"memory", "signal"}


def test_stray_end_tags_parse_quickly() -> None:
    start = time.monotonic()
    evidence, _ = _run("<div>" * 400 + "</b>" * 150_000 + _link())
    assert evidence["status"] == "found" and time.monotonic() - start < 8
    evidence, _ = _run("<span>" * 400 + "</div>" * 150_000 + _link())
    assert evidence["status"] == "found"


def test_landmarks_and_outer_roles_stay_bounded() -> None:
    evidence, _ = _run("<section class='comment'>" * 400 + _link() * MAX_OCCURRENCES)
    assert len(json.dumps(evidence)) < 20_000
    assert evidence["occurrences"][0]["landmarks"] == {"section": 400}


def test_a_parser_failure_is_raised_not_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "executable", "/bin/false")
    with pytest.raises(EvidenceError, match="exit 1"):
        extract_link_evidence(_page(_link()), PAGE, [TARGET])


# ---- unsafe targets --------------------------------------------------------

@pytest.mark.parametrize("url", [
    "https://user:pass@client.example/services", "https://user@client.example/services",
    "https://client.example/services?token=abc", "https://client.example/p?auth_token=s3cr3t",
    "https://client.example/p?X-Amz-Signature=s3cr3t", "https://client.example/p?id=5",
    "https://client.example/services#access_token=s3cr3t", "https://client.example/services?",
    "http://localhost/admin", "http://intranet/admin", "http://printer.local/", "http://10.0.0.5/",
    "http://127.1/", "http://2130706433/", "http://0x7f000001/", "http://[::1]/",
    "http://169.254.169.254/latest/meta-data", "file:///etc/passwd", "https://client.example:99999/",
    "http://localhost./", "http://127.0.0.1./", "http://metadata.google.internal./",
    "http://１２７.0.0.1/", "https://straße.de/", "http://127.0.0.1%2e/",
    "http://client_example.com/",
])
def test_unsafe_targets_are_excluded_pending_review(url: str) -> None:
    assert target_safety(url) is not None
    evidence = extract_link_evidence(_page(_link(url) + _link(TARGET)), PAGE, [url])
    assert evidence["status"] == "excluded_pending_review"
    assert "s3cr3t" not in json.dumps(evidence) and categorize(evidence)["hypothesis"] == "unknown"


def test_safe_targets_proceed_while_unsafe_ones_are_named_by_reason_only() -> None:
    evidence = extract_link_evidence(_page(_link()), PAGE, [TARGET, "https://admin:hunter2@client.example/"])
    assert evidence["status"] == "found" and evidence["excluded"] == ["credentials in the URL"]
    assert "hunter2" not in json.dumps(evidence)


@pytest.mark.parametrize("url", [TARGET, "https://8.8.8.8/", "https://[2001:4860::8888]/"])
def test_public_targets_are_usable(url: str) -> None:
    assert target_safety(url) is None


# ---- sanitized schema, separation and offline guarantees -------------------

def test_no_page_text_or_free_class_names_reach_the_evidence() -> None:
    evidence, _ = _run(f"<div class='comment secret-class-name'><p>Private text</p>"
                       f"{_link(text='Anchor words')}</div>", head="<title>Page title</title>")
    dumped = json.dumps(evidence)
    for text in ("Private text", "Anchor words", "Page title", "secret-class-name"):
        assert text not in dumped


def test_free_author_text_never_reaches_the_page_metadata() -> None:
    head = ('<script type="application/ld+json">{"@type": "Ivan Petrov +7999"}</script>'
            "<meta name='generator' content='Secret CMS by Ivan'>")
    evidence = extract_link_evidence(f"<html lang='x&lt;evil'><head>{head}</head><body>{_link()}</body></html>",
                                     PAGE, [TARGET])
    dumped = json.dumps(evidence)
    assert "Ivan" not in dumped and "evil" not in dumped
    assert evidence["page"]["schema_other_types"] == 1 and evidence["page"]["lang"] is None


def test_page_metadata_is_recorded_apart_from_link_location() -> None:
    evidence, _ = _run(_link(), head="<meta name='generator' content='WordPress 6.5'>")
    assert evidence["page"]["lang"] == "ru" and evidence["page"]["generator_present"] is True
    assert "WordPress" not in json.dumps(evidence)
    assert set(evidence["occurrences"][0]) == {
        "target", "via", "fragment_present", "ancestor_tags", "landmarks", "context", "nearest_roles",
        "outer_roles", "unlabelled_regions_between", "unknown_class_tokens", "rel", "item_property", "card"}


def test_rel_tokens_are_kept_from_a_closed_set() -> None:
    evidence, _ = _run(_link().replace("<a ", "<a rel='UGC nofollow noopener external' "))
    assert evidence["occurrences"][0]["rel"] == ["nofollow", "ugc"]


@pytest.mark.parametrize(("rel", "kept"), [("nofollow,ugc", ["nofollow", "ugc"]),
                                           ("sponsored, nofollow", ["nofollow", "sponsored"]),
                                           (",UGC,,external,", ["ugc"]),
                                           ("nofollow ugc", ["nofollow", "ugc"]),
                                           ("nofollow\tugc\nsponsored", ["nofollow", "sponsored", "ugc"]),
                                           ("noopener", []), ("", [])])
def test_rel_values_may_be_comma_separated_as_google_documents(rel: str, kept: list[str]) -> None:
    # Google accepts "a space- or comma-separated list" of rel values (Search Central, "Qualify your outbound
    # links", updated 2025-12-10); recording only, no rule reads rel. Whitespace-only values read as before.
    evidence, _ = _run(_link().replace("<a ", f"<a rel='{rel}' "))
    assert evidence["occurrences"][0]["rel"] == kept


def test_rel_without_a_comma_splits_exactly_as_before() -> None:
    # The old rule was str.split(); for every whitespace character Python knows, the new split keeps the same tokens
    import re

    spaces = [chr(c) for c in range(sys.maxunicode + 1) if chr(c).isspace()]
    for space in spaces:
        value = f"{space}NOFOLLOW{space}{space}ugc{space}noopener{space}"
        assert {t for t in re.split(r"[\s,]+", value.lower()) if t} == set(value.lower().split()), repr(space)


def test_the_rule_table_reads_hand_built_evidence_without_the_extractor() -> None:
    occurrence = {"via": "href", "nearest_roles": ["comment"], "context": []}
    assert categorize({"status": "found", "occurrences": [occurrence]})["hypothesis"] == "crowd"
    assert categorize({"status": "found", "occurrences": [occurrence, {**occurrence, "via": "query_parameter"}]}
                      )["conflicts"] == ["comment", "indirect"]


def test_the_prototype_imports_no_network_or_production_code() -> None:
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    names = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
             for alias in node.names}
    names |= {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
    assert names <= {"__future__", "base64", "codecs", "importlib", "ipaddress", "json", "os", "re", "subprocess",
                     "sys", "pathlib", "typing", "urllib", "html5lib", "resource", "unicodedata"}
    source = MODULE.read_text(encoding="utf-8")
    assert "urllib.request" not in source and "urlopen" not in source and "socket" not in source


def _html5lib_imports(tree: ast.AST) -> list[tuple[str, bool]]:
    """(name, inside a function body) for every import of html5lib in a module."""
    found: list[tuple[str, bool]] = []

    def visit(node: ast.AST, in_function: bool) -> None:
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        found.extend((name, in_function) for name in names if name.split(".")[0] == "html5lib")
        inner = in_function or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
        for child in ast.iter_child_nodes(node):
            visit(child, inner)

    visit(tree, False)
    return found


def test_no_production_code_imports_the_html5lib_dependency() -> None:
    # The one exception is the page-read parser itself, and there only inside function bodies, so importing any
    # impl module never loads html5lib (live donor reads, contract 2.5).
    owner = REPO / "linkscope" / "pagereads" / "evidence.py"
    for path in (REPO / "linkscope").rglob("*.py"):
        found = _html5lib_imports(ast.parse(path.read_text(encoding="utf-8")))
        if path == owner:
            assert found and all(inside for _, inside in found), path
        else:
            assert not found, path


def _default_install(config: dict) -> tuple[set[str], list[str]]:
    """The groups a plain uv sync installs, include-group followed, and their requirement strings."""
    uv = config.get("tool", {}).get("uv", {})
    default_groups = uv.get("default-groups", ["dev"])
    assert isinstance(default_groups, list), default_groups  # "all" would install every group
    groups, pending, requirements = set(), list(default_groups), list(uv.get("dev-dependencies", []))
    while pending:
        name = pending.pop()
        if name in groups:
            continue
        groups.add(name)
        for entry in config.get("dependency-groups", {}).get(name, []):
            if isinstance(entry, dict):
                pending.append(entry["include-group"])
            else:
                requirements.append(entry)
    return groups, requirements


def test_html5lib_is_an_exact_runtime_pin_identical_in_the_group_and_the_lock() -> None:
    # The live donor reads parse pages at runtime (contract 2.5): the three pins are runtime dependencies, exact,
    # and the content-evidence group and uv.lock hold the very same versions.
    import tomllib

    config = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    pins = {"html5lib==1.1", "six==1.17.0", "webencodings==0.5.1"}
    runtime = {dep for dep in config["project"]["dependencies"] if dep.split("=")[0] in {"html5lib", "six", "webencodings"}}
    assert runtime == pins
    assert set(config["dependency-groups"]["content-evidence"]) == pins
    lock = tomllib.loads((REPO / "uv.lock").read_text(encoding="utf-8"))
    versions = {package["name"]: package["version"] for package in lock["package"]}
    assert {f"{name}=={versions[name]}" for name in ("html5lib", "six", "webencodings")} == pins


@pytest.mark.parametrize("addition", [
    '[tool.uv]\ndefault-groups = "all"\n',
    '[tool.uv]\ndefault-groups = ["dev", "content-evidence"]\n',
    '[tool.uv]\ndev-dependencies = ["html5lib==1.1"]\n',
])
def test_the_default_install_check_catches_every_way_html5lib_becomes_default(addition: str) -> None:
    import tomllib

    config = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8") + "\n" + addition)
    with pytest.raises(AssertionError):
        groups, requirements = _default_install(config)
        assert "content-evidence" not in groups and not any("html5lib" in dep for dep in requirements)


@pytest.mark.parametrize("entry", [{"include-group": "content-evidence"}, "html5lib==1.1"])
def test_the_default_install_check_follows_the_dev_group(entry: object) -> None:
    import tomllib

    config = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    config["dependency-groups"]["dev"].append(entry)
    groups, requirements = _default_install(config)
    assert "content-evidence" in groups or any("html5lib" in dep for dep in requirements)


def test_a_missing_dependency_group_fails_with_the_setup_step(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.util

    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: None if name == "html5lib" else real(name, *a))
    with pytest.raises(EvidenceError, match="uv sync --frozen --group content-evidence"):
        extract_link_evidence(_page(_link()), PAGE, [TARGET])


def test_the_command_reads_a_local_file_only(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    page = tmp_path / "page.html"
    page.write_text(_page(f"<div class='comment'>{_link()}</div>"), encoding="utf-8")
    assert ce.main([str(page), PAGE, TARGET]) == 0
    assert json.loads(capsys.readouterr().out)["hypothesis"]["hypothesis"] == "crowd"
    assert ce.main([str(page)]) == 1


# ---- review of 2e70272 -----------------------------------------------------

def test_an_ipv6_literal_keeps_its_brackets_in_the_key() -> None:
    assert exact_key("https://[2001:4860::1:8443]/") != exact_key("https://[2001:4860::1]:8443/")
    assert exact_key("https://[2001:4860::1]:8443/") == "https://[2001:4860::1]:8443/"


def test_an_ipv6_target_and_an_ipv6_href_never_crash_the_page() -> None:
    evidence = extract_link_evidence(_page(_link("https://[2001:db8::1]/") + _link("https://[2001:4860::8888]/")),
                                     PAGE, ["https://[2001:4860::8888]/"])
    assert evidence["status"] == "found" and evidence["near_matches"] == []


@pytest.mark.parametrize("href", ["https://client.example/services\u00a0", "\u00a0https://client.example/services",
                                  "https://client.example/services\u3000"])
def test_unicode_spaces_are_part_of_the_url_not_trimmed(href: str) -> None:
    assert _run(_link(href))[0]["status"] == "absent"


@pytest.mark.parametrize("href", ["  https://client.example/services  ", "\x01https://client.example/services"])
def test_c0_controls_and_spaces_around_an_href_are_trimmed(href: str) -> None:
    assert _run(_link(href))[0]["status"] == "found"


def test_a_malformed_wrapper_value_on_the_page_never_crashes_it() -> None:
    evidence, _ = _run(_link("https://x.example/r?u=http://[secret]") + f"<div class='comment'>{_link()}</div>")
    assert evidence["status"] == "found" and "secret" not in json.dumps(evidence)


def test_a_malformed_base_falls_back_to_the_document_url() -> None:
    target = "https://donor.example/blog/client"
    evidence = extract_link_evidence(_page(_link("client"), head="<base href='http://[x'>"), PAGE, [target])
    assert evidence["status"] == "found"


def test_a_parser_error_reports_only_its_type(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_payload: object) -> None:
        raise ValueError("author text s3cr3t")

    import io

    monkeypatch.setattr(ce, "_parse_worker", broken)

    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"{}")))
    monkeypatch.setattr(ce, "_limits", lambda *_: None)
    written: list[bytes] = []
    monkeypatch.setattr(ce.os, "write", lambda _fd, data: written.append(bytes(data)) or len(data))
    assert ce._worker_main(1 << 30, 5) == 4
    assert json.loads(b"".join(written)) == {"error": "ValueError"}


def test_a_windows_1251_page_is_decoded_from_its_meta_charset() -> None:
    target = "https://client.example/\u0443\u0441\u043b\u0443\u0433\u0438"
    document = (f"<html><head><meta charset='windows-1251'></head><body>"
                f"<div class='comment'><a href='{target}'>x</a></div></body></html>").encode("cp1251")
    evidence = extract_link_evidence(document, PAGE, [target])
    assert evidence["status"] == "found" and categorize(evidence)["hypothesis"] == "crowd"


def test_a_transport_encoding_decodes_a_page_without_meta_charset() -> None:
    target = "https://client.example/\u0443\u0441\u043b\u0443\u0433\u0438"
    document = f"<html><body><a href='{target}'>x</a></body></html>".encode("cp1251")
    assert extract_link_evidence(document, PAGE, [target])["status"] == "absent"
    assert extract_link_evidence(document, PAGE, [target], transport_encoding="windows-1251")["status"] == "found"


def test_a_comment_container_decides_even_with_an_unlabelled_wrapper() -> None:
    # Stated asymmetry: inside a comment every link is user-contributed, so crowd stands;
    # an editorial, listing or profile reading needs no unlabelled region between.
    evidence, result = _run(f"<div class='comments-area'><div class='partner-block'>{_link()}</div></div>")
    assert evidence["occurrences"][0]["unlabelled_regions_between"] == 1 and result["hypothesis"] == "crowd"


def test_the_parent_never_copies_the_childs_stderr_into_the_error(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    class Done:
        returncode = 4

        def communicate(self, _input: bytes, *, timeout: float) -> tuple[bytes, bytes]:
            assert 0 < timeout <= ce.PARSE_TIME_LIMIT_S
            return b'{"error": "ValueError"}', b"ValueError: s3cr3t"

        def poll(self) -> int:
            return self.returncode

        def wait(self, *, timeout: float) -> int:
            assert 0 < timeout <= ce._process_backend().CLEANUP_S
            return self.returncode

    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_k: Done())
    with pytest.raises(EvidenceError) as raised:
        extract_link_evidence(_page(_link()), PAGE, [TARGET])
    assert str(raised.value) == "content parser failed with exit 4: ValueError"
    assert "s3cr3t" not in str(raised.value)


# ---- re-review of adc7df6 --------------------------------------------------

def test_utf8_bytes_without_any_charset_signal_are_read_as_utf8() -> None:
    target = "https://client.example/\u0443\u0441\u043b\u0443\u0433\u0438"
    document = f"<html><body><a href='{target}'>x</a></body></html>".encode("utf-8")
    assert extract_link_evidence(document, PAGE, [target])["status"] == "found"


def test_the_command_passes_a_transport_encoding(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    target = "https://client.example/\u0443\u0441\u043b\u0443\u0433\u0438"
    page = tmp_path / "page.html"
    page.write_bytes(f"<html><body><div class='comment'><a href='{target}'>x</a></div></body></html>".encode("cp1251"))
    assert ce.main([str(page), PAGE, target]) == 0
    assert json.loads(capsys.readouterr().out)["evidence"]["status"] == "absent"
    assert ce.main(["--transport-encoding", "windows-1251", str(page), PAGE, target]) == 0
    assert json.loads(capsys.readouterr().out)["hypothesis"]["hypothesis"] == "crowd"


@pytest.mark.parametrize("url", ["https://[vc.ru]/a", "https://[v1.fe80::a]/", "https://[fe80::1%25eth0]/",
                                 "https://[127.0.0.1]/"])
def test_a_bracketed_host_must_be_a_plain_ipv6_address(url: str) -> None:
    assert exact_key(url) is None and target_safety(url) == "an unparsable URL"


def test_an_ipvfuture_href_never_matches_the_host_it_spells() -> None:
    evidence, _ = _run(_link("https://[vc.ru]/a"), targets=["https://vc.ru/a"])
    assert evidence["status"] == "absent" and evidence["near_matches"] == []
