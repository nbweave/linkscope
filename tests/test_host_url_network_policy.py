"""Source-free v3 network hypotheses through actual receipts and admission."""

from copy import deepcopy
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from jsonschema import Draft202012Validator

from linkscope.modules.classify import resolve_donor_domain
from linkscope.modules.classify_rules import CATEGORIES, CATEGORY_PRIORITY, pick_primary
from linkscope.pipeline import _vendor_classification_context as context
from linkscope.pipeline import _vendor_classification_merge as merge
from linkscope.pipeline import _vendor_classification_policy as policy
from linkscope.pipeline import _vendor_classification_response as response
from linkscope.pipeline import vendor_classification as vendor
from linkscope.sources.classification_profiles import resolve_classification_profile
from linkscope.sources.vendor_link_context import response_receipt
from tests.test_vendor_classification_evidence_policy import baseline, identity


ROOT = Path(__file__).resolve().parents[1]
PROMOTION = "/i-tried-an-affordable-backlink-service-and-grew-my-site"
STRUCTURE = "/campaigns/independent-resource-publication-for-clients"
SEO = "/Internet_and_Telecom/Web_Services/Search_Engine_Optimization_and_Marketing"
MARKETING = "/Business_and_Industrial/Advertising_and_Marketing/Marketing"


def source_row(index, path=PROMOTION, *, root=None, **changes):
    domain = root or f"publisher-{index}.example"
    row = dict(url_from="https://" + domain + path, root_name_source=domain,
                url_to="https://client.example/service", is_content=False, is_dofollow=False,
                is_spam=index == 1, link_type="text", page_type_source="/Article/Story",
                page_category_source=SEO, powered_by=["wordpress"], domain_rating_source=42)
    row.update(changes)
    return row


def capture(rows=None):
    rows = rows or [source_row(index) for index in range(3)]
    profile = resolve_classification_profile("vendor-context-v1")
    receipt = response_receipt({"backlinks": rows}, profile=profile, subject="client.example",
                               run_id="synthetic-url-network", endpoint="/v3/site-explorer/all-backlinks",
                               params={"select": ",".join(profile.fields), "limit": 100}, limit=100)
    assert receipt["outcome"] == "rows"
    frozen = deepcopy(receipt)
    raw = {"run_id": "synthetic-url-network", "settings": {"country_code": "AE"},
           "client": {"domain": "client.example", "donors": [vendor._project(row["fields"], "client.example")
                                                                  for row in receipt["rows"]]}, "competitors": []}
    retained = vendor.build_context_record(json.dumps(raw).encode(), [receipt],
        collection_run_id=raw["run_id"], manifest_fingerprint="a" * 64, profile_sha256=profile.sha256)
    supplied = context.packet(raw, retained, taxonomy="b501", resolve=resolve_donor_domain)
    assert receipt == frozen
    return supplied


def answer(supplied, category="pbn"):
    results = []
    for donor in supplied["donors"]:
        families = policy.families_for_donors(supplied["network_families"], [donor["donor_id"]])
        refs, networks = [], []
        if category == "pbn" and families:
            family = families[0]
            row = policy._qualified_rows(donor, family)[0]
            refs.append(dict(row_id=row["row_id"], field="url_from", value=row["fields"]["url_from"]))
            for path, field, quote in policy._signals(row):
                if policy._signal_basis(field) == family["signal_basis"] and quote.casefold() == family["signal_signature"]:
                    refs.append(dict(row_id=row["row_id"], field=field, quote=quote))
                    break
            if family["signal_basis"] != "retained_vendor_offer":
                refs.extend(dict(row_id=row["row_id"], field=field, quote=quote)
                            for field, quote in policy._page_context(row))
            networks.append(dict(family_id=family["family_id"], summary_sha256=family["summary_sha256"]))
        results.append(dict(donor_id=donor["donor_id"], category=category, confidence="low",
                            reason="Synthetic optional network-publishing hypothesis, not ownership or purchase proof.",
                            evidence_refs=refs, network_refs=networks))
    return dict(identity(), contract=supplied["contract"], results=results)


def validate(supplied, document=None):
    document = document or answer(supplied)
    schema = json.loads((ROOT / "design/schemas/vendor-classification-response.schema.json").read_text())
    Draft202012Validator(schema).validate(document)
    return response.validate(document, supplied, identity(), baseline(supplied["donors"]), CATEGORIES)


