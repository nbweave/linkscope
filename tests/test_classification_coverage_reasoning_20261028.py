"""Bounded context expansion through real receipts, family admission and merge.

Prompt assertions bind the reasoning contract, not model behavior or semantic
accuracy. Article placement controls still require a real, separately evaluated
model turn; this module does not pretend that response validation judges prose.
"""

from copy import deepcopy
from pathlib import Path
import re
from xml.etree import ElementTree

import pytest

from linkscope.modules.classify_rules import CATEGORY_PRIORITY, pick_primary
from linkscope.pipeline import _vendor_classification_merge as merge
from linkscope.pipeline import _vendor_classification_policy as policy
from tests.test_host_url_network_policy import (
    PROMOTION, SEO, STRUCTURE, answer, capture, source_row, validate,
)
from tests.test_vendor_classification_evidence_policy import baseline


ROOT = Path(__file__).resolve().parents[1]
ADDED_TYPES = (
    "/Article/Tutorial_or_Guide", "/Article/Product_or_Brand_Review",
    "/Article/Opinion_Piece",
)
WEAK_ROUTES = ("retained_url_promotion", "structural_naming_path")


def rows_for(basis, page_type, **changes):
    return [source_row(index, PROMOTION if basis == "retained_url_promotion" else STRUCTURE,
                       root=f"cedar-publishers-{index:02d}.example" if basis == "structural_naming_path"
                       else f"publisher-{index}.example", page_type_source=page_type, **changes)
            for index in range(3)]


@pytest.mark.parametrize("page_type", ADDED_TYPES)
@pytest.mark.parametrize("basis", WEAK_ROUTES)
def test_added_context_types_admit_only_optional_source_bound_low_hypotheses(page_type, basis):
    rows = rows_for(basis, page_type)
    frozen = deepcopy(rows)
    supplied = capture(rows)
    assert rows == frozen
    family, = supplied["network_families"]
    assert family["signal_basis"] == basis
    assert family["distinct_donor_roots"] == 3
    assert family["needs_human_review"] is True
    assert family["inference_status"] == "inferred_unverified"
    assert len(validate(supplied, answer(supplied, "other"))) == 3
    predictions = validate(supplied)
    old = baseline(supplied["donors"])
    merged, _, _ = merge.merge(old, supplied, predictions, basis_sha256="b" * 64,
                              priority=CATEGORY_PRIORITY, pick_primary=pick_primary)
    for donor, before, after in zip(supplied["donors"], old["donors"], merged["donors"], strict=True):
        row = donor["rows"][0]
        assert policy._page_context(row)[0] == ("page_type_source", page_type)
        assert row["fields"]["is_content"] is False
        assert row["fields"]["is_dofollow"] is False
        assert after["pbn_score"] == before["pbn_score"]
        assert after["is_spam"] == before["is_spam"]
        assert after["needs_human_review"] is True
    for confidence in ("medium", "high"):
        document = answer(supplied)
        document["results"][0]["confidence"] = confidence
        with pytest.raises(ValueError):
            validate(supplied, document)


@pytest.mark.parametrize("page_type", [
    "/Article/Tutorial_or_Guide/Unknown", "/Article/Tutorial_or_GuideBogus",
    "/Article/Product_or_Brand_Review/Profile", "/Article/Opinion_Piece_extra",
    "/ArticleBogus/Opinion_Piece", "/Article/Recipe", "/Article/How_to",
    "/Article/Opinion_Piece,/Core_Page/Homepage", "", None,
])
@pytest.mark.parametrize("basis", WEAK_ROUTES)
def test_weak_family_metadata_whitelist_keeps_exact_boundaries(page_type, basis):
    supplied = capture(rows_for(basis, page_type))
    assert supplied["network_families"] == []
    with pytest.raises(ValueError):
        validate(supplied)


@pytest.mark.parametrize("page_type", ADDED_TYPES)
def test_case_and_comma_handling_preserve_exact_raw_type_citations(page_type):
    supplied = capture(rows_for("retained_url_promotion", page_type.lower() + ",/Article/Story"))
    assert len(validate(supplied)) == 3
    assert all(quote["quote"] == page_type.lower() for quote in supplied["network_families"][0]["evidence"]
               if quote["field"] == "page_type_source")


@pytest.mark.parametrize("page_type", ADDED_TYPES)
@pytest.mark.parametrize("basis", WEAK_ROUTES)
@pytest.mark.parametrize("side", ["snippet_left", "snippet_right"])
@pytest.mark.parametrize("text", [
    "This reference guide explains backlink risks.",
    "The link is displayed in a visitor comment.",
    "The backlink is embedded in a member profile.",
    "The link is in navigation.",
    "The backlink is shown as an affiliate advertisement.",
    "This service promotion was copied across the network.",
])
def test_added_metadata_cannot_overrule_real_contrary_context(page_type, basis, side, text):
    supplied = capture(rows_for(basis, page_type, **{side: text}))
    assert supplied["network_families"] == []


