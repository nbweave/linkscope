# -*- coding: utf-8 -*-
"""Independent falsifier for contract classify-page-evidence v1 (written before any code).

Source: docs/agent-runs/REVIEW-SIX-CASES-20261001/classify-page-evidence-contract.md
(commit 03f0d04). Every test is derived from that text alone. Until the
implementation exists the tests that assert the new behaviour fail (TypeError for
the unexpected keyword); tests of unchanged behaviour may pass.
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import random
from pathlib import Path

import pytest

from linkscope.modules import classify as classifier
from linkscope.modules import classify_rules as rules
from linkscope.modules.classify import classify, classify_donors, classify_raw
from linkscope.modules.classify_rules import CATEGORY_PRIORITY
from tests.test_classify import VALIDATOR, _donor

ROOT = Path(__file__).resolve().parents[1]
RUN = {"run_id": "falsifier", "produced_at": "2026-10-02T00:00:00Z"}
TAXONOMIES = ("b501", "tza")
SCOPES = ("whole", "partial")
PAGE_CATEGORIES = ("crowd", "articles", "submits")
SUBJECT = "client.example"
EV = ["location:comment", "page_read:first_8MiB", "page_row:r101", "page_node:occ0001:0"]

# Hard-coded from the files at 03f0d04 (the contract commit): the contract says none of
# these change. RULES is pinned by sha256 of repr(RULES); counts from test_classify.py.
RULES_REPR_SHA256 = "b8c7eb6c60f5d309583869cddc50ac79d2ee39abc2d58027e38f13182ff54701"
RULE_COUNTS = {None: 27, "b501": 22, "tza": 24}
RULES_VERSION_0 = "0.1.4"  # The separately reviewed deterministic rules revision.
SCHEMA_VERSION_0 = "1.0.0"
SCHEMA_FILE_SHA256 = "7bfca49f710402da7ee0a3da60a03640e892d34897afca0832091a5bc8ea513c"
IMPORTLINTER_SHA256 = "4555ef7ffd48a4dc7948542775373eb245396545df04449e6be1e9f86b1c5eb1"
IMPORTLINTER_BASE_BYTES = 1362
IMPORTLINTER_PAGEREADS_SHA256 = "e29c897803f86de8fda48f183876887b2a17b1632152687ef73e490a4b1cd977"

# Section 3 / invariant 4: never touched by page evidence, whatever the scope.
FIXED_ROW_FIELDS = (
    "subject_domain", "donor_domain", "is_spam", "placement", "is_sitewide", "pbn_score",
    "method", "rules_version", "model_version",
)
FIXED_TOP_FIELDS = ("schema_version", "run_id", "produced_at")


def _item(category: str, scope: str, evidence: object = EV) -> dict:
    return {"category": category, "scope": scope, "evidence": list(evidence)}  # type: ignore[call-overload]


def _dumps(document: object) -> str:
    return json.dumps(document)  # key order kept on purpose


def _call(case: dict, taxonomy: str, **extra: object) -> dict:
    return classify(case["source"], taxonomy=taxonomy, **RUN, **case.get("kwargs", {}), **extra)


def _base(case: dict, taxonomy: str) -> dict:
    return classify(case["source"], taxonomy=taxonomy, **RUN, **case.get("kwargs", {}))


def _keys(document: dict) -> list[tuple[str, str]]:
    return [(row["subject_domain"], row["donor_domain"]) for row in document["donors"]]


def _row(document: dict, donor: str) -> dict:
    return next(row for row in document["donors"] if row["donor_domain"] == donor)


def _list_case(donors: list[dict], **kwargs: object) -> dict:
    return {"source": donors, "kwargs": {"subject_domain": SUBJECT, **kwargs}}


# --- fixtures: inputs of the existing tests, plus the cctld / homepage / sitewide shapes -----


def _pbn_donor(**extra: object) -> dict:
    return _donor(url_from="https://net.example/", root_name_source="net.example",
                  domain_rating_source=66, traffic_domain=0, shared_ip_cclass_cluster=1,
                  whois_registrant_cluster=1, **extra)


LINKEDIN = _donor(url_from="https://www.linkedin.com/in/a", root_name_source="linkedin.com")
PLAIN = _donor()
CCTLD = _donor(url_from="https://spb-firms.example.ru/company/123", root_name_source="example.ru")
YELL = _donor(url_from="https://www.yell.com/biz/1", root_name_source="yell.com")
PINTEREST = _donor(url_from="https://www.pinterest.com/pin/1", root_name_source="pinterest.com")
FORUM = _donor(url_from="https://forum.example/viewtopic.php?t=1", root_name_source="forum.example",
               is_content=False, powered_by=["Discourse"])
MIRROR = _donor(url_from="https://mirror.xyz/x", root_name_source="mirror.xyz")
ARTICLE = _donor(url_from="https://news.example/blog/post", root_name_source="news.example",
                 is_content=True, page_type_source="/Article/How_to")
LOST = [
    _donor(url_from="https://lost.example/a", root_name_source="lost.example", is_lost=True),
    _donor(url_from="https://lost.example/b", root_name_source="lost.example",
           is_redirect_lost=True),
]
SITEWIDE_ROWS = [
    _donor(url_from=f"https://wide.example/p{n}", root_name_source="wide.example")
    for n in range(3)
]
RAW = {
    "run_id": "raw-run",
    "client": {"domain": SUBJECT, "donors": [LINKEDIN, PLAIN]},
    "competitors": [{"domain": "rival.example", "donors": [YELL, FORUM, *LOST]}],
}


def _fixtures() -> dict[str, dict]:
    return {
        "linkedin": _list_case([LINKEDIN]),
        "plain_other": _list_case([PLAIN]),
        "forum_crowd": _list_case([FORUM]),
        "mirror": _list_case([MIRROR]),
        "pinterest": _list_case([PINTEREST]),
        "article": _list_case([ARTICLE]),
        "pbn_auto": _list_case([_pbn_donor()]),
        "pbn_homepage_spam": _list_case([_pbn_donor(is_spam=True)]),
        "pbn_review": _list_case([classifier_pbn_review(1)]),
        "yell_gb": _list_case([YELL], project_target_market="GB"),
        "yell_no_market": _list_case([YELL]),
        "cctld_ru": _list_case([CCTLD], project_target_market="RU"),
        "cctld_no_market": _list_case([CCTLD]),
        "missing_spam": _list_case([_donor(url_from="https://plain.example/about",
                                           root_name_source="plain.example", is_spam=None)]),
        "sitewide": _list_case(SITEWIDE_ROWS),
        "lost_rows": _list_case([LINKEDIN, *LOST]),
        "mixed_lost_live": _list_case([
            _donor(url_from="https://half.example/a", root_name_source="half.example",
                   is_lost=True),
            _donor(url_from="https://half.example/b", root_name_source="half.example"),
        ]),
        "free_platform": _list_case([_donor(url_from="https://someone.blogspot.com/2020/post",
                                            root_name_source="blogspot.com")]),
        "many_donors": _list_case([LINKEDIN, PLAIN, FORUM, MIRROR, _pbn_donor(), YELL, CCTLD],
                                  project_target_market="RU"),
        "empty": _list_case([]),
        "raw_two_subjects": {"source": RAW, "kwargs": {"project_target_market": "GB"}},
    }


def classifier_pbn_review(index: int) -> dict:
    return _donor(url_from=f"https://grey{index}.example/blog/x",
                  root_name_source=f"grey{index}.example", is_content=True,
                  page_type_source="/Article/X", domain_rating_source=55, traffic_domain=0,
                  shared_ip_cclass_cluster=1)


FIXTURES = _fixtures()


def _differential_rows() -> list[dict]:
    # Same generator, seed and fields as tools/verify_complexity_modularization.py.
    rng = random.Random(91317)
    hosts = ["medium.com", "reddit.com", "notion.site", "pinterest.com", "mirror.xyz",
             "a.eth.limo", "yell.com", "unknown.example"]
    paths = ["/profile/p", "/blog/x", "/forum/x", "/questions/x", "/company/x", "/x#comment-3"]
    rows = []
    for _ in range(160):
        host = rng.choice(hosts)
        rows.append({
            "url_from": "https://" + host + rng.choice(paths),
            "root_name_source": host, "is_spam": rng.choice([None, False, True]),
            "is_content": rng.choice([None, False, True]),
            "page_category_source": rng.choice([None, "/Forums", "/Directories"]),
        })
    return rows


DIFFERENTIAL = _differential_rows()


# --- section 6, bullet 1 / invariant 1: None and {} are byte-equal to no argument ------------


@pytest.mark.parametrize("taxonomy", TAXONOMIES)
@pytest.mark.parametrize("name", sorted(FIXTURES))
@pytest.mark.parametrize("empty", [None, {}], ids=["none", "empty_mapping"])
def test_none_and_empty_mapping_are_byte_equal_on_every_fixture(
    name: str, taxonomy: str, empty: object,
) -> None:
    case = FIXTURES[name]
    assert _dumps(_call(case, taxonomy, page_evidence=empty)) == _dumps(_base(case, taxonomy))


@pytest.mark.parametrize("taxonomy", TAXONOMIES)
def test_none_and_empty_mapping_are_byte_equal_on_the_160_row_differential(
    taxonomy: str,
) -> None:
    assert len(DIFFERENTIAL) == 160
    for row in DIFFERENTIAL:
        kwargs = {"subject_domain": SUBJECT, "taxonomy": taxonomy, **RUN}
        base = _dumps(classify([row], **kwargs))
        assert _dumps(classify([row], page_evidence=None, **kwargs)) == base
        assert _dumps(classify([row], page_evidence={}, **kwargs)) == base


# --- section 6, bullet 2: whole items enter the aggregation ---------------------------------


@pytest.mark.parametrize("taxonomy", TAXONOMIES)
def test_whole_crowd_on_a_submits_donor_makes_crowd_primary(taxonomy: str) -> None:
    case = FIXTURES["linkedin"]
    base_row = _row(_base(case, taxonomy), "linkedin.com")
    assert base_row["primary_category"] == "submits"
    evidence = ["location:comment", "page_row:r101"]
    document = _call(case, taxonomy, page_evidence={
        (SUBJECT, "linkedin.com"): [_item("crowd", "whole", evidence)]})
    row = _row(document, "linkedin.com")
    assert row["primary_category"] == "crowd"
    assert row["all_categories"] == ["crowd", "submits"]
    assert row["confidence"] == 0.6
    assert row["needs_human_review"] is True
    # The page hit has the top priority and the new tokens come first, in the item's order.
    assert row["evidence"][:3] == ["page_evidence:whole", *evidence]
    assert "host:linkedin.com" in row["evidence"]
    VALIDATOR.validate(document)


@pytest.mark.parametrize("category", PAGE_CATEGORIES)
def test_whole_item_on_an_other_donor_takes_the_primary_at_0_6_with_review(
    category: str,
) -> None:
    case = FIXTURES["plain_other"]
    assert _row(_base(case, "b501"), "unknown-donor.example")["primary_category"] == "other"
    document = _call(case, "b501", page_evidence={
        (SUBJECT, "unknown-donor.example"): [_item(category, "whole")]})
    row = _row(document, "unknown-donor.example")
    assert row["primary_category"] == category
    assert row["all_categories"] == [category]
    assert row["confidence"] == 0.6
    assert row["needs_human_review"] is True
    assert row["evidence"][:1] == ["page_evidence:whole"]
    assert not any(token.startswith("other_reason:") for token in row["evidence"])
    VALIDATOR.validate(document)


@pytest.mark.parametrize(("name", "donor", "market", "taxonomy", "primary"), [
    ("pbn_auto", "net.example", None, "b501", "pbn"),
    ("pbn_auto", "net.example", None, "tza", "pbn"),
    ("pinterest", "pinterest.com", None, "b501", "web3"),
    ("mirror", "mirror.xyz", None, "tza", "web3"),
    ("yell_gb", "yell.com", "GB", "b501", "regional_directory"),
])
def test_whole_crowd_does_not_outrank_pbn_web3_or_regional(
    name: str, donor: str, market: str | None, taxonomy: str, primary: str,
) -> None:
    case = FIXTURES[name]
    base_row = _row(_base(case, taxonomy), donor)
    assert base_row["primary_category"] == primary
    document = _call(case, taxonomy, page_evidence={(SUBJECT, donor): [_item("crowd", "whole")]})
    row = _row(document, donor)
    assert row["primary_category"] == primary
    assert row["confidence"] == base_row["confidence"]
    assert row["needs_human_review"] == base_row["needs_human_review"]
    expected = [name_ for name_ in CATEGORY_PRIORITY
                if name_ in {*base_row["all_categories"], "crowd"} and name_ != "other"]
    assert row["all_categories"] == expected
    assert row["all_categories"][0] == primary and "crowd" in row["all_categories"]
    assert "page_evidence:whole" in row["evidence"]
    VALIDATOR.validate(document)


# --- section 6, bullet 3: the regional ccTLD case --------------------------------------------


def test_a_whole_crowd_item_stops_regional_cctld() -> None:
    # test_classify_rules_0_1_3: a listing on example.ru with market RU is regional via cctld.
    case = FIXTURES["cctld_ru"]
    base_row = _row(_base(case, "b501"), "example.ru")
    assert base_row["primary_category"] == "regional_directory"
    assert {"cctld:ru", "market:RU"} <= set(base_row["evidence"])
    document = _call(case, "b501", page_evidence={
        (SUBJECT, "example.ru"): [_item("crowd", "whole", ["location:comment"])]})
    row = _row(document, "example.ru")
    assert row["primary_category"] == "crowd"
    assert "regional_directory" not in row["all_categories"]
    assert "cctld:ru" not in row["evidence"]
    assert "page_evidence:whole" in row["evidence"]
    assert row["all_categories"] == ["crowd", "submits"]
    VALIDATOR.validate(document)


def test_a_whole_articles_item_also_stops_regional_cctld() -> None:
    # bind_regional_to_market returns early for any category beyond submits and other.
    document = _call(FIXTURES["cctld_ru"], "b501", page_evidence={
        (SUBJECT, "example.ru"): [_item("articles", "whole")]})
    row = _row(document, "example.ru")
    assert row["primary_category"] == "articles"
    assert "cctld:ru" not in row["evidence"]


def test_a_whole_submits_item_does_not_stop_regional_cctld() -> None:
    document = _call(FIXTURES["cctld_ru"], "b501", page_evidence={
        (SUBJECT, "example.ru"): [_item("submits", "whole")]})
    row = _row(document, "example.ru")
    assert row["primary_category"] == "regional_directory"
    assert "cctld:ru" in row["evidence"]


def test_a_partial_crowd_item_keeps_regional_cctld_and_is_appended() -> None:
    case = FIXTURES["cctld_ru"]
    base_row = _row(_base(case, "b501"), "example.ru")
    row = _row(_call(case, "b501", page_evidence={
        (SUBJECT, "example.ru"): [_item("crowd", "partial", ["location:comment"])]}), "example.ru")
    assert row["primary_category"] == "regional_directory"
    assert row["all_categories"] == [*base_row["all_categories"], "crowd"]
    assert "cctld:ru" in row["evidence"]
    for field in ("subcategory", "confidence", "needs_human_review"):
        assert row[field] == base_row[field]


# --- section 6, bullet 4: partial items ------------------------------------------------------


@pytest.mark.parametrize("name", ["linkedin", "plain_other", "pbn_auto", "yell_gb", "pinterest"])
@pytest.mark.parametrize("category", PAGE_CATEGORIES)
def test_a_partial_item_never_changes_the_decision_and_is_appended(
    name: str, category: str,
) -> None:
    case = FIXTURES[name]
    base_doc = _base(case, "b501")
    key = _keys(base_doc)[0]
    base_row = base_doc["donors"][0]
    item = _item(category, "partial", ["location:comment", "page_read:first_8MiB"])
    document = _call(case, "b501", page_evidence={key: [item]})
    row = document["donors"][0]
    for field in ("primary_category", "subcategory", "confidence", "needs_human_review"):
        assert row[field] == base_row[field], field
    expected = list(base_row["all_categories"])
    if category not in expected:
        expected.append(category)
    assert row["all_categories"] == expected
    assert row["all_categories"][0] == row["primary_category"]
    assert row["evidence"] == list(dict.fromkeys([
        *base_row["evidence"], f"page_evidence:partial:{category}", *item["evidence"]]))
    assert document["diagnostics"] == base_doc["diagnostics"]
    VALIDATOR.validate(document)


def test_other_primary_with_a_partial_crowd_item_is_other_then_crowd() -> None:
    document = _call(FIXTURES["plain_other"], "b501", page_evidence={
        (SUBJECT, "unknown-donor.example"): [_item("crowd", "partial")]})
    row = _row(document, "unknown-donor.example")
    assert row["all_categories"] == ["other", "crowd"]
    assert row["primary_category"] == "other"
    assert row["confidence"] == 0.0 and row["needs_human_review"] is False
    assert "page_evidence:partial:crowd" in row["evidence"]


def test_several_partial_categories_follow_the_priority_among_themselves() -> None:
    items = [_item("submits", "partial", ["a"]), _item("articles", "partial", ["b"]),
             _item("crowd", "partial", ["c"])]
    row = _row(_call(FIXTURES["plain_other"], "b501", page_evidence={
        (SUBJECT, "unknown-donor.example"): items}), "unknown-donor.example")
    assert row["all_categories"] == ["other", "crowd", "articles", "submits"]
    for category in PAGE_CATEGORIES:
        assert f"page_evidence:partial:{category}" in row["evidence"]
    assert len(row["evidence"]) == len(set(row["evidence"]))


def test_partial_categories_go_after_the_existing_ones_not_by_priority() -> None:
    # A submits primary keeps its place even though crowd and articles outrank it.
    row = _row(_call(FIXTURES["linkedin"], "b501", page_evidence={
        (SUBJECT, "linkedin.com"): [_item("articles", "partial"), _item("crowd", "partial")]}),
        "linkedin.com")
    assert row["primary_category"] == "submits"
    assert row["all_categories"] == ["submits", "crowd", "articles"]


def test_partial_evidence_is_deduplicated_against_the_existing_evidence_in_order() -> None:
    row = _row(_call(FIXTURES["linkedin"], "b501", page_evidence={
        (SUBJECT, "linkedin.com"): [_item("crowd", "partial",
                                         ["host:linkedin.com", "x", "x", "host:linkedin.com"])]}),
        "linkedin.com")
    assert row["evidence"] == ["host:linkedin.com", "page_evidence:partial:crowd", "x"]


def test_whole_and_partial_items_on_one_donor() -> None:
    row = _row(_call(FIXTURES["plain_other"], "b501", page_evidence={
        (SUBJECT, "unknown-donor.example"): [_item("articles", "partial", ["p"]),
                                             _item("crowd", "whole", ["w"])]}),
        "unknown-donor.example")
    assert row["primary_category"] == "crowd"
    assert row["all_categories"] == ["crowd", "articles"]
    assert row["confidence"] == 0.6 and row["needs_human_review"] is True
    assert {"page_evidence:whole", "w", "page_evidence:partial:articles", "p"} <= set(
        row["evidence"])


# --- section 6, bullet 5: order independence and duplicate evidence --------------------------


def _shuffled_variants(items: list[dict]) -> list[list[dict]]:
    flipped = [dict(reversed(list(item.items()))) for item in items]
    return [items, list(reversed(items)), flipped, list(reversed(flipped)), tuple(items)]


def test_two_items_of_one_category_in_either_order_give_equal_output() -> None:
    first = _item("crowd", "whole", ["location:comment", "page_row:r1"])
    second = _item("crowd", "whole", ["page_row:r2", "location:comment"])
    key = (SUBJECT, "linkedin.com")
    outputs = {_dumps(_call(FIXTURES["linkedin"], "b501", page_evidence={key: variant}))
               for variant in _shuffled_variants([first, second])}
    assert len(outputs) == 1


def test_duplicate_evidence_across_whole_items_is_deduplicated() -> None:
    a = _item("crowd", "whole", ["location:comment", "page_row:r1"])
    b = _item("crowd", "whole", ["page_row:r1", "location:comment", "page_node:n"])
    row = _row(_call(FIXTURES["linkedin"], "b501", page_evidence={
        (SUBJECT, "linkedin.com"): [a, b]}), "linkedin.com")
    assert len(row["evidence"]) == len(set(row["evidence"]))
    assert {"page_evidence:whole", "location:comment", "page_row:r1", "page_node:n"} <= set(
        row["evidence"])


def test_the_result_is_independent_of_mapping_key_order_and_deterministic() -> None:
    case = FIXTURES["many_donors"]
    keys = _keys(_base(case, "b501"))
    items = {key: [_item("crowd", "whole", [f"r:{key[1]}"]), _item("articles", "partial"),
                   _item("submits", "whole")] for key in keys}
    forward = dict(items)
    backward = dict(reversed(list(items.items())))
    reshuffled = {key: list(reversed(value)) for key, value in backward.items()}
    runs = [_dumps(_call(case, "b501", page_evidence=value))
            for value in (forward, backward, reshuffled, forward)]
    assert len(set(runs)) == 1
    assert runs[0] != _dumps(_base(case, "b501"))


@pytest.mark.parametrize("scope", SCOPES)
def test_item_order_independence_with_three_categories(scope: str) -> None:
    items = [_item(c, scope, [f"e-{c}", "shared"]) for c in PAGE_CATEGORIES]
    key = (SUBJECT, "unknown-donor.example")
    outputs = {_dumps(_call(FIXTURES["plain_other"], "tza", page_evidence={key: variant}))
               for variant in _shuffled_variants(items)}
    assert len(outputs) == 1


# --- section 6, bullet 6 / section 2: every refusal ------------------------------------------

GOOD_KEY = (SUBJECT, "linkedin.com")
GOOD_ITEM = _item("crowd", "whole")
REFUSAL_CASE = _list_case([LINKEDIN, PLAIN, *LOST])


def _without(item: dict, name: str) -> dict:
    return {key: value for key, value in item.items() if key != name}


REFUSALS = [
    # not a Mapping (falsy non-mappings included)
    pytest.param([(GOOD_KEY, [GOOD_ITEM])], id="not_mapping_list_of_pairs"),
    pytest.param([], id="not_mapping_empty_list"),
    pytest.param("", id="not_mapping_empty_string"),
    pytest.param("page_evidence", id="not_mapping_string"),
    pytest.param(5, id="not_mapping_int"),
    pytest.param(False, id="not_mapping_false"),
    pytest.param(((GOOD_KEY, (GOOD_ITEM,)),), id="not_mapping_tuple"),
    # key is not a 2-tuple of non-empty strings
    pytest.param({"client.example": [GOOD_ITEM]}, id="key_is_a_string"),
    pytest.param({(SUBJECT,): [GOOD_ITEM]}, id="key_one_element"),
    pytest.param({(SUBJECT, "linkedin.com", "x"): [GOOD_ITEM]}, id="key_three_elements"),
    pytest.param({(): [GOOD_ITEM]}, id="key_empty_tuple"),
    pytest.param({("", "linkedin.com"): [GOOD_ITEM]}, id="key_empty_subject"),
    pytest.param({(SUBJECT, ""): [GOOD_ITEM]}, id="key_empty_donor"),
    pytest.param({(1, "linkedin.com"): [GOOD_ITEM]}, id="key_int_subject"),
    pytest.param({(SUBJECT, None): [GOOD_ITEM]}, id="key_none_donor"),
    pytest.param({(SUBJECT, b"linkedin.com"): [GOOD_ITEM]}, id="key_bytes_donor"),
    pytest.param({None: [GOOD_ITEM]}, id="key_none"),
    # value is not a non-empty list or tuple
    pytest.param({GOOD_KEY: []}, id="value_empty_list"),
    pytest.param({GOOD_KEY: ()}, id="value_empty_tuple"),
    pytest.param({GOOD_KEY: "crowd"}, id="value_string"),
    pytest.param({GOOD_KEY: GOOD_ITEM}, id="value_a_bare_item"),
    pytest.param({GOOD_KEY: {GOOD_KEY: GOOD_ITEM}}, id="value_dict"),
    pytest.param({GOOD_KEY: None}, id="value_none"),
    pytest.param({GOOD_KEY: iter([GOOD_ITEM])}, id="value_iterator"),
    pytest.param({GOOD_KEY: 7}, id="value_int"),
    # item is not a Mapping, or has a missing or extra key
    pytest.param({GOOD_KEY: ["crowd"]}, id="item_string"),
    pytest.param({GOOD_KEY: [None]}, id="item_none"),
    pytest.param({GOOD_KEY: [("crowd", "whole", EV)]}, id="item_tuple"),
    pytest.param({GOOD_KEY: [GOOD_ITEM, "crowd"]}, id="item_second_is_a_string"),
    pytest.param({GOOD_KEY: [_without(GOOD_ITEM, "category")]}, id="item_missing_category"),
    pytest.param({GOOD_KEY: [_without(GOOD_ITEM, "scope")]}, id="item_missing_scope"),
    pytest.param({GOOD_KEY: [_without(GOOD_ITEM, "evidence")]}, id="item_missing_evidence"),
    pytest.param({GOOD_KEY: [{**GOOD_ITEM, "extra": 1}]}, id="item_extra_key"),
    pytest.param({GOOD_KEY: [{**GOOD_ITEM, "confidence": 0.9}]}, id="item_extra_confidence"),
    pytest.param({GOOD_KEY: [{}]}, id="item_empty_mapping"),
    # category / scope outside the sets
    *[pytest.param({GOOD_KEY: [_item(value, "whole")]}, id=f"category_{value!r}")
      for value in ("pbn", "web3", "regional_directory", "other", "Crowd", "", "forum")],
    pytest.param({GOOD_KEY: [{**GOOD_ITEM, "category": None}]}, id="category_none"),
    pytest.param({GOOD_KEY: [{**GOOD_ITEM, "category": 5}]}, id="category_int"),
    pytest.param({GOOD_KEY: [{**GOOD_ITEM, "category": ["crowd"]}]}, id="category_list"),
    *[pytest.param({GOOD_KEY: [_item("crowd", value)]}, id=f"scope_{value!r}")
      for value in ("Whole", "full", "", "both", "partially")],
    pytest.param({GOOD_KEY: [{**GOOD_ITEM, "scope": None}]}, id="scope_none"),
    pytest.param({GOOD_KEY: [{**GOOD_ITEM, "scope": True}]}, id="scope_bool"),
    # evidence empty, not a sequence, or holding something other than a non-empty string
    pytest.param({GOOD_KEY: [_item("crowd", "whole", [])]}, id="evidence_empty_list"),
    pytest.param({GOOD_KEY: [{**GOOD_ITEM, "evidence": ()}]}, id="evidence_empty_tuple"),
    pytest.param({GOOD_KEY: [{**GOOD_ITEM, "evidence": None}]}, id="evidence_none"),
    pytest.param({GOOD_KEY: [{**GOOD_ITEM, "evidence": 5}]}, id="evidence_int"),
    pytest.param({GOOD_KEY: [_item("crowd", "whole", [""])]}, id="evidence_empty_string_only"),
    pytest.param({GOOD_KEY: [_item("crowd", "whole", ["ok", ""])]}, id="evidence_empty_string"),
    pytest.param({GOOD_KEY: [{**GOOD_ITEM, "evidence": [1]}]}, id="evidence_int_element"),
    pytest.param({GOOD_KEY: [{**GOOD_ITEM, "evidence": ["ok", None]}]}, id="evidence_none_element"),
    pytest.param({GOOD_KEY: [{**GOOD_ITEM, "evidence": [b"ok"]}]}, id="evidence_bytes_element"),
    pytest.param({GOOD_KEY: [{**GOOD_ITEM, "evidence": [["ok"]]}]}, id="evidence_nested_list"),
    pytest.param({GOOD_KEY: [GOOD_ITEM, _item("articles", "partial", [""])]},
                 id="evidence_bad_in_second_item"),
    # a key that names no donor this call builds
    pytest.param({(SUBJECT, "nothere.example"): [GOOD_ITEM]}, id="unknown_donor"),
    pytest.param({(SUBJECT, "www.linkedin.com"): [GOOD_ITEM]}, id="donor_id_not_the_classifiers"),
    pytest.param({("other.example", "linkedin.com"): [GOOD_ITEM]}, id="subject_outside_source"),
    pytest.param({("other.example", "nothere.example"): [GOOD_ITEM]}, id="unknown_subject_and_donor"),
    pytest.param({(SUBJECT, "lost.example"): [GOOD_ITEM]}, id="lost_row_donor"),
    pytest.param({(SUBJECT, "lost.example"): [_item("crowd", "partial")]},
                 id="lost_row_donor_partial"),
    # all-or-nothing: one good key does not rescue a bad one
    pytest.param({GOOD_KEY: [GOOD_ITEM], (SUBJECT, "lost.example"): [GOOD_ITEM]},
                 id="good_key_then_lost_donor"),
    pytest.param({(SUBJECT, "lost.example"): [GOOD_ITEM], GOOD_KEY: [GOOD_ITEM]},
                 id="lost_donor_then_good_key"),
    pytest.param({GOOD_KEY: [GOOD_ITEM], (SUBJECT, "unknown-donor.example"): [{}]},
                 id="good_key_then_bad_item"),
]


@pytest.mark.parametrize("page_evidence", REFUSALS)
def test_every_refusal_of_section_2_raises_value_error(page_evidence: object) -> None:
    with pytest.raises(ValueError):
        _call(REFUSAL_CASE, "b501", page_evidence=page_evidence)


def test_the_lost_row_donor_is_not_built_without_page_evidence() -> None:
    # The refusal tests above only mean something if the lost donor really is absent.
    document = _base(REFUSAL_CASE, "b501")
    assert "lost.example" not in {row["donor_domain"] for row in document["donors"]}
    assert "linkedin.com" in {row["donor_domain"] for row in document["donors"]}


@pytest.mark.parametrize("lost_rows", [
    [{"is_lost": True}, {"is_lost": True}],
    [{"is_redirect_lost": True}, {"is_redirect_lost": True}],
    [{"is_lost": True}, {"is_redirect_lost": True}],
], ids=["is_lost", "is_redirect_lost", "mixed"])
def test_a_donor_whose_every_row_is_lost_is_refused_for_every_loss_flag(
    lost_rows: list[dict],
) -> None:
    rows = [_donor(url_from=f"https://gone.example/{n}", root_name_source="gone.example", **flags)
            for n, flags in enumerate(lost_rows)]
    case = _list_case([LINKEDIN, *rows])
    with pytest.raises(ValueError):
        _call(case, "tza", page_evidence={(SUBJECT, "gone.example"): [GOOD_ITEM]})


def test_a_donor_with_one_lost_and_one_live_row_is_accepted() -> None:
    case = FIXTURES["mixed_lost_live"]
    document = _call(case, "b501", page_evidence={
        (SUBJECT, "half.example"): [_item("crowd", "whole")]})
    assert _row(document, "half.example")["primary_category"] == "crowd"


def test_the_refusal_is_per_subject_in_a_raw_document() -> None:
    case = FIXTURES["raw_two_subjects"]
    assert ("rival.example", "yell.com") in _keys(_base(case, "b501"))
    with pytest.raises(ValueError):
        _call(case, "b501", page_evidence={(SUBJECT, "yell.com"): [GOOD_ITEM]})  # rival's donor
    with pytest.raises(ValueError):
        _call(case, "b501", page_evidence={("rival.example", "lost.example"): [GOOD_ITEM]})
    document = _call(case, "b501", page_evidence={("rival.example", "yell.com"): [GOOD_ITEM]})
    rival = [row for row in document["donors"] if row["subject_domain"] == "rival.example"]
    assert "page_evidence:whole" in _row({"donors": rival}, "yell.com")["evidence"]
    client = [row for row in document["donors"] if row["subject_domain"] == SUBJECT]
    assert all("page_evidence:whole" not in row["evidence"] for row in client)


def test_a_tuple_of_items_is_accepted_like_a_list() -> None:
    as_list = _call(REFUSAL_CASE, "b501", page_evidence={GOOD_KEY: [GOOD_ITEM]})
    as_tuple = _call(REFUSAL_CASE, "b501", page_evidence={GOOD_KEY: (GOOD_ITEM,)})
    assert _dumps(as_list) == _dumps(as_tuple)
    assert _dumps(as_list) != _dumps(_base(REFUSAL_CASE, "b501"))


# --- section 6, bullet 7 / invariants 2-8: matrix over every fixture ------------------------


def _expected_changes(base_row: dict, row: dict) -> bool:
    return _dumps(base_row) != _dumps(row)


@pytest.mark.parametrize("taxonomy", TAXONOMIES)
@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_invariants_hold_for_every_scope_category_and_donor(name: str, taxonomy: str) -> None:
    case = FIXTURES[name]
    base = _base(case, taxonomy)
    keys = _keys(base)
    for index, key in enumerate(keys):
        for scope in SCOPES:
            for category in PAGE_CATEGORIES:
                document = _call(case, taxonomy, page_evidence={
                    key: [_item(category, scope, [f"page_row:{index}"])]})
                label = (name, taxonomy, key, scope, category)
                # 2: same donors, same order, same keys in the same order
                assert _keys(document) == keys, label
                assert [list(r) for r in document["donors"]] == [list(r) for r in base["donors"]]
                assert list(document) == list(base), label
                # 3: the unchanged schema
                VALIDATOR.validate(document)
                # 4: fixed fields, whatever the scope
                for field in FIXED_TOP_FIELDS:
                    assert document[field] == base[field], label
                for row, base_row in zip(document["donors"], base["donors"], strict=True):
                    for field in FIXED_ROW_FIELDS:
                        assert row[field] == base_row[field], (label, field)
                    # 5: a donor without items is byte-equal
                    if (row["subject_domain"], row["donor_domain"]) != key:
                        assert _dumps(row) == _dumps(base_row), label
                        continue
                    # amended contract (c955bbb review, mini-PBN): on a donor the b501 mini-PBN rule parks, an
                    # articles item is dropped as article URL hits are, leaving only its trace in the evidence
                    if category == "articles" and base_row.get("subcategory") == "mini_pbn":
                        assert {k: v for k, v in row.items() if k != "evidence"} == {
                            k: v for k, v in base_row.items() if k != "evidence"}, label
                        assert row["evidence"] == [*base_row["evidence"],
                                                   "page_evidence:suppressed:articles:mini_pbn_b501"], label
                        continue
                    # 6: unique, primary first
                    assert len(row["all_categories"]) == len(set(row["all_categories"])), label
                    assert row["all_categories"][0] == row["primary_category"], label
                    # 8: any change carries a page_evidence: token
                    if _expected_changes(base_row, row):
                        assert any(t.startswith("page_evidence:") for t in row["evidence"]), label
                    # a supplied item always leaves a trace in the donor's evidence
                    assert any(t.startswith("page_evidence:") for t in row["evidence"]), label
                    if scope == "partial":
                        for field in ("primary_category", "subcategory", "confidence",
                                      "needs_human_review"):
                            assert row[field] == base_row[field], (label, field)
                        assert row["all_categories"][: len(base_row["all_categories"])] == (
                            base_row["all_categories"]), label
                        assert set(row["all_categories"]) == {
                            *base_row["all_categories"], category}, label
                        assert document["diagnostics"] == base["diagnostics"], label
                    else:
                        _check_whole(base_row, row, category, label)
                # 7: deterministic
                again = _call(case, taxonomy, page_evidence={
                    key: [_item(category, scope, [f"page_row:{index}"])]})
                assert _dumps(again) == _dumps(document), label


def _check_whole(base_row: dict, row: dict, category: str, label: object) -> None:
    present = {*base_row["all_categories"], category} - {"other"}
    expected_primary = min(present, key=CATEGORY_PRIORITY.index)
    regional_cctld = any(t.startswith("cctld:") for t in base_row["evidence"])
    if not regional_cctld:
        assert row["primary_category"] == expected_primary, label
        assert present <= set(row["all_categories"]), label
        ordered = [c for c in CATEGORY_PRIORITY if c in row["all_categories"]]
        assert row["all_categories"] == ordered, label
    if category not in base_row["all_categories"] and row["primary_category"] == category:
        assert row["confidence"] == 0.6, label
        assert row["needs_human_review"] is True, label
    if row["primary_category"] == base_row["primary_category"] and base_row[
            "primary_category"] != "other" and category != row["primary_category"]:
        assert row["confidence"] == base_row["confidence"], label
        assert row["needs_human_review"] == base_row["needs_human_review"], label
    assert "page_evidence:whole" in row["evidence"], label


@pytest.mark.parametrize("taxonomy", TAXONOMIES)
def test_differential_rows_with_page_evidence_validate_and_keep_the_fixed_fields(
    taxonomy: str,
) -> None:
    for row in DIFFERENTIAL:
        kwargs = {"subject_domain": SUBJECT, "taxonomy": taxonomy, **RUN}
        base = classify([row], **kwargs)
        for donor in base["donors"]:
            key = (donor["subject_domain"], donor["donor_domain"])
            for scope in SCOPES:
                document = classify([row], page_evidence={key: [_item("crowd", scope)]}, **kwargs)
                VALIDATOR.validate(document)
                assert _keys(document) == _keys(base)
                for field in FIXED_ROW_FIELDS:
                    assert document["donors"][0][field] == donor[field]


def test_homepage_sitewide_and_spam_survive_every_scope() -> None:
    case = _list_case([_pbn_donor(is_spam=True), *SITEWIDE_ROWS, LINKEDIN])
    base = _base(case, "b501")
    base_rows = {r["donor_domain"]: r for r in base["donors"]}
    assert base_rows["net.example"]["placement"] == "homepage"
    assert base_rows["net.example"]["is_spam"] is True
    assert base_rows["wide.example"]["is_sitewide"] is True
    for scope in SCOPES:
        for category in PAGE_CATEGORIES:
            document = _call(case, "b501", page_evidence={
                (SUBJECT, donor): [_item(category, scope)] for donor in base_rows})
            for row in document["donors"]:
                for field in FIXED_ROW_FIELDS:
                    assert row[field] == base_rows[row["donor_domain"]][field], (scope, field)


# --- section 6, bullet 9: the PBN threshold and articles -------------------------------------


def test_pbn_at_the_auto_threshold_gets_article_from_a_whole_articles_item_only() -> None:
    case = FIXTURES["pbn_auto"]
    base_row = _row(_base(case, "b501"), "net.example")
    assert base_row["pbn_score"] >= rules.PBN_AUTO_THRESHOLD
    assert base_row["primary_category"] == "pbn" and base_row["subcategory"] is None
    key = (SUBJECT, "net.example")
    whole = _row(_call(case, "b501", page_evidence={key: [_item("articles", "whole")]}),
                 "net.example")
    assert whole["primary_category"] == "pbn"
    assert whole["subcategory"] == "article"
    assert whole["all_categories"] == ["pbn", "articles"]
    partial = _row(_call(case, "b501", page_evidence={key: [_item("articles", "partial")]}),
                   "net.example")
    assert partial["primary_category"] == "pbn"
    assert partial["subcategory"] is None
    assert partial["all_categories"] == ["pbn", "articles"]


def test_a_whole_crowd_item_on_a_pbn_donor_does_not_give_article() -> None:
    row = _row(_call(FIXTURES["pbn_auto"], "b501", page_evidence={
        (SUBJECT, "net.example"): [_item("crowd", "whole")]}), "net.example")
    assert row["primary_category"] == "pbn" and row["subcategory"] != "article"


# --- section 1 and "unchanged" constants -----------------------------------------------------


def test_page_evidence_is_the_last_keyword_only_parameter_defaulting_to_none() -> None:
    parameters = list(inspect.signature(classify).parameters.values())
    assert [p.name for p in parameters][-1] == "page_evidence"
    assert parameters[-1].kind is inspect.Parameter.KEYWORD_ONLY
    assert parameters[-1].default is None
    assert parameters[-2].name == "pbn_evidence"
    assert parameters[-2].kind is inspect.Parameter.KEYWORD_ONLY
    assert parameters[-2].default is None
    assert [p.name for p in parameters][:-1] == [
        "source", "taxonomy", "subject_domain", "run_id", "produced_at",
        "project_target_market", "gold_labels", "pbn_evidence"]


def test_classify_raw_and_classify_donors_do_not_take_page_evidence() -> None:
    assert "page_evidence" not in inspect.signature(classify_raw).parameters
    assert "page_evidence" not in inspect.signature(classify_donors).parameters
    with pytest.raises(TypeError):
        classify_raw(RAW, page_evidence={})  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        classify_donors([LINKEDIN], subject_domain=SUBJECT, page_evidence={})  # type: ignore[call-arg]


def test_page_evidence_cannot_be_passed_positionally() -> None:
    with pytest.raises(TypeError):
        classify([LINKEDIN], *([None] * 8))  # type: ignore[misc]


def test_the_confidence_constant_is_a_module_constant_not_a_rule() -> None:
    assert getattr(rules, "PAGE_EVIDENCE_CONFIDENCE", None) == 0.6
    assert "page_evidence" not in {rule.id for rule in rules.RULES}
    assert "page_evidence" not in rules.RULE_BY_ID


def test_rules_counts_and_versions_are_unchanged() -> None:
    assert hashlib.sha256(repr(rules.RULES).encode()).hexdigest() == RULES_REPR_SHA256
    for taxonomy, count in RULE_COUNTS.items():
        assert rules.rule_count(taxonomy) == count
    assert rules.RULES_VERSION == RULES_VERSION_0
    assert rules.SCHEMA_VERSION == SCHEMA_VERSION_0
    assert classifier.RULES_VERSION == RULES_VERSION_0
    assert classifier.SCHEMA_VERSION == SCHEMA_VERSION_0


def test_schema_and_importlinter_files_are_unchanged() -> None:
    schema = (ROOT / "design" / "schemas" / "classified.schema.json").read_bytes()
    assert hashlib.sha256(schema).hexdigest() == SCHEMA_FILE_SHA256
    # Unchanged except for one appended contract: the shared page-read package is a leaf (live donor reads, 2.1).
    importlinter = (ROOT / ".importlinter").read_bytes()
    base, added = importlinter[:IMPORTLINTER_BASE_BYTES], importlinter[IMPORTLINTER_BASE_BYTES:]
    assert hashlib.sha256(base).hexdigest() == IMPORTLINTER_SHA256
    assert hashlib.sha256(added).hexdigest() == IMPORTLINTER_PAGEREADS_SHA256


@pytest.mark.parametrize("taxonomy", TAXONOMIES)
def test_documents_with_page_evidence_carry_the_unchanged_versions(taxonomy: str) -> None:
    document = _call(FIXTURES["linkedin"], taxonomy, page_evidence={
        GOOD_KEY: [_item("crowd", "whole")]})
    assert document["schema_version"] == SCHEMA_VERSION_0
    assert document["donors"][0]["rules_version"] == RULES_VERSION_0
    assert document["donors"][0]["model_version"] is None
    assert document["donors"][0]["method"] == "rule"


# --- section 6, bullet 10: linkscope/ imports neither tools nor html5lib --------------------------


def test_impl_imports_neither_tools_nor_html5lib() -> None:
    # Exception (live donor reads, contract 2.5): the page-read parser linkscope/pagereads/evidence.py imports html5lib,
    # and only inside function bodies. tools/ stays forbidden everywhere in linkscope/.
    parser = ROOT / "linkscope" / "pagereads" / "evidence.py"
    offenders = []
    for path in sorted((ROOT / "linkscope").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        inside = {id(node) for function in ast.walk(tree) if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef))
                  for node in ast.walk(function) if node is not function}
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            for name in names:
                if name.split(".")[0] == "html5lib" and path == parser and id(node) in inside:
                    continue
                if name.split(".")[0] in {"tools", "html5lib"}:
                    offenders.append(f"{path.relative_to(ROOT)}: {name}")
    assert not [item for item in offenders if "/tests/" not in item], offenders


# --- section 6, bullet 11: the tools classify mode -------------------------------------------


def test_tools_classify_mode_refuses_a_classified_its_raw_does_not_reproduce(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    # tools/page_evidence_join.py (the saved page-evidence route) is not part of the live donor reads package; this
    # runs again wherever the tool exists.
    join = pytest.importorskip("tools.page_evidence_join")

    raw = tmp_path / "raw.json"
    raw.write_text(json.dumps(RAW), encoding="utf-8")
    tampered = classify_raw(RAW, run_id="r", produced_at="2026-10-02T00:00:00Z",
                            project_target_market="GB")
    tampered["donors"][0]["confidence"] = 0.123
    classified = tmp_path / "classified.json"
    classified.write_text(json.dumps(tampered), encoding="utf-8")
    for name in ("sidecar.json", "results.json"):
        (tmp_path / name).write_text("{}", encoding="utf-8")
    out = tmp_path / "out.json"
    argv = ["--classified", str(classified), "--sidecar", str(tmp_path / "sidecar.json"),
            "--read-results", str(tmp_path / "results.json"), "--out", str(out),
            "--mode", "classify", "--raw", str(raw), "--market", "GB",
            # seam review round 2: without --coverage-out the run was refused before the reproduction check
            "--coverage-out", str(tmp_path / "coverage.json")]
    assert join.main(argv) == 2  # the module's refusal exit status
    assert "not what this raw gives" in capsys.readouterr().err
    assert not out.exists()