def test_url_promotion_without_snippets_is_optional_low_and_preserves_raw_and_merge():
    supplied = capture()
    assert policy.descriptor()["version"] == 3
    family = supplied["network_families"][0]
    assert family["contract"]["version"] == 2
    assert family["signal_basis"] == "retained_url_promotion"
    assert "offer_signature" not in family
    assert all(row["context"]["sides"]["left"]["status"] == "missing"
               for donor in supplied["donors"] for row in donor["rows"])
    frozen = deepcopy(supplied)
    assert len(validate(supplied)) == len(validate(supplied, answer(supplied, "other"))) == 3
    old = baseline(supplied["donors"], "articles")
    merged, _, _ = merge.merge(old, supplied, validate(supplied), basis_sha256="b" * 64,
                              priority=CATEGORY_PRIORITY, pick_primary=pick_primary)
    assert supplied == frozen
    for before, after in zip(old["donors"], merged["donors"], strict=True):
        assert before["pbn_score"] == after["pbn_score"] and before["is_spam"] == after["is_spam"]
        assert set(before["all_categories"]) <= set(after["all_categories"])
        assert after["needs_human_review"] is True
        assert "vendor_host:network_basis:retained_url_promotion" in after["evidence"]


@pytest.mark.parametrize("path", [
    "/ordinary-editorial-publication?next=/i-tried-affordable-backlinks",
    "/ordinary-editorial-publication#buy-affordable-backlinks",
    "/avoid-buying-affordable-backlinks-for-websites",
    "/buy-a-book-about-link-building-for-business",
    "/quoted-sponsored-ad-for-affordable-backlinks",
    "/profile/i-tried-an-affordable-backlink-service",
    "/i-tried-affordable%2Fbacklink-service-for-clients",
    "/i-tried-affordable%3Fbacklink-service-for-clients",
    "/i-tried-affordable%23backlink-service-for-clients",
    "/generic-seo-anomaly-cartel-publisher-resources",
])
def test_negative_path_and_payload_controls(path):
    supplied = capture([source_row(index, path) for index in range(3)])
    assert supplied["network_families"] == []
    with pytest.raises(ValueError):
        validate(supplied)


@pytest.mark.parametrize("side", ["snippet_left", "snippet_right"])
@pytest.mark.parametrize("text", [
    "This is a syndicated advertisement copied from an affiliate.",
    "This link is in a profile.", "This reference explains backlink risks.",
])
def test_either_retained_context_side_defeats_url_route(side, text):
    supplied = capture([source_row(index, **{side: text}) for index in range(3)])
    assert supplied["network_families"] == []


@pytest.mark.parametrize("path,roots", [
    (PROMOTION, [f"publisher-{i}.example" for i in range(3)]),
    (STRUCTURE, [f"cedar-publishers-{i:02d}.example" for i in range(3)]),
])
@pytest.mark.parametrize("side", ["snippet_left", "snippet_right"])
@pytest.mark.parametrize("text", [
    "The backlink is in a user profile widget.",
    "The link is a visitor comment reply.",
    "The link is in the comments.",
    "The backlink is posted in a user profile widget.",
    "The backlink is embedded in a user profile widget.",
    "The link is displayed in the comments.",
    "The link appears in a guest comment.",
    "The link is in an author's profile.",
    "The link is an editorial citation in the article body.",
    "The backlink was inserted within a member's signature.",
    "The placement has been rendered in the footer.",
    "The link is shown as an affiliate advertisement.",
    "The backlink appears inside a reader widget.",
    "This article is republished from an affiliate publication.",
    "The page was copied from another publisher.",
    "No link is in a profile, but the backlink is displayed in the comments.",
    "The link is not in the article body; the link is posted in a member profile.",
    "The article discusses services, and the link is in a guest profile.",
    "The link is not in a footer and the link appears in a comment widget.",
    'The retained text quotes an offer for "backlinks".',
    "This guide describes how the backlink is embedded in a user profile.",
    "The link is not only in a profile but also in a comment.",
    "The backlink is not only posted in a profile but also displayed in a comment.",
    "The link isn't in a profile but is displayed in the comments.",
    "The backlink isn't in a widget but appears in a reader signature.",
    "The placement is not merely located in a profile but also in the footer.",
    "This syndicated service promotion was copied from an unrelated affiliate.",
    "This syndicated service promotion was copied across our network.",
    "That affiliate promotion has been copied between publications.",
    "The article is reprinted from another publisher.",
])
def test_actual_receipt_placement_statements_defeat_both_weak_routes(path, roots, side, text):
    supplied = capture([source_row(i, path, root=root, **{side: text}) for i, root in enumerate(roots)])
    assert supplied["network_families"] == []
    with pytest.raises(ValueError):
        validate(supplied)


