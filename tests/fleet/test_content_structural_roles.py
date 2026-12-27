# -*- coding: utf-8 -*-
"""Offline tests: schema.org answer and card items as link containers, and directory-listing context.

Synthetic HTML only, one shape per failure seen on the 2026-09-26 development
examples (a Q&A answer in unlabelled markup, a directory card, listing text
that looks editorial) and one per shape that must not move: nested comments,
sidebars, footers and sponsor widgets, FAQ blocks, authors, publishers and
manufacturers, companies named in article text, and page-wide items. No page
of that run is used or rescored here.
"""

from __future__ import annotations

import json

import pytest

import tools.content_evidence as ce
from tools.content_evidence import categorize, exact_key, extract_link_evidence

TARGET = "https://client.example/"
PAGE = "https://donor.example/section/page"
SCHEMA = "https://schema.org/"


def _run(body: str, *, head: str = "", page_type: str | None = None, root: str = "") -> tuple[dict, dict]:
    html = f"<!doctype html><html lang='ru'><head>{head}</head><body{root}>{body}</body></html>"
    evidence = extract_link_evidence(html, PAGE, [TARGET])
    return evidence, categorize(evidence, page_type_source=page_type)


def _item(kind: str, inner: str, extra: str = "") -> str:
    return f"<div itemscope itemtype='{SCHEMA}{kind}'{extra}>{inner}</div>"


LINK = f"<a href='{TARGET}'>Client</a>"
PROP_LINK = f"<a itemprop='url' href='{TARGET}'>Client</a>"
# Site-specific markup between a container and the link: classes outside the vocabulary.
WRAPPED = "<div class='x-body'><div class='x-inner'><span class='x-text'>{link}</span></div></div>"
JSON_LD = '<script type="application/ld+json">{{"@type": "{kind}"}}</script>'
QA_PAGE = f" itemscope itemtype='{SCHEMA}QAPage'"
ARTICLE_TEXT = "<div class='entry-content'><p>Text {inner}</p></div>"


# ---- answers and questions: crowd on a question-and-answer page only -------

@pytest.mark.parametrize("kind", ["Answer", "Question"])
@pytest.mark.parametrize(("head", "root"), [(JSON_LD.format(kind="QAPage"), ""), ("", QA_PAGE)])
def test_an_answer_on_a_qa_page_is_crowd_even_in_unlabelled_markup(kind: str, head: str, root: str) -> None:
    evidence, result = _run(_item(kind, WRAPPED.format(link=LINK)), head=head, root=root)
    assert evidence["occurrences"][0]["nearest_roles"] == ["answer"] and evidence["occurrences"][0]["card"] is None
    assert result == {"hypothesis": "crowd", "basis": ["location:answer", "page:qa"], "conflicts": []}


@pytest.mark.parametrize("prop", ["suggestedAnswer", "acceptedAnswer"])
def test_standard_qa_page_microdata_gives_crowd(prop: str) -> None:
    question = _item("Question", "<h1>Q?</h1>" + _item("Answer", f"<div itemprop='text'>{WRAPPED.format(link=LINK)}</div>",
                                                       f" itemprop='{prop}'"), " itemprop='mainEntity'")
    evidence, result = _run(question, root=QA_PAGE)
    assert evidence["page"]["itemtypes"] == ["answer", "qapage", "question"]
    assert result == {"hypothesis": "crowd", "basis": ["location:answer", "page:qa"], "conflicts": []}
    _, result = _run(question, root=f" itemscope itemtype='{SCHEMA}FAQPage'")
    assert result["basis"] == ["location:answer", "page_signals_disagree"]


def test_an_organization_cannot_borrow_the_answer_properties() -> None:
    _, result = _run(_item("Organization", PROP_LINK, " itemprop='suggestedAnswer'") + _item("Organization", ""),
                     page_type="/Listing/Business")
    assert result["basis"] == ["location:unlocated"]


@pytest.mark.parametrize(("head", "basis", "conflicts"), [
    ("", "uncorroborated", []),
    (JSON_LD.format(kind="FAQPage"), "page_signals_disagree", ["faqpage"]),
    (JSON_LD.format(kind="FAQPage") + JSON_LD.format(kind="QAPage"), "page_signals_disagree", ["faqpage", "qapage"]),
])
def test_an_answer_without_a_qa_page_or_in_a_faq_is_not_crowd(head: str, basis: str, conflicts: list[str]) -> None:
    _, result = _run(_item("Question", _item("Answer", LINK, " itemprop='acceptedAnswer'")), head=head)
    assert result == {"hypothesis": "unknown", "basis": ["location:answer", basis], "conflicts": conflicts}


