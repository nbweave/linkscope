# -*- coding: utf-8 -*-
"""Offline tests: JSON-LD page genre versus related-entity types (evidence version 8).

Synthetic HTML only. A type nested as a property value (a publisher, an author, an employer) is
a related entity, not the page's genre; top-level nodes and what they name as mainEntity are page
level. Identity references never suppress a mainEntity, a node with mainEntityOfPage, a duplicated
@id or a reference cycle, so genuine conflicts stay. Unparsable or oversized JSON-LD is read as
before. This is a correctness fix; no retained answer changed with it.
"""

from __future__ import annotations

import json

import pytest

import tools.content_evidence as ce
from tools.content_evidence import categorize, extract_link_evidence

T = "https://client.example/"
U = "https://donor.example/blog/post"
BODY = f"<div class='entry-content'><p>Текст статьи со ссылкой <a href='{T}'>client</a> в теле.</p></div>"
CARD = f"<div class='listing'><a href='{T}'>client</a></div>"
ART = {"hypothesis": "articles", "basis": ["location:editorial", "page:corroborated"], "conflicts": []}
CONFLICT = {"hypothesis": "unknown", "basis": ["location:editorial", "page_signals_disagree"],
            "conflicts": ["editorial", "listing"]}


def _ld(*scripts: object) -> str:
    return "".join(f'<script type="application/ld+json">{s if isinstance(s, str) else json.dumps(s)}</script>'
                   for s in scripts)


def _run(head: str, body: str = BODY) -> tuple[dict, dict]:
    html = f"<!doctype html><html lang='ru'><head>{head}</head><body>{body}</body></html>"
    evidence = extract_link_evidence(html, U, [T])
    return evidence, categorize(evidence)


LB = {"@type": "LocalBusiness", "name": "Y"}
G = "@graph"


@pytest.mark.parametrize(("head", "expected"), [
    # E1-E3: related entities nested or referenced from the article
    (_ld({"@type": "NewsArticle", "publisher": LB}), ART),
    (_ld({G: [{"@type": "WebPage", "@id": "#p"}, {"@type": "Article", "@id": "#a", "publisher": {"@id": "#org"}},
              {**LB, "@id": "#org"}]}), ART),
    (_ld({"@type": "Article", "author": {"@type": "Person", "worksFor": LB}}), ART),
    # E4: two independent top-level genres stay a conflict
    (_ld({G: [{"@type": "Article", "@id": "#a"}, {**LB, "@id": "#b"}]}), CONFLICT),
    # E6: unparsable JSON is read as before
    (_ld('{"@type":"NewsArticle","publisher":{"@type":"LocalBusiness"},}'), CONFLICT),
    # E7: a separate script's top-level LocalBusiness is page level (no reference links them)
    (_ld({"@type": "Article"}, LB), CONFLICT),
])
def test_page_genre_is_separated_from_related_entities(head: str, expected: dict) -> None:
    assert _run(head)[1] == expected


def test_a_local_business_page_keeps_its_listing_reading() -> None:  # E5
    _, result = _run(_ld({**LB, "address": {"@type": "PostalAddress", "addressCountry": "RU"}}), CARD)
    assert result["basis"] == ["location:listing", "page:corroborated", "market_binding_required"]


@pytest.mark.parametrize(("head", "expected"), [
    # a duplicated @id is ambiguous: neither node is set aside
    (_ld({G: [{"@type": "Article", "publisher": {"@id": "#org"}}, {**LB, "@id": "#org"},
              {"@type": "Organization", "@id": "#org"}]}), CONFLICT),
    # a reference cycle with no independent anchor: both stay page level
    (_ld({G: [{"@type": "Article", "@id": "#a", "publisher": {"@id": "#b"}},
              {**LB, "@id": "#b", "publisher": {"@id": "#a"}}]}), CONFLICT),
    # a cycle reached from an independent anchor: the chain is related entities
    (_ld({G: [{"@type": "Article", "@id": "#a", "author": {"@id": "#p"}},
              {"@type": "Person", "@id": "#p", "worksFor": {"@id": "#lb"}},
              {**LB, "@id": "#lb", "founder": {"@id": "#p"}, "employee": {"@id": "#p"}, "author": {"@id": "#p"}}]}),
     ART),
    # a mainEntity is page level even when it is also a publisher
    (_ld({G: [{"@type": "WebPage", "mainEntity": {"@id": "#lb"}}, {"@type": "Article", "publisher": {"@id": "#lb"}},
              {**LB, "@id": "#lb"}]}), CONFLICT),
    # so is a node that declares mainEntityOfPage
    (_ld({G: [{"@type": "Article", "publisher": {"@id": "#lb"}}, {**LB, "@id": "#lb", "mainEntityOfPage": "#p"}]}),
     CONFLICT),
    # a nested mainEntity article is page level, as before
    (_ld({"@type": "WebPage", "mainEntity": {"@type": "Article", "publisher": LB}}), ART),
    # nested publisher and author chains
    (_ld({"@type": "Article", "publisher": {"@type": "Organization", "parentOrganization": LB}}), ART),
    (_ld({G: [{"@type": "Article", "author": {"@id": "#p"}}, {"@type": "Person", "@id": "#p", "worksFor": {"@id": "#l"}},
              {**LB, "@id": "#l"}]}), ART),
    # root arrays
    ([{"@type": "Article"}, LB], CONFLICT),
    ([{"@type": "Article", "publisher": {"@id": "#o"}}, {**LB, "@id": "#o"}], ART),
    # several scripts: each is scoped on its own
    (_ld({"@type": "Article"}, {"@type": "NewsArticle", "publisher": LB}), ART),
])
def test_identity_references_never_erase_a_genuine_conflict(head: object, expected: dict) -> None:
    assert _run(head if isinstance(head, str) else _ld(head))[1] == expected