@pytest.mark.parametrize("path,roots", [
    (PROMOTION, [f"publisher-{i}.example" for i in range(3)]),
    (STRUCTURE, [f"cedar-publishers-{i:02d}.example" for i in range(3)]),
])
@pytest.mark.parametrize("side", ["snippet_left", "snippet_right"])
@pytest.mark.parametrize("text", [
    "This article discusses comments and profiles.",
    "Readers can leave comments about the service and maintain a user profile.",
    "Our service works with sites that have profiles, comments and widgets.",
    "The backlink is not in a user profile or comment widget.",
    "No link is in a user profile widget.",
    "No backlink is posted in a user profile widget.",
    "The backlink is not embedded in a member profile.",
    "The backlink was never inserted in a reader signature.",
    "The backlink does not appear in a comment widget.",
    "The backlink is not an editorial citation in the article body.",
    "The article body is unavailable; no link is in a user profile widget.",
    "This article discusses whether the link is in a profile.",
    "Our service supports profiles, comments, editorial citations and syndication.",
    "This article is not syndicated from an affiliate publication.",
    "No page was copied from another publisher.",
    "There is no retained evidence that the backlink is in a user profile.",
    "The backlink isn't displayed in a comment widget.",
    "It is not the case that the link is in a profile.",
    "We did not claim that the link is displayed in a comment.",
    "If needed, the link is posted in a profile.",
    "Suppose that, hypothetically, the link is in a comment.",
    "It is not true that the backlink is an editorial citation.",
    "We did not assert that the backlink is in a profile and is in a comment.",
    "If needed, the backlink is in a widget but is posted in the comments.",
    "If needed, the backlink is an editorial citation in the article body.",
    "The backlink is not in a profile but isn't displayed in a comment.",
    "No service promotion was copied across the network.",
    "This service promotion was not syndicated from an affiliate publication.",
    "Our service supports syndicated promotions and reprinted publications.",
])
def test_lexical_mentions_and_negated_placement_are_not_affirmative_placement(path, roots, side, text):
    supplied = capture([source_row(i, path, root=root, **{side: text}) for i, root in enumerate(roots)])
    assert len(validate(supplied)) == 3


def test_marketing_topic_is_not_ad_placement_and_structure_boundaries_are_exact():
    rows = [source_row(index) for index in range(3)]
    for row in rows:
        row["page_category_source"] = MARKETING
        row["url_from"] = row["url_from"].replace(PROMOTION, "/profile-data" + PROMOTION)
    supplied = capture(rows)
    assert len(validate(supplied)) == 3
    for row in rows:
        row["page_type_source"] = "/ArticleBogus"
    assert capture(rows)["network_families"] == []


def test_root_minimum_and_member_local_exclusions():
    assert capture([source_row(0), source_row(1)])["network_families"] == []
    rows = [source_row(index, root="same-root.example") for index in range(3)]
    for index, row in enumerate(rows):
        row["url_from"] = "https://sub" + str(index) + ".same-root.example" + PROMOTION
    assert capture(rows)["network_families"] == []
    rows = [source_row(index) for index in range(3)]
    rows[2]["page_type_source"] = "/Profile"
    assert capture(rows)["network_families"] == []


def test_cross_row_metadata_cannot_qualify_or_supply_citations():
    rows = [source_row(index) for index in range(3)]
    extra = source_row(0, "/other-coherent-publisher-reference-page")
    rows[0]["page_category_source"] = "/Food"
    supplied = capture([*rows, extra])
    assert supplied["network_families"] == []
    rows[0]["page_category_source"] = SEO
    supplied = capture([*rows, extra])
    document = answer(supplied)
    first = supplied["donors"][0]
    family = supplied["network_families"][0]
    actual = policy._qualified_rows(first, family)[0]
    other = next(row for row in first["rows"] if row["row_id"] != actual["row_id"])
    document["results"][0]["evidence_refs"][-1] = dict(row_id=other["row_id"], field="page_category_source", value=SEO)
    with pytest.raises(ValueError):
        validate(supplied, document)