def test_a_faq_block_inside_article_text_stays_the_article() -> None:
    faq = _item("Question", "<h3>Q?</h3>" + _item("Answer", f"<p>{LINK}</p>", " itemprop='acceptedAnswer'"),
                " itemprop='mainEntity'")
    _, result = _run(f"<div class='entry-content'>{faq}</div>", page_type="/Article")
    assert result["basis"][0] == "location:editorial"
    assert _run(f"<div class='entry-content'><p>{_item('Answer', LINK)}</p></div>",
                page_type="/Article")[1]["hypothesis"] == "articles"


def test_a_correction_comment_gives_no_role() -> None:
    _, result = _run(_item("CorrectionComment", LINK), head=JSON_LD.format(kind="QAPage"))
    assert result["basis"] == ["location:unlocated"]


# ---- precedence: nested comments, sidebars, footers and sponsor widgets ------

@pytest.mark.parametrize("outer", ["Comment", "DiscussionForumPosting"])
@pytest.mark.parametrize("card", ["Person", "Organization"])
@pytest.mark.parametrize("prop", [" itemprop='author'", ""])
def test_a_card_inside_a_comment_is_the_comment(outer: str, card: str, prop: str) -> None:
    body = _item(outer, "<p>Reply text</p>" + _item(card, PROP_LINK, prop))
    _, result = _run(body)
    assert result == {"hypothesis": "crowd", "basis": ["location:comment"], "conflicts": []}


def test_a_comment_class_and_a_card_type_on_one_element_is_the_comment() -> None:
    body = f"<div class='comment-author vcard' itemscope itemtype='{SCHEMA}Person'>{LINK}</div>"
    evidence, result = _run(body)
    assert evidence["occurrences"][0]["nearest_roles"] == ["comment"]
    assert result["hypothesis"] == "crowd"


REPEATED = "<ul class='x-list'>" + "".join(
    f"<li class='x-row'>{_item('Organization', '<span class=x-name>Firm</span>' + inner)}</li>"
    for inner in ("{link}", "", "")) + "</ul>"


@pytest.mark.parametrize("wrapper", ["<aside>{}</aside>", "<footer>{}</footer>", "<nav>{}</nav>",
                                     "<div class='sidebar'>{}</div>", "<div class='widget'>{}</div>"])
@pytest.mark.parametrize("cards", [_item("Organization", PROP_LINK), REPEATED.format(link=PROP_LINK),
                                   _item("Answer", LINK)])
def test_a_card_or_answer_inside_a_widget_stays_outside_the_editorial_body(wrapper: str, cards: str) -> None:
    _, result = _run(wrapper.format(cards), page_type="/Listing/Business", head=JSON_LD.format(kind="QAPage"))
    assert result == {"hypothesis": "unknown", "basis": ["location:outside_editorial"], "conflicts": []}


def test_a_card_under_both_a_comment_and_a_widget_is_a_conflict() -> None:
    body = "<aside>" + _item("Comment", _item("Person", PROP_LINK)) + "</aside>"
    assert _run(body)[1]["basis"] == ["location:conflicting_container"]


def test_editorial_text_inside_a_card_inside_a_sidebar_is_still_the_sidebar() -> None:
    body = "<aside>" + _item("Organization", f"<div class='entry-content'><p>{LINK}</p></div>") + "</aside>"
    assert _run(body, page_type="/Listing/Business")[1]["basis"] == ["location:outside_editorial"]


# ---- items that belong to what encloses them are not cards ------------------

@pytest.mark.parametrize(("parent", "prop"), [("Product", "manufacturer"), ("JobPosting", "hiringOrganization"),
                                              ("Event", "organizer"), ("Offer", "seller"), ("Review", "author")])
def test_an_organization_that_is_another_items_property_is_no_card(parent: str, prop: str) -> None:
    grid = "<div class='grid'>" + "".join(
        _item(parent, "<b>Thing</b>" + _item("Organization", inner, f" itemprop='{prop}'"))
        for inner in (PROP_LINK, "<b>Maker</b>")) + "</div>"
    evidence, result = _run(grid, page_type="/Listing/Product")
    assert evidence["occurrences"][0]["card"] is None
    assert result["hypothesis"] == "unknown" and "context:repeated_cards" not in result["basis"]


@pytest.mark.parametrize("card", [
    _item("Person", PROP_LINK),
    _item("Organization", PROP_LINK),
    _item("Person", PROP_LINK, " itemprop='author'"),
    _item("Organization", PROP_LINK, " itemprop='publisher'"),
])
def test_a_card_named_inside_article_text_stays_the_article(card: str) -> None:
    evidence, result = _run(ARTICLE_TEXT.format(inner=card.replace("<div ", "<span ").replace("</div>", "</span>")),
                            page_type="/Article")
    assert evidence["occurrences"][0]["card"] is None
    assert result == {"hypothesis": "articles", "basis": ["location:editorial", "page:corroborated"], "conflicts": []}


