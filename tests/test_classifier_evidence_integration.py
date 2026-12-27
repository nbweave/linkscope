"""Offline integration falsifiers for source retention and deterministic evidence.

These synthetic cases are engineering regressions, never independent gold labels.
Run with stdlib unittest in constrained environments; pytest also discovers them.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from itertools import permutations
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from linkscope.collect._projection import _donor, retained_classification_rows, unique_classification_rows
from linkscope.collect._subjects import subject_dofollow
from linkscope.collect.models import Scratch
from linkscope.modules.classify import (
    _representative, classify, classify_raw, resolve_donor_domain,
)
from linkscope.modules.pbn_evidence import bind_pbn_evidence, build_pbn_evidence
from linkscope.sources.base import CLASSIFICATION_FIELDS, parse_classification_backlink


STAMP = "2026-10-06T18:00:00Z"
NOW = "2026-10-06T20:00:00Z"
SUBJECT = "subject.example"
RUN = "SYNTHETIC-INTEGRATION"


def donor(host="donor.example", path="/landing", **extra):
    return {"url_from": "https://" + host + path, "root_name_source": host,
            "is_spam": False, **extra}


def document(rows, *, others=()):
    return {"run_id": RUN, "produced_at": STAMP, "client": {"domain": SUBJECT, "donors": rows},
            "competitors": list(others)}


def run(rows, **kwargs):
    return classify(rows, subject_domain=SUBJECT, run_id=RUN, produced_at=NOW, **kwargs)["donors"]


def sufficient_packet(source):
    methods = {"traffic_domain": "domain_traffic_metric", "ip_identity": "address_scope_review",
               "thin_templated_content": "content_compare"}
    observations = []
    for index, _ in enumerate(source["client"]["donors"]):
        for feature, value in (("traffic_domain", 0), ("ip_identity", {"sha256": "a" * 64, "scope": "dedicated"}),
                               ("thin_templated_content", True)):
            observations.append({"subject_domain": SUBJECT, "row_index": index, "feature": feature,
                                 "state": "observed", "value": value, "provenance": {
                                     "kind": "reviewed_offline", "method": methods[feature],
                                     "artifact_sha256": "b" * 64, "capture_id": "fixture-capture",
                                     "observed_at": STAMP, "valid_until": "2026-10-07T18:00:00Z",
                                     "complete": True}})
    return build_pbn_evidence(source, run_id=RUN, captured_at=STAMP, observations=observations)


class GroupEvidenceTests(unittest.TestCase):
    def rich(self, **extra):
        return donor(path="/second", is_content=False, domain_rating_source=70, traffic_domain=0,
                     shared_ip_cclass_cluster=True, thin_templated_content=True, **extra)

    def test_nonrepresentative_live_row_retains_sufficient_features(self):
        rows = [donor(is_content=True, is_dofollow=True, url_rating_source=99), self.rich()]
        for order in permutations(rows):
            with self.subTest(order=order):
                result = run(order)[0]
                self.assertEqual((result["primary_category"], result["pbn_score"]), ("pbn", 0.6))

    def test_missing_or_invalid_fields_do_not_vote_zero(self):
        for value in (None, "invalid", float("nan"), float("inf"), -1):
            with self.subTest(value=value):
                other = donor(domain_rating_source=70, shared_ip_cclass_cluster=value)
                self.assertEqual(run([other, self.rich()])[0]["pbn_score"], 0.6)

    def test_explicit_negative_strength_withholds_component_and_leaves_trace(self):
        result = run([self.rich(), donor(shared_ip_cclass_cluster=False)])[0]
        self.assertEqual(result["pbn_score"], 0.4)
        self.assertEqual(result["primary_category"], "other")
        self.assertTrue(result["needs_human_review"])
        self.assertIn("pbn_evidence:legacy_conflict=shared_ip_cclass_cluster", result["evidence"])

    def test_dr_and_traffic_from_different_rows_cannot_create_anomaly(self):
        rows = [donor(domain_rating_source=70, shared_ip_cclass_cluster=True),
                donor(path="/second", traffic_domain=0, thin_templated_content=True)]
        self.assertEqual(run(rows)[0]["pbn_score"], 0.3)

    def test_explicit_null_domain_traffic_cannot_fall_back_to_page_zero(self):
        result = run([donor(domain_rating_source=70, traffic_domain=None, traffic=0)])[0]
        self.assertEqual(result["pbn_score"], 0.0)

    def test_lost_rows_cannot_lend_features_or_spam(self):
        result = run([donor(), self.rich(is_lost=True)])[0]
        self.assertEqual(result["pbn_score"], 0.0)
        self.assertFalse(result["is_spam"])

    def test_subjects_never_share_features_or_cluster_members(self):
        common = dict(domain_rating_source=70, traffic_domain=0, ip_source="203.0.113.7",
                      ip_source_scope="dedicated")
        raw = document([donor("one.example", **common)],
                       others=[{"domain": "peer.example", "donors": [donor("two.example", **common)]}])
        result = classify(raw, produced_at=NOW)["donors"]
        self.assertEqual([item["pbn_score"] for item in result], [0.3, 0.3])

    def test_shared_hosting_and_generic_cms_are_not_network_proof(self):
        for qualification in (None, "shared_service", "unknown"):
            rows = [donor(f"d{i}.example", domain_rating_source=70, traffic_domain=0,
                          ip_source="203.0.113.7", ip_source_scope=qualification,
                          cms_fingerprint="WordPress") for i in range(3)]
            self.assertEqual([item["pbn_score"] for item in run(rows)], [0.3] * 3)

    def test_conflicting_network_qualification_withholds_both_peers(self):
        common = dict(domain_rating_source=70, traffic_domain=0, thin_templated_content=True,
                      ip_source="203.0.113.7", ip_source_scope="dedicated")
        rows = [donor("one.example", **common), donor("one.example", path="/second", **common),
                donor("two.example", **common)]
        rows[1]["ip_source_scope"] = "shared_service"
        for order in permutations(rows):
            result = run(order)
            self.assertEqual([item["pbn_score"] for item in result], [0.4, 0.4])
            self.assertTrue(all(item["primary_category"] == "other" for item in result))

    def test_representative_preserves_zero_and_null_alias_semantics(self):
        null = donor(path="/null", traffic=None, traffic_page=100)
        zero = donor(path="/zero", traffic=0, traffic_page=1000)
        ten = donor(path="/ten", traffic=10)
        self.assertIs(_representative([null, ten]), null)
        self.assertIs(_representative([zero, ten]), ten)

    def test_group_permutation_preserves_whole_output_and_input(self):
        rows = [donor(path="/forum/thread/1"), donor(path="/questions/1"),
                donor(path="/articles/item", is_content=True)]
        original = deepcopy(rows)
        results = [run(order) for order in permutations(rows)]
        self.assertTrue(all(result == results[0] for result in results))
        self.assertEqual(rows, original)

    def test_encoded_delimiters_do_not_create_rules(self):
        for path in ("/p%3Fnext=%2Fforum%2F", "/p%23example=/profile/", "/go?next=/articles/x",
                     "/forum%3Fnot-a-query", "/profile%23notes"):
            self.assertEqual(run([donor(path=path)])[0]["primary_category"], "other")
        self.assertEqual(run([donor(path="/f%6frum")])[0]["primary_category"], "crowd")
        self.assertEqual(run([donor(path="/forum/topic%3Fnext=/profile/")])[0]["primary_category"], "crowd")

    def test_fallback_source_host_keeps_platform_tenant(self):
        row = {"name_source": "https://alice.wordpress.com/path", "root_name_source": "wordpress.com"}
        self.assertEqual(resolve_donor_domain(row), "alice.wordpress.com")


class BoundRouteTests(unittest.TestCase):
    def source(self):
        return document([donor("one.example", domain_rating_source=70),
                         donor("two.example", domain_rating_source=70)])

    def test_optional_route_reaches_threshold_without_mutating_raw(self):
        raw = self.source()
        packet = sufficient_packet(raw)
        original = deepcopy((raw, packet))
        before = classify(raw, produced_at=NOW)
        after = classify(raw, produced_at=NOW, pbn_evidence=packet)
        self.assertEqual([row["pbn_score"] for row in before["donors"]], [0.0, 0.0])
        self.assertEqual([row["primary_category"] for row in after["donors"]], ["pbn", "pbn"])
        self.assertEqual([row["pbn_score"] for row in after["donors"]], [0.6, 0.6])
        self.assertEqual((raw, packet), original)
        self.assertEqual(len(before["donors"]), len(after["donors"]))

    def test_default_clock_does_not_round_fresh_capture_into_the_future(self):
        source = self.source()
        packet = sufficient_packet(source)
        packet["captured_at"] = "2026-10-06T20:00:00.500000Z"
        with patch("linkscope.modules.classify.datetime") as clock:
            clock.now.return_value = datetime.fromisoformat("2026-10-06T20:00:00.600000+00:00")
            result = classify(source, pbn_evidence=packet)
            legacy = classify(source)
        self.assertEqual([row["primary_category"] for row in result["donors"]], ["pbn", "pbn"])
        self.assertEqual(legacy["produced_at"], "2026-10-06T20:00:00Z")

    def test_default_and_explicit_none_are_identical(self):
        raw = self.source()
        self.assertEqual(classify(raw, produced_at=NOW), classify(raw, produced_at=NOW, pbn_evidence=None))

    def test_bound_route_never_borrows_unbound_legacy_strengths(self):
        raw = self.source()
        raw["client"]["donors"][0].update(traffic_domain=0, shared_ip_cclass_cluster=True,
                                          whois_registrant_cluster=True)
        packet = build_pbn_evidence(raw, run_id=RUN, captured_at=STAMP)
        result = classify(raw, produced_at=NOW, pbn_evidence=packet)["donors"]
        self.assertEqual([row["pbn_score"] for row in result], [0.0, 0.0])
        self.assertIn("pbn_evidence:high_DR_zero_traffic:state=missing:support=unavailable", result[0]["evidence"])

    def test_classify_raw_facade_passes_opt_in_and_preserves_output_contract(self):
        raw = self.source()
        packet = sufficient_packet(raw)
        result = classify_raw(raw, produced_at=NOW, pbn_evidence=packet)
        schema = json.loads((Path(__file__).parents[1] / "design/schemas/classified.schema.json").read_text())
        donor_schema = schema["$defs"]["classified_donor"]
        for row in result["donors"]:
            self.assertTrue(set(donor_schema["required"]) <= set(row) <= set(donor_schema["properties"]))
        self.assertTrue(any(item.get("metric") == "macro_f1" and item["code"] == "NOT_MEASURED"
                            for item in result["diagnostics"]))

    def test_wrong_raw_or_run_binding_refuses_before_classification(self):
        raw = self.source()
        packet = sufficient_packet(raw)
        altered = deepcopy(raw)
        altered["client"]["donors"].reverse()
        with self.assertRaises(ValueError):
            classify(altered, produced_at=NOW, pbn_evidence=packet)
        with self.assertRaises(ValueError):
            classify(raw, run_id="OTHER", produced_at=NOW, pbn_evidence=packet)

    def test_taxonomy_priority_spam_overlay_and_mini_pbn_survive(self):
        raw = self.source()
        raw["client"]["donors"][0].update(page_type_source="/Article", is_content=True, is_spam=True)
        result = classify(raw, produced_at=NOW, pbn_evidence=sufficient_packet(raw))["donors"][0]
        self.assertEqual(result["primary_category"], "pbn")
        self.assertIn("articles", result["all_categories"])
        self.assertTrue(result["is_spam"])
        mini = run([donor("medium.com", path="/@writer/blog/item", is_content=True)])[0]
        self.assertEqual((mini["primary_category"], mini["subcategory"]), ("submits", "mini_pbn"))

    def test_missing_feature_audit_does_not_claim_evidence_against_pbn(self):
        raw = self.source()
        packet = build_pbn_evidence(raw, run_id=RUN, captured_at=STAMP)
        binding = bind_pbn_evidence(raw, packet, run_id=RUN, now=NOW, resolve_donor=resolve_donor_domain)
        states = binding.audit()[0]["terms"]
        self.assertTrue(all(item["state"] == "missing" for item in states.values()))


class SourceRetentionTests(unittest.TestCase):
    def parsed(self, rows):
        return tuple(parse_classification_backlink(row, CLASSIFICATION_FIELDS) for row in rows)

    def projected(self, rows, limit=100):
        kept = retained_classification_rows(self.parsed(rows), normalize=lambda value: value, donor_limit=limit)
        scratch = Scratch()
        projected = [_donor(row, scratch, SUBJECT, {"text", "image", "form"}) for row in kept]
        return [row for row in projected if row is not None]

    def test_later_page_type_and_spam_survive_source_projection(self):
        rows = [donor(is_content=False), donor(path="/second", page_type_source="/Article", is_content=True, is_spam=True)]
        projected = self.projected(rows)
        self.assertEqual(projected, rows)
        result = run(projected)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["primary_category"], "articles")
        self.assertTrue(result[0]["is_spam"])

    def test_raw_stays_closed_and_extra_fields_remain_external(self):
        raw = donor(domain_rating_source=70, traffic_domain=0, ip_source="203.0.113.7")
        parsed = self.parsed([raw])[0]
        self.assertEqual(parsed.extra["traffic_domain"], 0)
        projected = self.projected([raw])[0]
        self.assertTrue(set(projected) <= set(CLASSIFICATION_FIELDS))
        self.assertNotIn("traffic_domain", projected)

    def test_donor_prefix_retains_late_rows_of_admitted_donor(self):
        rows = [donor("one.example"), donor("two.example"), donor("one.example", path="/later")]
        self.assertEqual(self.projected(rows, 1), [rows[0], rows[2]])

    def test_lost_or_malformed_first_row_cannot_consume_live_prefix(self):
        for first in (donor("lost.example", is_lost=True), donor("bad.example", url_from=""),
                      {"url_from": "https://bad.example/x", "is_spam": False}):
            with self.subTest(first=first):
                valid = donor("live.example")
                self.assertEqual(self.projected([first, valid], 1), [valid])

    def test_platform_tenants_count_against_same_hundred_donor_bound(self):
        rows = [donor(f"tenant{i}.wordpress.com", root_name_source="wordpress.com") for i in range(101)]
        rows.append(donor("tenant0.wordpress.com", path="/later", root_name_source="wordpress.com"))
        projected = self.projected(rows)
        self.assertEqual(len(projected), 101)
        self.assertEqual(len({resolve_donor_domain(row) for row in projected}), 100)
        self.assertEqual(projected[-1], rows[-1])

    def test_duplicate_retention_does_not_change_dofollow_sample_unit(self):
        rows = self.parsed([donor("one.example", is_dofollow=False),
                            donor("one.example", path="/second", is_dofollow=True),
                            donor("two.example", is_dofollow=True)])
        unique = unique_classification_rows(rows, normalize=lambda value: value)
        self.assertEqual(unique, (rows[0], rows[2]))

    def test_unusable_returned_rows_never_open_new_paid_fallback(self):
        source, fetch, build = Mock(), Mock(), Mock()
        result = subject_dofollow(source, (), SUBJECT, 100, Scratch(),
                                 fetch=fetch, build_sample=build, allow_fallback=False)
        self.assertFalse(result["available"])
        self.assertIsNone(result["dofollow_count"])
        source.dofollow_sample.assert_not_called()
        fetch.assert_not_called()
        build.assert_not_called()


if __name__ == "__main__":
    unittest.main()