def test_related_entities_are_recorded_for_audit_only() -> None:
    evidence, _ = _run(_ld({"@type": "NewsArticle", "publisher": LB}, "{broken"))
    page = evidence["page"]
    assert page["schema_types"] == ["newsarticle"] and page["schema_entity_types"] == ["localbusiness"]
    assert page["json_ld_scripts"] == 2 and page["json_ld_unparsed"] == 1


@pytest.mark.parametrize("oversized", ["depth", "nodes"])
def test_json_ld_beyond_the_bounds_is_read_as_before(oversized: str) -> None:
    if oversized == "depth":
        node: dict = LB
        for _ in range(ce._JSON_LD_LIMITS["max_depth"] + 2):
            node = {"@type": "Organization", "parentOrganization": node}
        doc = {"@type": "Article", "publisher": node}
    else:
        doc = {"@type": "Article", "publisher": LB, "about": [{"x": i} for i in range(ce._JSON_LD_LIMITS["max_nodes"])]}
    evidence, result = _run(_ld(doc))
    assert evidence["page"]["json_ld_unparsed"] == 1 and result == CONFLICT


def test_the_reading_is_deterministic_and_versioned() -> None:
    head = _ld({G: [{"@type": ["Article", "BlogPosting"], "publisher": {"@id": "#o"}}, {**LB, "@id": "#o"}]})
    first, second = _run(head)[0], _run(head)[0]
    assert first == second and first["version"] == ce.EVIDENCE_VERSION == 8
    assert first["page"]["schema_types"] == ["article", "blogposting"]


def test_a_site_publisher_on_a_website_node_is_not_the_page_genre() -> None:
    head = _ld({G: [{"@type": "WebSite", "publisher": {"@id": "#lb"}}, {"@type": "WebPage"}, {**LB, "@id": "#lb"}]})
    evidence, result = _run(head, CARD)
    assert evidence["page"]["schema_types"] == [] and evidence["page"]["schema_entity_types"] == ["localbusiness"]
    assert result["basis"] == ["location:listing", "uncorroborated"]


def test_a_parent_organization_chain_by_id_is_a_related_entity() -> None:
    head = _ld({G: [{"@type": "Article", "publisher": {"@id": "#o"}},
                    {"@type": "Organization", "@id": "#o", "parentOrganization": {"@id": "#lb"}}, {**LB, "@id": "#lb"}]})
    assert _run(head)[1] == ART


def test_a_root_with_both_a_type_and_a_graph_keeps_its_own_type() -> None:
    assert _run(_ld({**LB, G: [{"@type": "Article"}]}))[1] == CONFLICT


def _run_typed(head: str, body: str, page_type: str) -> dict:
    html = f"<!doctype html><html lang='ru'><head>{head}</head><body>{body}</body></html>"
    return categorize(extract_link_evidence(html, U, [T]), page_type_source=page_type)


@pytest.mark.parametrize("head", [
    _ld({G: [{"@type": "WebSite", "publisher": {"@id": "#lb"}}, {"@type": "WebPage"}, {**LB, "@id": "#lb"}]}),
    _ld({"@type": "Product", "offers": {"@type": "Offer", "seller": LB}}),
])
def test_a_local_business_entity_still_makes_a_listing_place_bound(head: str) -> None:
    result = _run_typed(head, CARD, "/Listing/Business")
    assert result["basis"][-1] == "market_binding_required" and result["hypothesis"] == "unknown"