# ---- the genre/container case: listing text that looks editorial ------------

LISTING_TEXT = _item("Organization", f"<h1>Firm</h1><div class='entry-content'><p>About us: {LINK}</p></div>")


def test_editorial_text_inside_an_organization_card_is_the_listing() -> None:
    evidence, result = _run(LISTING_TEXT)
    [occurrence] = evidence["occurrences"]
    assert occurrence["nearest_roles"] == ["editorial"]
    assert occurrence["card"] == {"type": "organization", "repeated": 1, "place_bound": False}
    assert result["basis"] == ["location:listing", "uncorroborated"]  # one card is no directory


@pytest.mark.parametrize(("page_type", "head", "expected"), [
    ("/Listing/Business", "", ("submits", ["location:listing", "page:corroborated"], [])),
    # An article page whose wrapper declares an Organization: the card wraps the article, as before.
    ("/Article", "", ("articles", ["location:editorial", "page:corroborated"], [])),
    (None, JSON_LD.format(kind="Article"), ("articles", ["location:editorial", "page:corroborated"], [])),
    ("/Article", JSON_LD.format(kind="LocalBusiness"),
     ("unknown", ["location:listing", "page_signals_disagree"], ["editorial", "listing"])),
])
def test_listing_text_needs_the_page_to_agree(page_type: str | None, head: str,
                                              expected: tuple[str, list[str], list[str]]) -> None:
    _, result = _run(LISTING_TEXT, head=head, page_type=page_type)
    assert (result["hypothesis"], result["basis"], result["conflicts"]) == expected


def test_a_person_card_never_turns_editorial_text_into_a_listing() -> None:
    body = _item("Person", f"<div class='entry-content'><p>{LINK}</p></div>")
    _, result = _run(body, page_type="/Article")
    assert result == {"hypothesis": "articles", "basis": ["location:editorial", "page:corroborated"], "conflicts": []}
    _, result = _run(body, page_type="/Listing/Business")
    assert result["basis"] == ["location:editorial", "page_signals_disagree"]


# ---- directory-listing context: repeated Organization cards -----------------

DIRECTORY = {"hypothesis": "unknown", "basis": ["location:listing", "context:repeated_cards", "market_binding_required"],
             "conflicts": ["regional_directory", "submits"]}


@pytest.mark.parametrize("listing", [
    REPEATED,
    "<div class='x-grid'>" + "".join(_item("Organization", inner) for inner in ("{link}", "<b>Other</b>")) + "</div>",
    "<ol>" + "".join(f"<li itemprop='itemListElement' itemscope itemtype='{SCHEMA}Organization'>{inner}</li>"
                     for inner in ("{link}", "<b>Other</b>")) + "</ol>",
])
def test_repeated_business_cards_locate_the_link_and_wait_for_market_binding(listing: str) -> None:
    evidence, result = _run(listing.format(link=WRAPPED.format(link=PROP_LINK)))
    assert evidence["occurrences"][0]["item_property"] is True
    assert evidence["occurrences"][0]["card"]["repeated"] >= 2
    assert result == DIRECTORY  # a business directory is a submit or regional (classifier spec §4.3): never guessed


def test_listing_text_in_repeated_cards_is_a_directory_entry() -> None:
    cards = "<div>" + "".join(_item("Organization", f"<div class='entry-content'><p>{inner}</p></div>")
                              for inner in (LINK, "Other")) + "</div>"
    assert _run(cards)[1] == DIRECTORY


def test_a_link_that_is_not_a_declared_property_needs_a_clean_path_through_the_card() -> None:
    evidence, result = _run(REPEATED.format(link=WRAPPED.format(link=LINK)))
    assert evidence["occurrences"][0]["item_property"] is False
    assert result["basis"] == ["location:listing", "unlabelled_region_between"]


def test_a_property_of_a_nested_item_is_not_a_property_of_the_card() -> None:
    nested = _item("Organization", "<div class='x-a'>" + _item("Offer", PROP_LINK) + "</div>")
    evidence, result = _run(nested + _item("Organization", "<b>Other</b>"))
    assert evidence["occurrences"][0]["item_property"] is False
    assert result["basis"] == ["location:listing", "unlabelled_region_between"]


