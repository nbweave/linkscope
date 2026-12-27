"""Offline retained-receipt regressions for distinct source-root witnesses."""

from copy import deepcopy
import json

import pytest

from linkscope.modules.classify import classify, resolve_donor_domain
from linkscope.modules.classify_rules import CATEGORIES
from linkscope.pipeline import _vendor_classification_context as context
from linkscope.pipeline import _vendor_classification_jobs as jobs
from linkscope.pipeline import _vendor_classification_policy as policy
from linkscope.pipeline import _vendor_classification_response as response
from linkscope.pipeline import vendor_classification as vendor
from linkscope.sources.classification_profiles import resolve_classification_profile
from linkscope.sources.vendor_link_context import response_receipt
from tests.test_host_url_network_policy import answer
from tests.test_vendor_classification_evidence_policy import identity


RUN = "synthetic-witness-root-review"
SUBJECT = "client.example"
PATH = "/campaigns/independent-business-resource-distribution"
OFFER = "Buy private blog network backlinks"
SEO = "/Internet_and_Telecom/Web_Services/Search_Engine_Optimization_and_Marketing"


def source_row(host, root, *, path=PATH, **changes):
    row = dict(url_from=f"https://{host}{path}", root_name_source=root,
               is_content=True, is_dofollow=True, is_spam=False, link_type="text",
               page_type_source="/Article", page_category_source="/Business",
               powered_by=[], domain_rating_source=42, snippet_left=OFFER)
    row.update(changes)
    return row


def capture(profiles):
    """Use actual source validation/projection, including tenant resolution."""
    profile = resolve_classification_profile("vendor-context-v1")
    receipts, subjects = [], []
    for subject, rows in profiles:
        retained = response_receipt(
            {"backlinks": [dict(row, url_to=f"https://{subject}/service") for row in rows]},
            profile=profile, subject=subject, run_id=RUN,
            endpoint="/v3/site-explorer/all-backlinks",
            params={"select": ",".join(profile.fields), "history": "live", "limit": 100}, limit=100)
        assert retained["outcome"] == "rows"
        receipts.append(retained)
        subjects.append(dict(domain=subject, donors=[vendor._project(row["fields"], subject)
                                                     for row in retained["rows"]]))
    raw = dict(run_id=RUN, settings={"country_code": "AE"},
               client=subjects[0], competitors=subjects[1:])
    frozen = deepcopy((raw, receipts))
    record = vendor.build_context_record(
        json.dumps(raw).encode(), receipts, collection_run_id=RUN,
        manifest_fingerprint="b" * 64, profile_sha256=profile.sha256)
    packet = context.packet(raw, record, taxonomy="b501", resolve=resolve_donor_domain)
    assert (raw, receipts) == frozen
    return raw, packet


def witness_roots(family):
    bindings = {(member["donor_id"], member["row_id"]): member["source_root"]
                for member in family["member_bindings"]}
    witnesses = dict.fromkeys((item["donor_id"], item["row_id"]) for item in family["evidence"])
    return [bindings[key] for key in witnesses]


def validate(raw, packet):
    baseline = classify(raw, produced_at="2026-10-08T00:00:00Z")
    return response.validate(answer(packet), packet, identity(), baseline, CATEGORIES)


def test_twenty_platform_tenants_cannot_hide_other_source_roots():
    roots = ["wordpress.com"] * 20 + ["blogspot.com", "wixsite.com"]
    rows = [source_row(f"tenant{i}.{root}", root) for i, root in enumerate(roots)]
    raw, packet = capture([(SUBJECT, rows)])
    family, = packet["network_families"]
    assert family["distinct_donor_roots"] == 3
    assert set(witness_roots(family)) == set(roots)
    assert len(witness_roots(family)) == 3
    assert family["witnesses_omitted"] == 0
    assert len(family["member_bindings"]) == len(family["member_donor_ids"]) == 22
    assert len(validate(raw, packet)) == 22


@pytest.mark.parametrize("root_count", [3, 5, 6, 7, 9])
def test_witness_cap_counts_roots_rather_than_tenants(root_count):
    rows = [source_row(f"tenant{i}.wordpress.com", "wordpress.com") for i in range(20)]
    roots = {"wordpress.com"}
    for i in range(root_count - 1):
        root = f"root-{i}.example"
        roots.add(root)
        rows.append(source_row(root, root))
    raw, packet = capture([(SUBJECT, rows)])
    family, = packet["network_families"]
    witnesses = witness_roots(family)
    expected_count = min(root_count, 6)
    assert family["distinct_donor_roots"] == root_count
    assert len(witnesses) == len(set(witnesses)) == expected_count
    assert set(witnesses) <= roots
    assert family["witnesses_omitted"] == len(roots - set(witnesses)) == root_count - expected_count
    assert len(family["member_bindings"]) == len(rows)
    assert len(validate(raw, packet)) == len(rows)


def test_repeated_tenants_do_not_change_three_root_eligibility():
    rows = [source_row(f"tenant{i}.wordpress.com", "wordpress.com") for i in range(20)]
    rows.append(source_row("tenant.blogspot.com", "blogspot.com"))
    _, packet = capture([(SUBJECT, rows)])
    assert packet["unique_donors"] == 21
    assert packet["network_families"] == []