@pytest.mark.parametrize(("head", "expected"), [
    # @graph given as a single object is a graph item, as JSON-LD 1.1 allows
    (_ld({"@type": "Article"}, {G: LB}), CONFLICT),
    # a repeated key is ambiguous: read as before
    ('<script type="application/ld+json">{"@type":"LocalBusiness","@type":"NewsArticle"}</script>', CONFLICT),
    # a mainEntity that points at a nested node keeps that node page level
    (_ld([{"@type": "WebPage", "mainEntity": {"@id": "#lb"}},
          {"@type": "Article", "publisher": {**LB, "@id": "#lb"}}]), CONFLICT),
    # so does a mainEntity given as a list
    (_ld({G: [{"@type": "WebPage", "mainEntity": [{"@id": "#lb"}]}, {"@type": "Article", "publisher": {"@id": "#lb"}},
              {**LB, "@id": "#lb"}]}), CONFLICT),
    # what the page is about is page level (a business home page in the usual plugin shape)
    (_ld({G: [{"@type": "WebSite", "publisher": {"@id": "#lb"}}, {"@type": "WebPage", "about": {"@id": "#lb"}},
              {**LB, "@id": "#lb"}, {"@type": "Article", "publisher": {"@id": "#lb"}}]}), CONFLICT),
    # nesting beyond the parser's recursion limit falls back
    ('<script type="application/ld+json">{"@type":"Article","publisher":{"@type":"LocalBusiness"},"x":'
     + "[" * 20000 + "]" * 20000 + "}</script>", CONFLICT),
])
def test_ambiguous_or_page_level_references_stay_conservative(head: str, expected: dict) -> None:
    assert _run(head)[1] == expected


def _nested_lists(depth: int) -> list:
    value: list = []
    for _ in range(depth):
        value = [value]
    return value


def test_the_walk_bounds_hold_at_their_edges() -> None:
    limits = ce._JSON_LD_LIMITS
    assert ce._ld_walk(_nested_lists(limits["max_depth"])) is not None
    assert ce._ld_walk(_nested_lists(limits["max_depth"] + 1)) is None
    assert ce._ld_walk(list(range(limits["max_nodes"] - 1))) is not None
    assert ce._ld_walk(list(range(limits["max_nodes"]))) is None


@pytest.mark.parametrize("node_id", [["#a"], {"x": 1}, 7, None])
def test_an_id_that_is_not_a_string_never_loses_the_page(node_id: object) -> None:
    evidence, result = _run(_ld({"@type": "Article", "@id": node_id, "publisher": LB},
                                {G: [{"@type": "WebPage", "mainEntity": {"@id": "#m"}}]}))
    assert evidence["status"] == "found" and result == ART


def test_a_profile_page_person_employed_by_a_local_business_is_a_profile() -> None:
    card = f"<div class='user-profile'><a href='{T}'>client</a></div>"
    _, result = _run(_ld({"@type": "ProfilePage", "mainEntity": {"@type": "Person", "worksFor": LB}}), card)
    assert result == {"hypothesis": "submits", "basis": ["location:profile", "page:corroborated"], "conflicts": []}


@pytest.mark.parametrize("head", [
    _ld({"@type": "NewsArticle", "publisher": LB}),
    _ld({G: [{"@type": "WebPage", "@id": "#p"}, {"@type": "Article", "@id": "#a", "publisher": {"@id": "#org"}},
             {**LB, "@id": "#org"}]}),
    _ld({"@type": "Article", "author": {"@type": "Person", "worksFor": LB}}),
    _ld({G: [{"@type": "WebPage", "mainEntity": [{"@id": "#lb"}]}, {"@type": "Article", "publisher": {"@id": "#lb"}},
             {**LB, "@id": "#lb"}]}),
    _ld({"@type": "Article"}, {G: LB}),
    _ld({"@type": "Article", "@id": ["#a"], "publisher": LB}),
])
def test_valid_json_ld_is_scoped_not_fallen_back(head: str) -> None:
    """The safety net must stay unused on valid input, so a future bug cannot hide behind it."""
    assert _run(head)[0]["page"]["json_ld_unparsed"] == 0


def test_a_main_entity_chain_is_page_level_at_any_depth() -> None:
    head = _ld({"@type": "WebPage", "mainEntity": {"@type": "WebPage", "mainEntity": {**LB}}}, {"@type": "Article"})
    assert _run(head)[1] == CONFLICT
