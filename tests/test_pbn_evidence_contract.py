"""Offline contract falsifiers; unittest also runs without pytest installed.

The labelled cases are synthetic feature tests, not independent PBN gold data.
"""

from copy import deepcopy
import hashlib
import itertools
import json
from pathlib import Path
import unittest

from linkscope.modules.pbn_evidence import (
    FEATURE_ORDER, PROFILE, bind_pbn_evidence, build_pbn_evidence,
    retained_vendor_observations, _time,
)
from linkscope.modules.classify_rules import compute_pbn_score


NOW = "2026-10-06T12:00:00Z"
EXPIRY = "2026-10-07T12:00:00Z"
RUN = "synthetic-pbn-contract"
SUBJECT = "client.example"
METHODS = {
    "traffic_domain": "domain_traffic_metric", "positions": "page_organic_positions",
    "ip_identity": "address_scope_review", "whois_identity": "registrant_review",
    "analytics_identity": "tracking_account_review", "cms_identity": "cms_configuration_compare",
    "thin_templated_content": "content_compare", "no_social_no_brand_search": "social_and_brand_review",
    "cross_linking": "outlink_graph_review",
}


def token(value):
    return hashlib.sha256(value.encode()).hexdigest()


def donor(name="alpha.example", **changes):
    return {"url_from": "https://" + name + "/page", "root_name_source": name,
            "domain_rating_source": 60, "is_content": False, "is_spam": False, **changes}


def profile(rows=None, **changes):
    return {"domain": SUBJECT, "produced_at": NOW,
            "donors": [donor(), donor("beta.example")] if rows is None else rows, **changes}


def observation(index, feature, value, *, subject=SUBJECT, state="observed", **proof_changes):
    proof = {"kind": "reviewed_offline", "method": METHODS[feature],
             "artifact_sha256": token("synthetic artifact: " + feature), "capture_id": "capture-1",
             "observed_at": NOW, "valid_until": EXPIRY, "complete": True, **proof_changes}
    return {"subject_domain": subject, "row_index": index, "feature": feature,
            "state": state, "value": value, "provenance": proof}


def identity(scope, name="synthetic-owner"):
    return {"sha256": token(name), "scope": scope}


def sufficient(index):
    return [observation(index, "traffic_domain", 0),
            observation(index, "whois_identity", identity("registrant")),
            observation(index, "analytics_identity", identity("owner_account")),
            observation(index, "thin_templated_content", True)]


def bound(source, records=(), *, now=NOW, subject_domain=None, captured_at=NOW):
    packet = build_pbn_evidence(source, run_id=RUN, captured_at=captured_at,
                                observations=records, subject_domain=subject_domain)
    binding = bind_pbn_evidence(source, packet, run_id=RUN, now=now,
                                resolve_donor=lambda row: row["root_name_source"], subject_domain=subject_domain)
    return packet, binding


def features(binding, source, domain="alpha.example", subject=SUBJECT):
    rows = source["donors"] if "donors" in source else source["client"]["donors"]
    group = [r for r in rows if r["root_name_source"] == domain and r.get("is_lost") is not True]
    return binding.donor_features(subject, domain, group)


