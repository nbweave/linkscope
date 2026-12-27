"""Offline quotation and reference-commerce falsifiers through actual admission.

Synthetic retained records pass through receipt, public context builder, packet,
published response schema and host response admission. No transport/model runs.
"""

from copy import deepcopy
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from linkscope.modules.classify import resolve_donor_domain
from linkscope.modules.classify_rules import CATEGORIES
from linkscope.pipeline import _vendor_classification_context as context
from linkscope.pipeline import _vendor_classification_policy as policy
from linkscope.pipeline import _vendor_classification_response as response
from linkscope.pipeline import vendor_classification
from linkscope.sources.classification_profiles import resolve_classification_profile
from linkscope.sources.vendor_link_context import response_receipt
from tests.test_vendor_classification_evidence_policy import answer, baseline, identity

ROOT = Path(__file__).resolve().parents[1]
PATH = "/campaigns/independent-business-resource-distribution"
OFFER = "Buy private blog network backlinks"
RUN = "synthetic-host-policy-ambiguity"
SUBJECT = "client.example"


def packet(left=OFFER, right=None):
    profile = resolve_classification_profile("vendor-context-v1")
    rows = []
    for index in range(3):
        domain = f"publisher-{index}.example"
        row = dict(url_from="https://" + domain + PATH, root_name_source=domain,
                   is_content=True, link_type="text", is_dofollow=True,
                   page_type_source="/Article", page_category_source="/Business",
                   powered_by=["WordPress"], is_spam=index == 1, domain_rating_source=88,
                   url_to="https://client.example/service", snippet_left=left)
        if right is not None:
            row["snippet_right"] = right
        rows.append(row)
    receipt = response_receipt({"backlinks": rows}, profile=profile, subject=SUBJECT, run_id=RUN,
                               endpoint="/v3/site-explorer/all-backlinks",
                               params={"select": ",".join(profile.fields), "history": "live", "limit": 100},
                               limit=100)
    assert receipt["outcome"] == "rows"
    raw = {"run_id": RUN, "settings": {"country_code": "AE"},
           "client": {"domain": SUBJECT, "donors": [
               vendor_classification._project(row["fields"], SUBJECT) for row in receipt["rows"]]},
           "competitors": []}
    frozen = deepcopy(receipt)
    record = vendor_classification.build_context_record(
        json.dumps(raw).encode(), [receipt], collection_run_id=RUN,
        manifest_fingerprint="b" * 64, profile_sha256=profile.sha256)
    result = context.packet(raw, record, taxonomy="b501", resolve=resolve_donor_domain)
    assert receipt == frozen
    assert result["received_rows"] == result["unique_donors"] == 3
    return result


def validate(supplied, *, category="pbn", side="left"):
    document = answer(supplied, category)
    if category == "pbn" and supplied["network_families"]:
        for item, donor in zip(document["results"], supplied["donors"], strict=True):
            row = donor["rows"][0]
            item["evidence_refs"][1] = dict(row_id=row["row_id"], field="snippet_" + side,
                                             value=row["context"]["sides"][side]["text"])
    schema = json.loads((ROOT / "design/schemas/vendor-classification-response.schema.json").read_text())
    Draft202012Validator(schema).validate(document)
    return response.validate(document, supplied, identity(), baseline(supplied["donors"]), CATEGORIES)


@pytest.mark.parametrize("left,right", [
    ("'" + OFFER, None), ("‘" + OFFER, None), (OFFER + "'", None), (OFFER + "’", None),
    ("'" + OFFER, "'"), ("‘" + OFFER, "’"), ("'" + OFFER, "’"),
    (OFFER, "'"), (OFFER, "‘"), (OFFER, "’"), (OFFER, '"'),
    ("'", OFFER + "'"), ("‘", OFFER + "’"),
    ("'" + OFFER + "'", None), ("‘" + OFFER + "’", None), ('"' + OFFER + '"', None),
])
def test_unmatched_complete_and_cross_snippet_quotations_abstain(left, right):
    supplied = packet(left, right)
    assert supplied["network_families"] == []
    assert len(validate(supplied, category="other")) == 3
    with pytest.raises(ValueError):
        validate(supplied)