def test_structural_basis_uses_generated_variants_exact_path_and_context():
    supplied = capture([source_row(index, STRUCTURE, root=f"cedar-publishers-{index:02d}.example") for index in range(3)])
    assert supplied["network_families"][0]["signal_basis"] == "structural_naming_path"
    assert len(validate(supplied)) == 3
    rows = [source_row(index, STRUCTURE, root="cedar-publishers-01." + suffix)
            for index, suffix in enumerate(["com", "net", "org"])]
    assert capture(rows)["network_families"] == []
    for roots in ([f"publisher-{i}.example" for i in range(3)],
                  [f"12345678{i}.example" for i in range(3)],
                  [f"united-emirates-{i}.example" for i in range(3)],
                  [f"cedar-publishers-{i}.blogspot.com" for i in range(3)]):
        assert capture([source_row(i, STRUCTURE, root=root) for i, root in enumerate(roots)])["network_families"] == []


def test_raw_encoded_paths_never_group_with_literal_spelling():
    rows = [source_row(index) for index in range(3)]
    rows[2]["url_from"] = rows[2]["url_from"].replace("affordable-backlink", "affordable%2Dbacklink")
    assert capture(rows)["network_families"] == []
    encoded = capture([source_row(index, PROMOTION.replace("affordable-backlink", "affordable%2Dbacklink"))
                       for index in range(3)])
    assert len(validate(encoded)) == 3


def test_alpha_generated_naming_and_numeric_path_templates_keep_raw_witnesses():
    names = ["ivory", "ochre", "cobalt"]
    supplied = capture([source_row(index, f"/campaigns/2026/independent-resource-publication-{index}",
                                   root=f"cedar-publishers-{name}.example") for index, name in enumerate(names)])
    family = supplied["network_families"][0]
    assert family["signal_basis"] == "structural_naming_path" and family["path_basis"] == "numeric_template"
    assert len(validate(supplied)) == 3
    for witness in family["evidence"]:
        donor = next(d for d in supplied["donors"] if d["donor_id"] == witness["donor_id"])
        row = donor["rows"][0]
        assert witness["quote"] in row["fields"][witness["field"]]
    roots = [source_row(i, STRUCTURE, root=f"cedar-publishers-{name}.example")
             for i, name in enumerate(["north", "south", "west"])]
    assert capture(roots)["network_families"] == []


def test_structural_template_never_wildcards_percent_escape_digits():
    assert policy._path_identity("/campaigns/2026/resource%31publication-12", "structural_naming_path") == \
        "/campaigns/#/resource%31publication-#"
    assert policy._path_identity("/campaigns/2026/resource1publication-12", "structural_naming_path") != \
        policy._path_identity("/campaigns/2026/resource%31publication-12", "structural_naming_path")


def test_irrelevant_flags_cannot_manufacture_a_route_and_foreign_members_stay_unsupported():
    plain = capture([source_row(i, "/generic-software-content-reference") for i in range(3)])
    assert plain["network_families"] == []
    rows = [source_row(i, is_content=True, is_spam=False, is_dofollow=True, powered_by=["cms"])
            for i in range(3)]
    supplied = capture(rows)
    assert len(validate(supplied)) == 3
    unsupported = source_row(3, page_category_source="/Food")
    expanded = capture([*rows, unsupported])
    family = expanded["network_families"][0]
    assert len(family["member_donor_ids"]) == 3
    assert expanded["donors"][3]["donor_id"] not in family["member_donor_ids"]


def test_genuine_legacy_packet_keeps_no_new_pbn_without_faking_llm_execution():
    supplied = capture()
    supplied["contract"] = {"id": "vendor-classification", "version": 1}
    supplied.pop("network_families")
    supplied.pop("evidence_policy")
    document = dict(identity(), contract=supplied["contract"], results=[
        dict(donor_id=d["donor_id"], category="pbn", confidence="low", reason="Synthetic legacy control.",
             evidence_refs=[dict(row_id=d["rows"][0]["row_id"], field="url_from", value=d["rows"][0]["fields"]["url_from"])])
        for d in supplied["donors"]])
    with pytest.raises(ValueError):
        validate(supplied, document)
    for row in document["results"]:
        row["category"] = "other"
    assert len(validate(supplied, document)) == 3