@pytest.mark.parametrize("page_type", ADDED_TYPES)
@pytest.mark.parametrize("basis", WEAK_ROUTES)
def test_metadata_and_root_minimum_remain_local_to_each_qualified_row(page_type, basis):
    rows = rows_for(basis, page_type)
    assert capture(rows[:2])["network_families"] == []
    aliases = deepcopy(rows)
    for index, row in enumerate(aliases):
        path = PROMOTION if basis == "retained_url_promotion" else STRUCTURE
        row.update(root_name_source="same-root.example",
                   url_from=f"https://sub{index}.same-root.example" + path)
    assert capture(aliases)["network_families"] == []
    rows[0]["page_category_source"] = "/Food"
    extra = dict(rows[0], url_from="https://publisher-0.example/other-publishing-context-for-business",
                 root_name_source="publisher-0.example", page_category_source=SEO)
    if basis == "structural_naming_path":
        extra.update(root_name_source=rows[0]["root_name_source"],
                     url_from="https://" + rows[0]["root_name_source"] + "/other-publishing-context-for-business")
    assert capture([*rows, extra])["network_families"] == []
    rows[0]["page_category_source"] = SEO
    supplied = capture([*rows, extra])
    document = answer(supplied)
    donor = next(d for d in supplied["donors"] if d["donor_domain"] == rows[0]["root_name_source"])
    actual = policy._qualified_rows(donor, supplied["network_families"][0])[0]
    other = next(r for r in donor["rows"] if r["row_id"] != actual["row_id"])
    item = next(item for item in document["results"] if item["donor_id"] == donor["donor_id"])
    ref = next(ref for ref in item["evidence_refs"] if ref["field"] == "page_category_source")
    ref["row_id"] = other["row_id"]
    with pytest.raises(ValueError):
        validate(supplied, document)


@pytest.mark.parametrize("page_type", ADDED_TYPES)
def test_optional_article_response_keeps_false_flag_audit_without_inventing_snippets(page_type):
    # Admission/audit coverage only: the actual semantic choice needs a model turn.
    supplied = capture([source_row(0, "/reports/2026/independent-industry-observations",
                                   page_type_source=page_type, page_category_source="/Food")])
    frozen = deepcopy(supplied)
    document = answer(supplied, "articles")
    row = supplied["donors"][0]["rows"][0]
    document["results"][0]["evidence_refs"] = [
        dict(row_id=row["row_id"], field="page_type_source", value=page_type),
        dict(row_id=row["row_id"], field="is_content", value=False),
    ]
    predictions = validate(supplied, document)
    old = baseline(supplied["donors"])
    merged, _, conflicts = merge.merge(old, supplied, predictions, basis_sha256="b" * 64,
                                       priority=CATEGORY_PRIORITY, pick_primary=pick_primary)
    assert supplied == frozen
    assert len(validate(supplied, answer(supplied, "other"))) == 1
    assert merged["donors"][0]["primary_category"] == "articles"
    assert merged["donors"][0]["needs_human_review"] is True
    assert merged["donors"][0]["pbn_score"] == old["donors"][0]["pbn_score"]
    assert conflicts[0]["supplied_value"] is False
    assert conflicts[0]["inference_status"] == "inferred_unverified"
    document["results"][0]["confidence"] = "high"
    with pytest.raises(ValueError):
        validate(supplied, document)


@pytest.mark.parametrize("page_type", ADDED_TYPES)
def test_new_context_preserves_raw_path_escape_and_full_path_citation(page_type):
    path = PROMOTION.replace("affordable-backlink", "affordable%2Dbacklink")
    rows = rows_for("retained_url_promotion", page_type)
    for row in rows:
        row["url_from"] = row["url_from"].replace(PROMOTION, path)
    supplied = capture(rows)
    assert supplied["network_families"][0]["path_signature"] == path
    assert len(validate(supplied)) == 3
    document = answer(supplied)
    for ref in document["results"][0]["evidence_refs"]:
        if ref["field"] == "url_from":
            ref.pop("value", None)
            ref["quote"] = "affordable%2Dbacklink"
    with pytest.raises(ValueError):
        validate(supplied, document)
    rows[2]["url_from"] = rows[2]["url_from"].replace("%2D", "-")
    assert capture(rows)["network_families"] == []


def test_changed_policy_rejects_a_stale_descriptor_without_rebinding_sources():
    supplied = capture(rows_for("retained_url_promotion", ADDED_TYPES[0]))
    supplied["evidence_policy"]["sha256"] = "694badb0f381a1729b7793ec9542b01a206c3fa8cb5de8857978ca654d8309c1"
    with pytest.raises(ValueError):
        validate(supplied)


def test_reasoning_contract_separates_optional_priors_from_retained_placement_facts():
    prompt = ElementTree.parse(ROOT / "docs/contracts/vendor-classification-prompt-v1.xml").getroot()
    assert prompt.attrib["editorial_revision"] == "20261030.1"
    articles = prompt.find("categories/articles").text
    for phrase in (
        "optional LOW", "same exact source row/page", "is_content=false alone, nofollow",
        "a foreign market", "an unrelated source-page topic or absent snippets",
        "not conclusive vetoes", "specific Article subtype remains the positive prior",
        "empty homepage redirect or image/frame placement", "navigation brand list",
        "Direct contradictory profile, comment/message, advertisement, widget/navigation",
        "replicated-promotion requires retained placement evidence", "Actual source-specific ad/banner/sidebar snippets",
        "including paid reviews, sponsored posts, PR pieces and niche edits",
        "standalone CTA/price/contact block", "even inside main content",
        "physical HTML article containment is not the criterion",
        "market requirement for regional_directory remains unchanged",
        "generic /Article parent alone is insufficient", "Do not force every Article",
    ):
        assert phrase in articles
    pbn = prompt.find("categories/pbn").text
    whitelist = pbn.split("complete compatible page-type whitelist is ", 1)[1].split(", matched case-insensitively", 1)[0]
    assert {name.casefold() for name in re.findall(r"/[A-Za-z_/]+", whitelist)} == set(policy.POLICY["context_types"])
    assert "already passed these mechanical type/topic checks" in pbn
    assert "do not call a listed review/service type outside the whitelist" in pbn
    assert "metadata compatibility, not ownership or true-PBN proof" in pbn
    assert "Eligibility supplies context and never assigns PBN automatically" in pbn
    assert "No accuracy, independently verified correction, guaranteed coverage" in prompt.find("confidence").text