@pytest.mark.parametrize("place", [
    _item("PostalAddress", "<span itemprop='addressLocality'>Town</span>", " itemprop='address'"),
    "<span itemprop='address'>Street 1</span>",
    "<meta itemprop='addressCountry' content='RU'>",
    _item("PostalAddress", "<span>Street 1</span>"),
])
def test_place_markup_in_a_card_is_recorded_as_a_flag_only(place: str) -> None:
    evidence, result = _run(_item("Organization", place + PROP_LINK), page_type="/Listing/Business")
    assert evidence["occurrences"][0]["card"]["place_bound"] is True
    assert result == {"hypothesis": "unknown",
                      "basis": ["location:listing", "page:corroborated", "market_binding_required"],
                      "conflicts": ["regional_directory", "submits"]}
    assert "RU" not in json.dumps(evidence) and "Town" not in json.dumps(evidence)


def test_a_card_without_place_markup_on_a_business_listing_page_is_a_submit() -> None:
    _, result = _run(_item("Organization", PROP_LINK), page_type="/Listing/Business")
    assert result == {"hypothesis": "submits", "basis": ["location:listing", "page:corroborated"], "conflicts": []}


def test_repeated_cards_inside_editorial_text_are_a_listicle_as_before() -> None:
    listicle = f"<div class='entry-content'><h2>Top firms</h2>{REPEATED.format(link=PROP_LINK)}</div>"
    evidence, result = _run(listicle, page_type="/Article")
    assert evidence["occurrences"][0]["card"] is None
    assert result["basis"] == ["location:editorial", "unlabelled_region_between"]


def test_repeated_person_cards_are_not_a_directory() -> None:
    people = "<ul>" + "".join(f"<li>{_item('Person', inner)}</li>" for inner in (PROP_LINK, "<b>B</b>")) + "</ul>"
    assert _run(people)[1]["basis"] == ["location:profile", "uncorroborated"]


def test_a_page_signal_for_another_reading_outweighs_repeated_cards() -> None:
    _, result = _run(REPEATED.format(link=PROP_LINK), head=JSON_LD.format(kind="Article"))
    assert result == {"hypothesis": "unknown", "basis": ["location:listing", "page_signals_disagree"],
                      "conflicts": ["editorial", "listing"]}


# ---- page-wide items, other types, cost and what is recorded ---------------

@pytest.mark.parametrize("tag", ["body", "html"])
def test_a_page_wide_organization_item_is_never_a_card(tag: str) -> None:
    body = f"<div class='entry-content'><p>{LINK}</p></div>"
    item = f"itemscope itemtype={SCHEMA}Organization"
    html = (f"<!doctype html><html lang='ru' {item if tag == 'html' else ''}><head></head>"
            f"<body {item if tag == 'body' else ''}>{body}</body></html>")
    evidence = extract_link_evidence(html, PAGE, [TARGET])
    assert evidence["occurrences"][0]["card"] is None and evidence["occurrences"][0]["outer_roles"] == []
    assert categorize(evidence, page_type_source="/Article")["hypothesis"] == "articles"


@pytest.mark.parametrize("kind", ["Corporation", "Dentist", "SoftwareApplication", "Product", "ItemList"])
def test_types_outside_the_table_give_no_role(kind: str) -> None:
    evidence, result = _run(_item(kind, PROP_LINK) + _item(kind, "<b>Other</b>"))
    assert evidence["occurrences"][0]["card"] is None
    assert result["basis"] == ["location:unlocated"]


def test_no_organization_is_ever_a_regional_directory() -> None:
    for body in (REPEATED.format(link=PROP_LINK), LISTING_TEXT, _item("LocalBusiness", PROP_LINK)):
        for page_type in (None, "/Listing/Business"):
            assert _run(body, page_type=page_type)[1]["hypothesis"] in {"submits", "unknown"}


def test_the_card_record_holds_only_closed_values() -> None:
    evidence, _ = _run(REPEATED.format(link=PROP_LINK))
    card = evidence["occurrences"][0]["card"]
    assert set(card) == {"type", "repeated", "place_bound"}
    assert card["type"] == "organization" and "Firm" not in json.dumps(evidence)


def test_links_past_the_occurrence_cap_are_counted_without_being_located(monkeypatch: pytest.MonkeyPatch) -> None:
    located = []
    real = ce._location
    monkeypatch.setattr(ce, "_location", lambda *a, **k: located.append(1) or real(*a, **k))
    body = _item("Organization", "".join(f"<p>{PROP_LINK}</p>" for _ in range(ce.MAX_OCCURRENCES * 5)))
    html = f"<!doctype html><html><head></head><body>{body}</body></html>"
    result = ce._parse_worker({"document_text": html, "page_url": PAGE, "exact": [exact_key(TARGET)], "loose": []})
    assert result["matches"] == ce.MAX_OCCURRENCES * 5 and len(result["occurrences"]) == ce.MAX_OCCURRENCES
    assert len(located) == ce.MAX_OCCURRENCES