def test_receipt_binding_order_shards_and_forged_membership():
    supplied = capture([source_row(index) for index in range(9)])
    families = supplied["network_families"]
    assert families == policy.network_families(list(reversed(supplied["donors"])))
    for offset in range(0, 9, 3):
        donors = supplied["donors"][offset:offset + 3]
        shard = dict(supplied, donors=donors, unique_donors=3, received_rows=3,
                     shard_scope={"id": "vendor-classification-shard-context", "version": 1})
        assert len(validate(shard)) == 3
    changed = deepcopy(supplied)
    changed["donors"][0]["rows"][0]["context"]["source"]["request_fingerprint"] = "f" * 64
    with pytest.raises(ValueError):
        validate(changed, answer(supplied))
    assert policy.network_families(changed["donors"])[0]["family_id"] != families[0]["family_id"]
    forged = deepcopy(supplied)
    forged["network_families"][0]["member_bindings"][0]["source_root"] = "fabricated.example"
    family = forged["network_families"][0]
    family["members_sha256"] = context.digest(family["member_bindings"])
    family["family_id"] = "f:" + context.digest({k: v for k, v in family.items() if k not in {"family_id", "summary_sha256"}})
    family["summary_sha256"] = context.digest({k: v for k, v in family.items() if k != "summary_sha256"})
    with pytest.raises(ValueError):
        validate(forged, answer(supplied))


@pytest.mark.parametrize("change", ["foreign", "metadata_omitted", "medium", "high", "fake_quote", "false_as_zero", "downgrade"])
def test_response_citation_confidence_and_version_forgery(change):
    supplied = capture()
    document = answer(supplied)
    item = document["results"][0]
    if change == "foreign":
        item["evidence_refs"] = document["results"][1]["evidence_refs"]
    elif change == "metadata_omitted":
        item["evidence_refs"].pop()
    elif change in {"medium", "high"}:
        item["confidence"] = change
    elif change == "fake_quote":
        item["evidence_refs"][0].pop("value")
        item["evidence_refs"][0]["quote"] = "unretained phrase"
    elif change == "false_as_zero":
        item["evidence_refs"].append(dict(row_id=supplied["donors"][0]["rows"][0]["row_id"], field="is_content", value=0))
    else:
        document["contract"] = {"id": "vendor-classification", "version": 1}
        for result in document["results"]:
            result.pop("network_refs")
    with pytest.raises(ValueError):
        validate(supplied, document)


@pytest.mark.parametrize("state", ["missing", "null", "empty"])
def test_unavailable_snippet_states_remain_unmodified(state):
    rows = [source_row(index) for index in range(3)]
    for row in rows:
        if state != "missing":
            row["snippet_left"] = None if state == "null" else ""
    supplied = capture(rows)
    assert len(validate(supplied)) == 3
    assert all(d["rows"][0]["context"]["sides"]["left"]["status"] == state for d in supplied["donors"])


def test_optional_retained_input_frontier_is_source_only():
    path = os.environ.get("BP_RETAINED_FRONTIER_INPUT")
    if path is None:
        return
    raw = Path(path).read_bytes()
    supplied = json.loads(raw)
    families = policy.network_families(supplied["donors"])
    counts = {basis: {"families": sum(f["signal_basis"] == basis for f in families),
                      "candidate_donors": len({d for f in families if f["signal_basis"] == basis
                                                for d in f["member_donor_ids"]})}
              for basis in policy.POLICY["route_signals"]}
    assert Path(path).read_bytes() == raw
    print("SOURCE_ONLY_FRONTIER=" + json.dumps({"input_donors": len(supplied["donors"]),
        "route_counts": counts, "unique_candidate_donors": len({d for f in families for d in f["member_donor_ids"]}),
        "labels_produced": 0, "model_calls": 0}, sort_keys=True))


# ---- complete network citations (incident shape) and source-free retry feedback ----

INCIDENT_PATH_CHARS = 178