def test_cross_subjects_aliases_and_duplicate_rows_preserve_members_and_order():
    client = [source_row(f"tenant{i}.wordpress.com", "wordpress.com") for i in range(6)]
    client += [deepcopy(client[0]), source_row("tenant.blogspot.com", "blogspot.com")]
    rival = [source_row(f"tenant{i}.wordpress.com", "WWW.WORDPRESS.COM.") for i in range(6)]
    rival.append(source_row("tenant.wixsite.com", "wixsite.com"))
    raw, packet = capture([(SUBJECT, client), ("rival.example", rival)])
    family, = packet["network_families"]
    assert set(witness_roots(family)) == {"wordpress.com", "blogspot.com", "wixsite.com"}
    assert len(witness_roots(family)) == 3
    assert family["witnesses_omitted"] == 0
    assert len(family["member_bindings"]) == packet["unique_donors"] == 14
    assert packet["received_rows"] == 15
    permuted = deepcopy(packet["donors"])
    permuted.reverse()
    for donor in permuted:
        donor["rows"].reverse()
    assert policy.network_families(permuted) == packet["network_families"]
    assert len(validate(raw, packet)) == 14


@pytest.mark.parametrize("basis", ["retained_vendor_offer", "retained_url_promotion", "structural_naming_path"])
def test_all_routes_keep_exact_witness_bindings_and_shard_validation(basis):
    rows = []
    for i in range(8):
        root = f"cedar-publishers-{i:02d}.example" if basis == "structural_naming_path" else f"root-{i}.example"
        path = "/i-tried-an-affordable-backlink-service-and-grew-my-site" if basis == "retained_url_promotion" else PATH
        metadata = {} if basis == "retained_vendor_offer" else dict(
            page_type_source="/Article/Story", page_category_source=SEO, snippet_left=None)
        rows.append(source_row(root, root, path=path, **metadata))
    raw, packet = capture([(SUBJECT, rows)])
    family, = packet["network_families"]
    assert family["signal_basis"] == basis
    assert len(set(witness_roots(family))) == 6
    assert family["witnesses_omitted"] == 2
    assert len(family["member_bindings"]) == 8
    policy._family_integrity(family)
    assert len(validate(raw, packet)) == 8
    for donor in packet["donors"]:
        shard = jobs.subset_packet(packet, [donor["donor_id"]])
        assert shard["network_families"] == [family]
        assert len(validate(raw, shard)) == 1


def test_legacy_tenant_witness_summary_and_response_cannot_be_reused(tmp_path):
    roots = ["wordpress.com"] * 20 + ["blogspot.com", "wixsite.com"]
    rows = [source_row(f"tenant{i}.{root}", root) for i, root in enumerate(roots)]
    raw, packet = capture([(SUBJECT, rows)])
    current, = packet["network_families"]
    # Recreate the old selected witness set without changing any source member.
    legacy = deepcopy(current)
    old_members = []
    seen_tenants = set()
    for binding in current["member_bindings"]:
        if binding["donor_domain"] not in seen_tenants:
            seen_tenants.add(binding["donor_domain"])
            old_members.append(binding)
        if len(old_members) == 6:
            break
    by_id = {donor["donor_id"]: donor for donor in packet["donors"]}
    legacy["evidence"] = []
    for binding in old_members:
        donor = by_id[binding["donor_id"]]
        row = next(row for row in donor["rows"] if row["row_id"] == binding["row_id"])
        assert row["fields"]["url_from"].endswith(PATH)
        assert row["context"]["sides"]["left"]["text"] == OFFER
        bound = {key: value for key, value in binding.items() if key != "source_root"}
        legacy["evidence"].extend([dict(bound, field="url_from", quote=PATH),
                                   dict(bound, field="snippet_left", quote=OFFER)])
    legacy["witnesses_omitted"] = 0
    legacy["family_id"] = "f:" + context.digest({key: value for key, value in legacy.items()
                                                if key not in {"family_id", "summary_sha256"}})
    legacy["summary_sha256"] = context.digest({key: value for key, value in legacy.items()
                                               if key != "summary_sha256"})
    policy._family_integrity(legacy)
    assert legacy["member_bindings"] == current["member_bindings"]
    assert legacy["members_sha256"] == current["members_sha256"]
    assert legacy["family_id"] != current["family_id"]
    assert legacy["summary_sha256"] != current["summary_sha256"]
    stale_packet = deepcopy(packet)
    stale_packet["network_families"] = [legacy]
    with pytest.raises(ValueError):
        policy.validate_packet_policy(stale_packet)
    baseline = classify(raw, produced_at="2026-10-08T00:00:00Z")
    with pytest.raises(ValueError):
        response.validate(answer(stale_packet), packet, identity(), baseline, CATEGORIES)
    # Final packet reconciliation must supersede even hash-authentic old jobs.
    donor_id = packet["donors"][0]["donor_id"]
    stale_shard = jobs.subset_packet(stale_packet, [donor_id])
    donors = {donor["donor_id"]: donor for donor in packet["donors"]}
    for status in ("queued", "completed", "running"):
        root = tmp_path / status
        (root / "packets").mkdir(parents=True)
        payload = jobs._bytes(stale_shard)
        (root / "packets" / "job-0000.json").write_bytes(payload)
        job = dict(job_id="job-0000", donor_ids=[donor_id], status=status,
                   packet_sha256=jobs._sha(payload))
        state = dict(jobs=[job], events=[])
        owned, refresh = jobs._refresh_jobs_for_final_packet(root, state, packet, donors)
        assert owned == refresh == {donor_id}
        assert job["status"] == "superseded"
        assert job["cancellation_pending"] is (status == "running")
        assert state["events"][0]["reason"] == "final_family_context"