class PbnEvidenceContractTests(unittest.TestCase):
    def test_published_integer_fields_accept_integral_json_numbers_without_rehashing(self):
        from jsonschema import Draft202012Validator

        source = profile()
        packet, _ = bound(source, [observation(0, "traffic_domain", 0), observation(0, "positions", 1)])
        schema = json.loads((Path(__file__).resolve().parents[1] / "design/schemas/pbn-evidence-v1.schema.json").read_text())
        candidate = deepcopy(packet)
        candidate["contract"]["version"] = 1.0
        candidate["cost"] = {"additional_calls": 0.0, "additional_units": 0.0}
        for record in candidate["observations"]:
            record["row_index"] = 0.0
        candidate["observations"][1]["value"] = 1.0
        before = deepcopy(candidate)
        Draft202012Validator(schema).validate(candidate)  # Numeric schema boundary only.
        binding = bind_pbn_evidence(source, candidate, run_id=RUN, now=NOW,
                                    resolve_donor=lambda row: row["root_name_source"])
        self.assertEqual(features(binding, source)["positions"], 1)
        trace = binding.donor_diagnostics(SUBJECT, "alpha.example")["features"]["positions"]["observations"][0]
        self.assertIs(type(trace["row_index"]), float)
        self.assertIs(type(trace["value"]), float)
        self.assertEqual(candidate, before)
        self.assertEqual(candidate["source_sha256"], packet["source_sha256"])
        self.assertEqual(candidate["profile"], PROFILE)
        self.assertEqual(trace["row_sha256"], packet["observations"][1]["row_sha256"])
        self.assertEqual(trace["provenance"]["artifact_sha256"], packet["observations"][1]["provenance"]["artifact_sha256"])
        built, _ = bound(source, [observation(0.0, "positions", 0.0)])
        self.assertIs(type(built["observations"][0]["row_index"]), float)

    def test_integral_number_spellings_do_not_create_false_observation_conflicts(self):
        source = profile()
        for feature in ("positions", "traffic_domain"):
            with self.subTest(feature=feature):
                _, binding = bound(source, [observation(0, feature, 0), observation(0, feature, 0.0)])
                detail = binding.donor_diagnostics(SUBJECT, "alpha.example")["features"][feature]
                self.assertEqual(detail["state"], "observed")
                self.assertEqual([type(r["value"]) for r in detail["observations"]], [int, float])

    def test_integer_boundaries_refuse_boolean_fraction_and_nonfinite_aliases(self):
        source = profile()
        packet, _ = bound(source, [observation(0, "positions", 0)])
        for value in (True, False, .5, -1, float("inf"), float("nan"), "0"):
            mutations = (
                lambda p: p["contract"].update(version=value),
                lambda p: p["cost"].update(additional_calls=value),
                lambda p: p["cost"].update(additional_units=value),
                lambda p: p["observations"][0].update(row_index=value),
                lambda p: p["observations"][0].update(value=value),
            )
            for index, mutate in enumerate(mutations):
                candidate = deepcopy(packet)
                mutate(candidate)
                with self.subTest(value=value, field=index), self.assertRaises(ValueError):
                    bind_pbn_evidence(source, candidate, run_id=RUN, now=NOW,
                                      resolve_donor=lambda row: row["root_name_source"])

    def test_runtime_calendar_validation_is_exercised_without_optional_schema_checker(self):
        for value in ("2026-02-30T12:00:00Z", "2026-13-01T12:00:00Z", "2026-10-06T24:00:00Z",
                      "2026-10-06T12:00:00+24:00", "2026-10-06T12:00:00+00:60",
                      "2026-10-06T12:00:00-01:99", "2026-10-06T12:00:00", "2026-10-06 12:00:00Z"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "invalid_time"):
                _time(value)
            source = profile()
            packet, _ = bound(source, [observation(0, "positions", 0)])
            for name in ("captured_at", "observed_at", "valid_until"):
                candidate = deepcopy(packet)
                if name == "captured_at":
                    candidate[name] = value
                else:
                    candidate["observations"][0]["provenance"][name] = value
                with self.subTest(value=value, field=name), self.assertRaisesRegex(ValueError, "invalid_time"):
                    bind_pbn_evidence(source, candidate, run_id=RUN, now=NOW,
                                      resolve_donor=lambda row: row["root_name_source"])
        self.assertEqual(_time("2024-02-29T12:00:00Z").day, 29)

    def test_sufficient_bound_evidence_reaches_unchanged_auto_threshold(self):
        source = profile()
        _, binding = bound(source, sufficient(0) + sufficient(1))
        self.assertEqual(compute_pbn_score(features(binding, source))[0], 0.60)
        self.assertEqual(binding.donor_diagnostics(SUBJECT, "alpha.example")["terms"]["whois_registrant_cluster"]["matched_donors"], 2)

    def test_sufficient_network_content_without_traffic_is_also_reachable(self):
        source = profile()
        records = []
        for index in range(2):
            for feature, scope in (("ip_identity", "dedicated"), ("whois_identity", "registrant"),
                                   ("analytics_identity", "owner_account"), ("cms_identity", "specific_configuration")):
                records.append(observation(index, feature, identity(scope)))
            records.append(observation(index, "thin_templated_content", True))
        _, binding = bound(source, records)
        self.assertNotIn("traffic_domain", features(binding, source))
        self.assertEqual(compute_pbn_score(features(binding, source))[0], 0.60)

    def test_missing_null_empty_partial_and_real_zero_are_distinct(self):
        source = profile()
        for state in ("missing", "null", "empty", "unavailable", "partial"):
            with self.subTest(state=state):
                _, binding = bound(source, [observation(0, "traffic_domain", None, state=state)])
                self.assertNotIn("traffic_domain", features(binding, source))
                detail = binding.donor_diagnostics(SUBJECT, "alpha.example")["features"]["traffic_domain"]
                self.assertEqual(detail["state"], state)
                self.assertEqual(compute_pbn_score(features(binding, source))[0], 0)
        _, binding = bound(source, [observation(0, "traffic_domain", 0)])
        self.assertEqual(features(binding, source)["traffic_domain"], 0)
        self.assertEqual(compute_pbn_score(features(binding, source))[0], 0.30)

    def test_review_floor_and_numeric_boundaries(self):
        for traffic, expected in ((0, .4), (1, .25), (10, .25), (10.0001, .1)):
            with self.subTest(traffic=traffic):
                source = profile()
                _, binding = bound(source, [observation(0, "traffic_domain", traffic),
                                            observation(0, "thin_templated_content", True)])
                self.assertEqual(compute_pbn_score(features(binding, source))[0], expected)
        source = profile([donor(domain_rating_source=49.999)])
        _, binding = bound(source, [observation(0, "traffic_domain", 0)])
        self.assertEqual(compute_pbn_score(features(binding, source))[0], 0)

    def test_negative_observations_are_inspectable_without_becoming_missing(self):
        source = profile()
        _, binding = bound(source, [observation(0, "traffic_domain", 500),
                                    observation(0, "thin_templated_content", False)])
        result = features(binding, source)
        self.assertEqual(compute_pbn_score(result)[0], 0)
        self.assertIs(result["thin_templated_content"], False)
        diagnostics = binding.donor_diagnostics(SUBJECT, "alpha.example")
        self.assertEqual(diagnostics["terms"]["high_DR_zero_traffic"]["state"], "observed")
        self.assertIs(diagnostics["terms"]["thin_templated_content"]["signal"], False)
        self.assertEqual(diagnostics["negative_scope"], "observed_term_only")

    def test_spam_class_c_generic_cms_and_unbound_flags_cannot_supply_features(self):
        source = profile([donor(name, is_spam=True, class_c=7, powered_by=["WordPress"],
                                traffic_domain=0, thin_templated_content=True, whois_registrant_cluster=True)
                          for name in ("alpha.example", "beta.example")])
        _, binding = bound(source)
        self.assertEqual(compute_pbn_score(features(binding, source))[0], 0)
        for feature, scope in (("ip_identity", "shared_service"), ("whois_identity", "privacy_proxy"),
                               ("cms_identity", "generic"), ("analytics_identity", "unknown")):
            with self.subTest(feature=feature):
                _, binding = bound(source, [observation(i, feature, identity(scope)) for i in range(2)])
                self.assertEqual(compute_pbn_score(features(binding, source))[0], 0)
                self.assertEqual(binding.donor_diagnostics(SUBJECT, "alpha.example")["features"][feature]["state"], "unavailable")

    def test_conflicting_qualification_cannot_hide_behind_positive_cluster(self):
        source = profile()
        records = [observation(i, "ip_identity", identity("dedicated")) for i in range(2)]
        records.append(observation(0, "ip_identity", identity("shared_service"), artifact_sha256=token("counterevidence")))
        _, binding = bound(source, records)
        self.assertNotIn("shared_ip_cclass_cluster", features(binding, source))
        detail = binding.donor_diagnostics(SUBJECT, "alpha.example")["features"]["ip_identity"]
        self.assertEqual(detail["state"], "conflict")
        self.assertEqual(len(detail["observations"]), 2)
        self.assertIn(token("counterevidence"), detail["artifact_sha256"])
        self.assertEqual(detail["contributing_row_sha256"], [])

    def test_disagreeing_numeric_boolean_and_raw_dr_are_not_cherry_picked(self):
        for feature, values in (("traffic_domain", (0, 10)), ("thin_templated_content", (True, False))):
            with self.subTest(feature=feature):
                source = profile()
                _, binding = bound(source, [observation(0, feature, value) for value in values])
                self.assertNotIn(feature, features(binding, source))
                self.assertEqual(binding.donor_diagnostics(SUBJECT, "alpha.example")["features"][feature]["state"], "conflict")
        source = profile([donor(), donor(url_from="https://alpha.example/another", domain_rating_source=20)])
        _, binding = bound(source, [observation(0, "traffic_domain", 0)])
        self.assertNotIn("domain_rating_source", features(binding, source))

    def test_raw_dr_and_traffic_require_a_same_row_pair(self):
        other = donor(url_from="https://alpha.example/another")
        del other["domain_rating_source"]
        source = profile([donor(), other])
        _, binding = bound(source, [observation(1, "traffic_domain", 0)])
        self.assertEqual(compute_pbn_score(features(binding, source))[0], 0)
        self.assertEqual(features(binding, source)["traffic_domain"], 0)
        detail = binding.donor_diagnostics(SUBJECT, "alpha.example")
        self.assertEqual(detail["features"]["domain_rating_source"]["state"], "observed")
        self.assertEqual(detail["terms"]["high_DR_zero_traffic"]["reason"], "no_row_bound_dr_traffic_pair")
        for invalid in (100.001, 200):
            with self.subTest(invalid=invalid):
                source["donors"][1]["domain_rating_source"] = invalid
                _, binding = bound(source, [observation(1, "traffic_domain", 0)])
                self.assertEqual(compute_pbn_score(features(binding, source))[0], 0)

    def test_conflicting_or_partial_positions_cannot_increase_pbn_score(self):
        source = profile()
        records = sufficient(0) + sufficient(1) + [observation(0, "positions", 1)]
        _, binding = bound(source, records)
        previous = compute_pbn_score(features(binding, source))[0]
        self.assertEqual(previous, .555)
        for counterevidence in (observation(0, "positions", 0), observation(0, "positions", 0, complete=False)):
            with self.subTest(complete=counterevidence["provenance"]["complete"]):
                _, binding = bound(source, records + [counterevidence])
                self.assertLessEqual(compute_pbn_score(features(binding, source))[0], previous)
                self.assertEqual(binding.donor_diagnostics(SUBJECT, "alpha.example")["terms"]["high_DR_zero_traffic"]["reason"], "paired_positions_withheld")

    def test_partial_counterevidence_vetoes_and_expired_counterevidence_remains_visible(self):
        source = profile()
        positive = observation(0, "traffic_domain", 0)
        partial = observation(0, "traffic_domain", 100, complete=False)
        _, binding = bound(source, [positive, partial])
        self.assertNotIn("traffic_domain", features(binding, source))
        self.assertEqual(binding.donor_diagnostics(SUBJECT, "alpha.example")["features"]["traffic_domain"]["state"], "conflict")
        expired = observation(0, "traffic_domain", 100, observed_at="2026-09-30T12:00:00Z", valid_until="2026-10-01T12:00:00Z")
        _, binding = bound(source, [positive, expired])
        self.assertEqual(features(binding, source)["traffic_domain"], 0)
        detail = binding.donor_diagnostics(SUBJECT, "alpha.example")["features"]["traffic_domain"]
        self.assertEqual(len(detail["observations"]), 2)
        self.assertIn("stale", detail["ignored_reasons"])

    def test_nonrepresentative_row_features_survive_and_lost_rows_do_not(self):
        source = profile([donor(is_content=True, is_dofollow=True),
                          donor(url_from="https://alpha.example/second"), donor("beta.example")])
        _, binding = bound(source, sufficient(1) + sufficient(2))
        self.assertEqual(compute_pbn_score(features(binding, source))[0], .60)
        source["donors"][1]["is_lost"] = True
        _, binding = bound(source, sufficient(1) + sufficient(2))
        self.assertEqual(compute_pbn_score(features(binding, source))[0], 0)
        self.assertEqual(binding.donor_diagnostics(SUBJECT, "alpha.example")["ignored_nonlive_observations"], 4)

    def test_duplicate_rows_cannot_make_a_network_and_group_multiplicity_is_bound(self):
        row = donor()
        source = profile([row, deepcopy(row)])
        _, binding = bound(source, [observation(i, "whois_identity", identity("registrant")) for i in range(2)])
        self.assertIs(features(binding, source)["whois_registrant_cluster"], False)
        with self.assertRaisesRegex(ValueError, "group_mismatch"):
            binding.donor_features(SUBJECT, "alpha.example", [row])

    def test_network_does_not_cross_subject_or_capture_identity(self):
        source = {"client": profile([donor()]), "competitors": [profile([donor("beta.example")], domain="rival.example")]}
        records = [observation(0, "whois_identity", identity("registrant")),
                   observation(0, "whois_identity", identity("registrant"), subject="rival.example")]
        _, binding = bound(source, records)
        self.assertIs(features(binding, source)["whois_registrant_cluster"], False)
        source = profile()
        records = [observation(0, "whois_identity", identity("registrant")),
                   observation(1, "whois_identity", identity("registrant"), capture_id="capture-2")]
        _, binding = bound(source, records)
        self.assertIs(features(binding, source)["whois_registrant_cluster"], False)

    def test_freshness_exact_expiry_and_seven_day_boundaries(self):
        source = profile()
        record = observation(0, "traffic_domain", 0, valid_until="2026-10-13T12:00:00Z")
        _, binding = bound(source, [record], now="2026-10-13T11:59:59Z")
        self.assertEqual(features(binding, source)["traffic_domain"], 0)
        _, binding = bound(source, [record], now="2026-10-13T12:00:00Z")
        self.assertNotIn("traffic_domain", features(binding, source))
        detail = binding.donor_diagnostics(SUBJECT, "alpha.example")["features"]["traffic_domain"]
        self.assertIn(token("synthetic artifact: traffic_domain"), detail["artifact_sha256"])
        with self.assertRaisesRegex(ValueError, "expiry_bound"):
            bound(source, [observation(0, "traffic_domain", 0, valid_until="2026-10-13T12:00:01Z")])

    def test_new_wrapper_cannot_refresh_old_raw_and_partial_is_not_observed(self):
        source = profile(produced_at="2026-09-01T00:00:00Z")
        _, binding = bound(source, sufficient(0) + sufficient(1))
        self.assertEqual(compute_pbn_score(features(binding, source))[0], 0)
        self.assertEqual(binding.donor_diagnostics(SUBJECT, "alpha.example")["features"]["domain_rating_source"]["reason"], "stale_source")
        source = profile()
        _, binding = bound(source, [observation(0, "traffic_domain", 0, complete=False)])
        self.assertNotIn("traffic_domain", features(binding, source))
        self.assertEqual(binding.donor_diagnostics(SUBJECT, "alpha.example")["features"]["traffic_domain"]["state"], "partial")

    def test_binding_rejects_source_run_subject_row_and_profile_mutations(self):
        source = profile()
        packet, _ = bound(source, [observation(0, "traffic_domain", 0)])
        mutations = (
            lambda p: p.update(run_id="wrong-run"),
            lambda p: p.update(source_sha256="0" * 64),
            lambda p: p["observations"][0].update(subject_domain="rival.example"),
            lambda p: p["observations"][0].update(row_index=1),
            lambda p: p["observations"][0].update(row_sha256="0" * 64),
            lambda p: p["profile"]["feature_order"].reverse(),
            lambda p: p["contract"].update(version=True),
            lambda p: p["cost"].update(additional_calls=False),
        )
        for mutation in mutations:
            candidate = deepcopy(packet)
            mutation(candidate)
            with self.subTest(mutation=mutations.index(mutation)), self.assertRaises(ValueError):
                bind_pbn_evidence(source, candidate, run_id=RUN, now=NOW, resolve_donor=lambda r: r["root_name_source"])
        source["donors"][0]["is_spam"] = True
        with self.assertRaisesRegex(ValueError, "source_mismatch"):
            bind_pbn_evidence(source, packet, run_id=RUN, now=NOW, resolve_donor=lambda r: r["root_name_source"])

    def test_invalid_numbers_and_unavailable_values_refuse(self):
        for value in (True, False, -1, float("inf"), float("nan"), "0"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                bound(profile(), [observation(0, "traffic_domain", value)])
        with self.assertRaisesRegex(ValueError, "unavailable_value"):
            bound(profile(), [observation(0, "traffic_domain", 0, state="missing")])
        for observed, expiry in (("0001-01-01T00:00:00+23:59", EXPIRY),
                                 ("9999-12-30T00:00:00Z", "9999-12-31T00:00:00Z")):
            with self.subTest(observed=observed):
                if observed.startswith("0001"):
                    with self.assertRaisesRegex(ValueError, "pbn_evidence:"):
                        bound(profile(), [observation(0, "traffic_domain", 0, observed_at=observed, valid_until=expiry)])
                else:
                    _, binding = bound(profile(), [observation(0, "traffic_domain", 0, observed_at=observed, valid_until=expiry)])
                    self.assertNotIn("traffic_domain", features(binding, profile()))

    def test_permutation_preserves_results_only_after_correct_rebinding(self):
        original = profile()
        packet, baseline = bound(original, sufficient(0) + sufficient(1))
        for order in itertools.permutations(range(2)):
            source = profile([original["donors"][i] for i in order])
            records = sum((sufficient(order.index(i)) for i in range(2)), [])
            _, binding = bound(source, records)
            self.assertEqual(compute_pbn_score(features(binding, source)), compute_pbn_score(features(baseline, original)))
            if order != (0, 1):
                with self.assertRaisesRegex(ValueError, "source_mismatch"):
                    bind_pbn_evidence(source, packet, run_id=RUN, now=NOW, resolve_donor=lambda r: r["root_name_source"])

    def test_donor_list_support_copy_isolation_and_100_donor_bound(self):
        rows = [donor()]
        original = deepcopy(rows)
        _, binding = bound(rows, [observation(0, "traffic_domain", 0)], subject_domain=SUBJECT)
        result = binding.donor_features(SUBJECT, "alpha.example", rows)
        result["traffic_domain"] = 999
        self.assertEqual(binding.donor_features(SUBJECT, "alpha.example", rows)["traffic_domain"], 0)
        self.assertEqual(rows, original)
        bound(profile([donor(f"d{i}.example") for i in range(100)]))
        with self.assertRaisesRegex(ValueError, "donor_bound"):
            bound(profile([donor(f"d{i}.example") for i in range(101)]))

    def test_retained_vendor_import_preserves_zero_and_missing_without_page_alias(self):
        source = profile()
        retained = [dict(source["donors"][0], url_to="https://client.example/page", traffic_domain=0, positions=0),
                    dict(source["donors"][1], traffic=0, ip_source="192.0.2.1", class_c=0)]
        records = retained_vendor_observations(source, retained, subject_domain=SUBJECT,
                                               capture_id="vendor-fixture", observed_at=NOW, valid_until=EXPIRY, complete=True)
        _, binding = bound(source, records)
        self.assertEqual(features(binding, source)["traffic_domain"], 0)
        self.assertNotIn("traffic_domain", features(binding, source, "beta.example"))
        self.assertNotIn("shared_ip_cclass_cluster", features(binding, source, "beta.example"))

    def test_retained_vendor_import_refuses_ambiguity_mismatch_lost_and_wrong_subject(self):
        source = profile()
        valid = dict(source["donors"][0], traffic_domain=0)
        for rows in ([valid, dict(valid, url_to="https://client.example/other")],
                     [dict(valid, domain_rating_source=59)], [dict(valid, is_lost=True)],
                     [dict(valid, url_to="https://rival.example/page")]):
            with self.subTest(rows=len(rows)), self.assertRaises(ValueError):
                retained_vendor_observations(source, rows, subject_domain=SUBJECT, capture_id="fixture",
                                             observed_at=NOW, valid_until=EXPIRY, complete=True)

    def test_schema_constants_bind_contract_profile_and_all_feature_names(self):
        schema = json.loads((Path(__file__).resolve().parents[1] / "design/schemas/pbn-evidence-v1.schema.json").read_text())
        self.assertEqual(schema["properties"]["profile"]["const"], PROFILE)
        self.assertEqual(schema["$defs"]["observation"]["properties"]["feature"]["enum"], list(FEATURE_ORDER))
        self.assertIs(schema["additionalProperties"], False)


if __name__ == "__main__":
    unittest.main()