def promotion_path(length):
    """A single-segment URL-promotion path of exactly `length` characters (policy 24..200)."""
    if length == 24:
        return "/we-use-backlink-service"
    head = "/i-tried-an-affordable-backlink-service-and-grew-my-site"
    filler = "-with-steady-organic-traffic-across-several-regional-markets-during-many-seasons" * 3
    path = (head + filler)[:length].rstrip("-")
    return path + "z" * (length - len(path))


def promotion(length=INCIDENT_PATH_CHARS):
    path = promotion_path(length)
    supplied = capture([source_row(index, path) for index in range(3)])
    [family] = supplied["network_families"]
    assert family["signal_basis"] == "retained_url_promotion" and len(family["path_signature"]) == length
    return supplied, path


def qualified(supplied, index=0):
    return policy._qualified_rows(supplied["donors"][index], supplied["network_families"][0])[0]


def cited(supplied, citation, *, index=0, row=None, page_category=None, confidence="low"):
    """Donor `index` cites one url_from reference plus same-row page metadata; others stay valid."""
    document = answer(supplied)
    actual = qualified(supplied, index)
    refs = [] if citation is None else [dict(row_id=(row or actual)["row_id"], field="url_from", **citation)]
    for field, quote in policy._page_context(actual):
        refs.append(dict(row_id=actual["row_id"], field=field,
                         quote=page_category if field == "page_category_source" and page_category else quote))
    document["results"][index].update(evidence_refs=refs, confidence=confidence)
    return document


def canonical(supplied, document):
    return response.validate(document, supplied, identity(), baseline(supplied["donors"]), CATEGORIES)


def feedback(supplied, document):
    return response.citation_feedback(document, supplied, identity(), baseline(supplied["donors"]), CATEGORIES)


def test_incident_fragment_is_rejected_and_only_complete_path_citations_pass():
    supplied, path = promotion()
    url = qualified(supplied)["fields"]["url_from"]
    fragment = path[60:109]
    assert len(fragment) == 49 and fragment in url and len(url) > 200
    with pytest.raises(ValueError):
        canonical(supplied, cited(supplied, {"quote": fragment}))
    assert len(validate(supplied, cited(supplied, {"quote": path}))) == 3
    assert len(validate(supplied, cited(supplied, {"value": url}))) == 3


@pytest.mark.parametrize("case", ["full_url_quote_over_200", "one_char", "host_only", "path_minus_first_char",
                                  "path_minus_last_char", "metadata_only", "foreign_row", "leaf_topic", "medium"])
def test_incomplete_or_misplaced_network_citations_are_rejected(case):
    supplied, path = promotion()
    url = qualified(supplied)["fields"]["url_from"]
    options = dict(citation={"quote": path})
    if case == "full_url_quote_over_200":
        options["citation"] = {"quote": url}
    elif case == "one_char":
        options["citation"] = {"quote": "/"}
    elif case == "host_only":
        options["citation"] = {"quote": "publisher-0.example"}
    elif case == "path_minus_first_char":
        options["citation"] = {"quote": path[1:]}
    elif case == "path_minus_last_char":
        options["citation"] = {"quote": path[:-1]}
    elif case == "metadata_only":
        options["citation"] = None
    elif case == "foreign_row":
        options["row"] = qualified(supplied, 1)
    elif case == "leaf_topic":
        options["page_category"] = "Search_Engine_Optimization_and_Marketing"
    else:
        options["confidence"] = "medium"
    with pytest.raises(ValueError):
        canonical(supplied, cited(supplied, **options))


@pytest.mark.parametrize("length", [24, 200])
def test_boundary_paths_need_the_complete_path(length):
    supplied, path = promotion(length)
    assert len(validate(supplied, cited(supplied, {"quote": path}))) == 3
    for fragment in (path[:-1], path[1:]):
        with pytest.raises(ValueError):
            canonical(supplied, cited(supplied, {"quote": fragment}))


def test_percent_escaped_path_is_cited_raw_never_decoded():
    raw = PROMOTION.replace("affordable-backlink", "affordable%2Dbacklink")
    supplied = capture([source_row(index, raw) for index in range(3)])
    path = urlsplit(qualified(supplied)["fields"]["url_from"]).path
    assert "%2D" in path and supplied["network_families"][0]["path_signature"] == path
    assert len(validate(supplied, cited(supplied, {"quote": path}))) == 3
    with pytest.raises(ValueError):
        canonical(supplied, cited(supplied, {"quote": path.replace("%2D", "-")}))