@pytest.mark.parametrize("text", [
    "Buy a book explaining private blog network backlinks",
    "Buy a book about private blog network backlinks",
    "Purchase a textbook on private blog network backlinks",
    "Order an ebook covering private blog network backlinks",
    "Buy a course teaching private blog network backlinks",
    "Buy a reference guide to private blog network backlinks",
    "Paid training materials about private blog network backlinks",
    "A manual about private blog network backlinks is for sale",
    "Buy a book for private blog network backlink techniques",
    "This article is discussing how to buy private blog network backlinks",
])
def test_educational_or_reference_product_offers_do_not_sell_placements(text):
    supplied = packet(text)
    assert supplied["network_families"] == []
    assert len(validate(supplied, category="other")) == 3
    with pytest.raises(ValueError):
        validate(supplied)


@pytest.mark.parametrize("left,right,side", [
    (OFFER, None, "left"),
    ("Buy link placements from our private blog network. Editorial review is required.", None, "left"),
    ("We're taking orders: buy private blog network backlinks from our publisher's network.", None, "left"),
    ("We’re taking orders: buy private blog network backlinks from our publisher’s network.", None, "left"),
    ("Buy private blog network backlinks via l’agence's placements.", None, "left"),
    (OFFER + ". Our book is also available.", None, "left"),
    ("Order dofollow links from our private network of sites.", None, "left"),
    ("Our publisher’s contact details are supplied.", OFFER, "right"),
])
def test_actual_unquoted_placement_offers_preserve_apostrophes_and_exact_citations(left, right, side):
    supplied = packet(left, right)
    assert len(supplied["network_families"]) == 1
    family = supplied["network_families"][0]
    assert family["distinct_donor_roots"] == 3
    assert family["pbn_inference_eligible"] is True
    assert len(validate(supplied, side=side)) == 3
    for item in family["evidence"]:
        donor = next(d for d in supplied["donors"] if d["donor_id"] == item["donor_id"])
        row = donor["rows"][0]
        assert item["row_id"] == row["row_id"]
        assert item["row_sha256"] == context.digest(row)
        assert item["source_sha256"] == context.digest(row["context"]["source"])
        original = row["fields"]["url_from"] if item["field"] == "url_from" else row["context"]["sides"][side]["text"]
        assert item["quote"] in original
    assert supplied["network_families"] == policy.network_families(list(reversed(supplied["donors"])))


@pytest.mark.parametrize("text", [
    "Независимый обзор услуг и способов продвижения.",
    "Un livre sur private blog network backlinks, pour comprendre les méthodes.",
    "本文介绍 private blog network backlinks 的风险。",
    "دراسة عن private blog network backlinks.",
    "Private blog network backlinks are discussed in our publisher’s ordinary editorial material.",
])
def test_multilingual_neutral_reference_text_stays_neutral(text):
    supplied = packet(text)
    assert supplied["network_families"] == []
    assert len(validate(supplied, category="other")) == 3
    with pytest.raises(ValueError):
        validate(supplied)


def test_truncated_direct_offer_retains_only_actual_source_citations():
    supplied = packet(OFFER + ". " + "x" * 500)
    for donor in supplied["donors"]:
        wrapper = donor["rows"][0]["context"]["sides"]["left"]
        assert wrapper["truncated"] is True and len(wrapper["text"]) == 500
    assert len(validate(supplied)) == 3
    document = answer(supplied, "pbn")
    row = supplied["donors"][0]["rows"][0]
    document["results"][0]["evidence_refs"][1] = dict(
        row_id=row["row_id"], field="snippet_left", quote="Unobserved missing suffix")
    with pytest.raises(ValueError):
        response.validate(document, supplied, identity(), baseline(supplied["donors"]), CATEGORIES)


def test_truncated_single_quotation_abstains_when_closing_quote_is_not_retained():
    supplied = packet("'" + OFFER + ". " + "x" * 500 + "'")
    assert all(d["rows"][0]["context"]["sides"]["left"]["truncated"] is True for d in supplied["donors"])
    assert supplied["network_families"] == []
    with pytest.raises(ValueError):
        validate(supplied)