def test_structural_route_cites_own_raw_path_never_the_family_template():
    names = ["ivory", "ochre", "cobalt"]
    supplied = capture([source_row(index, f"/campaigns/2026/independent-resource-publication-{index}",
                                   root=f"cedar-publishers-{name}.example") for index, name in enumerate(names)])
    family = supplied["network_families"][0]
    assert family["signal_basis"] == "structural_naming_path" and "#" in family["path_signature"]
    own = urlsplit(qualified(supplied)["fields"]["url_from"]).path
    for quote, accepted in ((own, True), (family["path_signature"], False),
                            ("/campaigns/2026/independent-resource-publication-1", False), (own[:-1], False)):
        document = answer(supplied)
        document["results"][0]["evidence_refs"][0] = dict(row_id=qualified(supplied)["row_id"], field="url_from",
                                                          quote=quote)
        if accepted:
            assert len(validate(supplied, document)) == 3
        else:
            with pytest.raises(ValueError):
                canonical(supplied, document)


def test_feedback_names_the_gap_with_identifiers_and_counts_only():
    supplied, path = promotion()
    url = qualified(supplied)["fields"]["url_from"]
    fragment = path[60:109]
    document = cited(supplied, {"quote": fragment})
    entries = feedback(supplied, document)
    donor, row = supplied["donors"][0], qualified(supplied)
    assert entries == [{"code": "pbn_network_citation_incomplete", "donor_id": donor["donor_id"],
                        "family_id": supplied["network_families"][0]["family_id"], "row_id": row["row_id"],
                        "missing_fields": ["url_from"], "required_path_chars": INCIDENT_PATH_CHARS}]
    serialized = json.dumps(entries, sort_keys=True)
    for text in (path, url, fragment, path[:12], "publisher-0.example", SEO, "backlink"):
        assert text not in serialized
    assert "/" not in serialized and "example" not in serialized
    assert feedback(supplied, document) == entries  # deterministic
    with pytest.raises(ValueError):
        canonical(supplied, document)


def test_feedback_lists_every_missing_field_once_per_donor_and_is_bounded(monkeypatch):
    supplied, path = promotion()
    document = cited(supplied, None, page_category="Search_Engine_Optimization_and_Marketing")
    [entry] = feedback(supplied, document)
    assert entry["missing_fields"] == ["url_from", "page_category_source"]
    document = cited(supplied, {"quote": path[60:109]})
    for index in (1, 2):
        row = qualified(supplied, index)
        document["results"][index]["evidence_refs"] = [
            dict(row_id=row["row_id"], field=field, quote=quote) for field, quote in policy._page_context(row)]
    document["results"].append(deepcopy(document["results"][0]))  # a duplicate donor never adds an entry
    entries = feedback(supplied, document)
    assert [entry["donor_id"] for entry in entries] == [donor["donor_id"] for donor in supplied["donors"]]
    assert all(entry["missing_fields"] == ["url_from"] for entry in entries)
    monkeypatch.setattr(response, "MAX_FEEDBACK_ENTRIES", 2)
    assert len(feedback(supplied, document)) == 2


@pytest.mark.parametrize("case", ["articles_without_evidence", "medium_complete", "wrong_echo", "fake_quote",
                                  "no_network_refs"])
def test_other_rejections_get_only_the_coarse_code(case):
    supplied, path = promotion()
    document = cited(supplied, {"quote": path})
    item = document["results"][0]
    if case == "articles_without_evidence":
        item.update(category="articles", evidence_refs=[], network_refs=[])
    elif case == "medium_complete":
        item["confidence"] = "medium"
    elif case == "wrong_echo":
        document["invocation_id"] = "b" * 32
    elif case == "fake_quote":
        item["evidence_refs"].append(dict(row_id=qualified(supplied)["row_id"], field="url_from",
                                          quote="unretained phrase"))
    else:
        item["network_refs"] = []
    assert feedback(supplied, document) == [{"code": "response_rejected_other"}]


def test_feedback_is_empty_for_accepted_responses():
    supplied, path = promotion()
    for document in (answer(supplied), answer(supplied, "other"), cited(supplied, {"quote": path})):
        assert feedback(supplied, document) == []
