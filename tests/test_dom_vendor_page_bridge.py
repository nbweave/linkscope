# -*- coding: utf-8 -*-
"""Offline falsifiers for the optional deterministic vendor/DOM bridge.

The synthetic provenance tests deliberately inject the parser/ASCII-encoding boundary and test
the real categorizer, context, session binding and final admission. The separate
HTML test uses the real bounded parser only when html5lib is already installed.
No test opens a transport or treats synthetic expectations as measured accuracy.
"""

from __future__ import annotations

import copy
from copy import deepcopy
import importlib.util
import json
import threading
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from linkscope.pagereads import dom_reading
from linkscope.pagereads.reading_context import context_sha256, reading_context
from linkscope.pagereads.vendor_page_context import (
    VENDOR_BASIS, build_vendor_page_context, row_sha256,
)
from linkscope.pipeline.donor_read_plan import POLICY, eligible_order, policy_sha256, sample_sha256
from linkscope.pipeline.donor_reads import DonorReadSession
from linkscope.pipeline.donor_reads_record import (
    _classify_key, admitted_page_evidence, vendor_context_for_row, vendor_page_context_from_receipt,
)
from linkscope.sources.classification_profiles import resolve_classification_profile
from linkscope.sources.vendor_link_context import response_receipt

SUBJECT = "client.example"
PAGE = "https://publisher.example/story"
TARGET = "https://client.example/services"
OTHER_TARGET = "https://client.example/other"
BODY = b"<!doctype html><html><body>synthetic parser-boundary capture</body></html>"
RUN = "dom-bridge-offline"


def donor(**changes):
    row = {"url_from": PAGE, "root_name_source": "publisher.example", "is_content": False,
           "is_spam": False, "page_type_source": "/Article", "url_to": TARGET}
    row.update(changes)
    return row


def found(*, roles=("editorial",), schema=(), partial=False, target=TARGET):
    occurrences = [{"target": target, "via": "href", "nearest_roles": [role], "outer_roles": [],
                    "unlabelled_regions_between": 0, "context": []} for role in roles]
    preorders = [5 + n for n in range(len(occurrences))]
    anchors = [{"kind": "exact", "occurrence": n, "additional": None, "preorder": p,
                "key": target, "url": target} for n, p in enumerate(preorders)]
    if partial:
        anchors.append({"kind": "unreadable", "occurrence": None, "additional": None,
                        "preorder": 19, "key": None, "url": None})
    return {"status": "found", "truncated": False, "matches": len(occurrences), "occurrences": occurrences,
            "page": {"schema_types": list(schema)}, "dom_provenance": {
                "version": 1, "html5lib": "1.1", "occurrence_preorder": preorders,
                "additional_occurrences": [], "additional_preorder": [], "additional_matches": 0,
                "subject_anchors": anchors, "subject_anchors_total": len(anchors),
                "subject_anchors_capped": False, "elements": 30, "base": {"href": None, "fallback": False},
                "encoding": "utf-8"}}


def read(row=None, *, parsed=None, vendor=True, body=BODY, context=None):
    row = donor() if row is None else row
    if context is None and vendor:
        context = build_vendor_page_context(row, subject=SUBJECT, donor_index=0)
    with patch.object(dom_reading, "_parse", return_value=parsed or found()), \
            patch.object(dom_reading.evidence, "decide_encoding", return_value=("utf-8", "default", False)):
        return dom_reading.read_whole_document(body, row["url_from"], [row.get("url_to", TARGET)],
                                               subject=SUBJECT, final_url=row["url_from"], transport_encoding=None,
                                               left=lambda: 20, vendor_page_context=context)


def raw_document(rows):
    return {"run_id": RUN, "client": {"domain": SUBJECT, "donors": rows}, "competitors": []}


def result_for(row, reading):
    subjects = [(SUBJECT, [row])]
    chosen = eligible_order(SUBJECT, 0, [row])[0][0]
    saved = {"id": "r001", "j": 0, "subject": SUBJECT, "donor_index": 0, "rank": chosen.rank,
             "donor_domain": chosen.donor_domain, "outcome": reading["outcome"], "attempted": True,
             "capture_sha256": reading["capture_sha256"], "context_sha256": reading["context_sha256"],
             "dom_complete": reading["dom_complete"], "nodes": reading["nodes"], "charset": None,
             "final_key": row["url_from"]}
    if "vendor_page_context" in reading:
        saved["vendor_page_context"] = reading["vendor_page_context"]
    return {"status": "complete", "policy_id": POLICY["policy_id"], "policy_sha256": policy_sha256(),
            "sample_sha256": sample_sha256(subjects), "snapshots": [(SUBJECT, [json.dumps(row)])], "rows": [saved]}


def retained_receipt(source_rows):
    profile = resolve_classification_profile("vendor-context-v1")
    receipt = response_receipt({"backlinks": source_rows}, profile=profile, subject=SUBJECT, run_id=RUN,
                               endpoint="/v3/site-explorer/all-backlinks",
                               params={"select": ",".join(profile.fields), "history": "live", "limit": 100}, limit=100)
    raw_rows = [{name: value for name, value in kept["fields"].items() if value is not None}
                for kept in receipt["rows"]]
    return receipt, raw_rows


class ContextBoundaryTests(unittest.TestCase):
    def test_legacy_context_keeps_exact_shape_and_hash(self):
        expected = {"url_from": PAGE, "final_url": PAGE, "subject": SUBJECT,
                    "transport_encoding": None, "targets": [TARGET]}
        actual = reading_context(PAGE, PAGE, SUBJECT, None, [TARGET])
        self.assertEqual(actual, expected)
        self.assertEqual(context_sha256("ab" * 32, actual), context_sha256("ab" * 32, expected))

    def test_row_digest_is_order_independent_but_every_field_is_bound(self):
        original = donor()
        self.assertEqual(row_sha256(original), row_sha256(dict(reversed(list(original.items())))))
        for key, value in (("page_type_source", "/Listing/Business"), ("is_content", True),
                           ("url_to", OTHER_TARGET), ("is_spam", True), ("extra", None)):
            with self.subTest(key=key):
                self.assertNotEqual(row_sha256(original), row_sha256({**original, key: value}))

    def test_absent_null_empty_wrong_subject_and_lost_targets_never_bind(self):
        for updates in ({"url_to": None}, {"url_to": ""}, {"url_to": "https://rival.example/services"},
                        {"url_to": "https://client.example/?token=secret"}, {"is_lost": True},
                        {"is_redirect_lost": True}, {"page_type_source": None}, {"page_type_source": False}):
            with self.subTest(updates=updates):
                self.assertIsNone(build_vendor_page_context(donor(**updates), subject=SUBJECT, donor_index=0))
        row = donor()
        del row["url_to"]
        self.assertIsNone(build_vendor_page_context(row, subject=SUBJECT, donor_index=0))

    def test_unbound_string_and_wrong_reader_context_are_rejected_before_parse(self):
        base = build_vendor_page_context(donor(), subject=SUBJECT, donor_index=0)
        for context in ("/Article", {**base, "subject": "rival.example"},
                        {**base, "url_from": "https://publisher.example/other"},
                        {**base, "url_to": OTHER_TARGET}, {**base, "donor_index": True},
                        {**base, "source": {"kind": []}}):
            with self.subTest(context=context), patch.object(dom_reading, "_parse") as parse:
                answer = dom_reading.read_whole_document(BODY, PAGE, [TARGET], subject=SUBJECT, final_url=PAGE,
                                                         transport_encoding=None, left=lambda: 20,
                                                         vendor_page_context=context)
                self.assertEqual(answer["outcome"], "non_admissible:vendor_context_mismatch")
                self.assertFalse(answer["nodes"])
                parse.assert_not_called()


class CorroborationTests(unittest.TestCase):
    def test_exact_editorial_href_is_recovered_despite_vendor_placement_false(self):
        before, after = read(vendor=False), read()
        self.assertEqual(before["nodes"][0]["reading"], "unknown")
        self.assertEqual(after["nodes"][0]["reading"], "articles")
        self.assertEqual(after["nodes"][0]["verdict"], "admitted:whole")
        self.assertIn("vendor_placement:disagrees_with_dom", after["nodes"][0]["basis"])
        self.assertFalse(after["vendor_page_context"]["is_content"])
        self.assertEqual(after["vendor_page_context"]["page_type_source"], "/Article")

    def test_reviewed_listing_type_requires_an_actual_listing_location(self):
        row = donor(page_type_source="/Listing/Business")
        self.assertEqual(read(row, parsed=found(roles=("listing",)))["nodes"][0]["reading"], "submits")
        self.assertEqual(read(row, parsed=found())["nodes"][0]["reading"], "unknown")

    def test_vendor_metadata_never_supplies_location(self):
        for role in ("unlocated", "widget", "profile"):
            with self.subTest(role=role):
                reading = read(parsed=found(roles=(role,)))
                self.assertNotEqual(reading["nodes"][0]["verdict"], "admitted:whole")
                self.assertFalse(admitted_page_evidence(result_for(donor(), reading), raw_document([donor()]))[0])

    def test_unreviewed_or_wiki_page_type_does_not_corroborate_editorial(self):
        for page_type in ("/Article/Wiki", "/Article/Invented", "/Listing/Product", "/Core"):
            with self.subTest(page_type=page_type):
                self.assertEqual(read(donor(page_type_source=page_type))["nodes"][0]["reading"], "unknown")

    def test_schema_and_vendor_conflict_remains_inspectable_and_unadmitted(self):
        reading = read(parsed=found(schema=("profilepage",)))
        self.assertEqual(reading["nodes"][0]["conflicts"], ["editorial", "profile"])
        self.assertIn("page_signals_disagree", reading["nodes"][0]["basis"])
        self.assertFalse(admitted_page_evidence(result_for(donor(), reading), raw_document([donor()]))[0])

    def test_editorial_and_widget_occurrences_of_same_target_do_not_promote_one_side(self):
        reading = read(parsed=found(roles=("editorial", "widget")))
        self.assertTrue(all(node["reading"] == "unknown" for node in reading["nodes"]))
        self.assertTrue(all(node["conflicts"] == ["editorial", "widget"] for node in reading["nodes"]))
        self.assertFalse(admitted_page_evidence(result_for(donor(), reading), raw_document([donor()]))[0])

    def test_partial_dom_cannot_promote_vendor_assisted_article(self):
        reading = read(parsed=found(partial=True))
        self.assertEqual(reading["outcome"], "read_partial")
        self.assertEqual(reading["nodes"][0]["verdict"], "needs_whole_page")
        self.assertFalse(admitted_page_evidence(result_for(donor(), reading), raw_document([donor()]))[0])

    def test_other_exact_subject_href_does_not_inherit_vendor_type(self):
        parsed = found(target=OTHER_TARGET)
        prov = parsed["dom_provenance"]
        prov["additional_occurrences"] = parsed.pop("occurrences")
        parsed.update(occurrences=[], matches=0, status="absent")
        prov["additional_preorder"], prov["occurrence_preorder"] = prov["occurrence_preorder"], []
        prov["additional_matches"] = 1
        prov["subject_anchors"][0].update(occurrence=None, additional=0)
        reading = read(parsed=parsed)
        self.assertEqual(reading["links"][0]["reason"], "link_absent_in_document")
        self.assertEqual(reading["nodes"][0]["reading"], "unknown")
        self.assertNotIn(VENDOR_BASIS, reading["nodes"][0]["basis"])

    @unittest.skipUnless(importlib.util.find_spec("html5lib"), "existing html5lib runtime unavailable")
    def test_real_html_parser_observes_the_current_target_location(self):
        body = f'<html><body><div class="entry-content"><p>Read <a href="{TARGET}">this</a>.</p></div></body></html>'.encode()
        context = build_vendor_page_context(donor(), subject=SUBJECT, donor_index=0)
        reading = dom_reading.read_whole_document(body, PAGE, [TARGET], subject=SUBJECT, final_url=PAGE,
                                                 transport_encoding=None, left=lambda: 20, vendor_page_context=context)
        self.assertEqual(reading["outcome"], "read_whole")
        self.assertEqual(reading["nodes"][0]["reading"], "articles")


class FinalAdmissionTests(unittest.TestCase):
    def test_stale_capture_wrong_row_and_changed_metadata_fail_closed(self):
        row = donor()
        result = result_for(row, read(row))
        self.assertTrue(admitted_page_evidence(result, raw_document([row]))[0])
        mutations = (("capture_sha256", "01" * 32), ("context_sha256", "02" * 32),
                     ("donor_index", 1), ("subject", "rival.example"), ("charset", "windows-1252"),
                     ("final_key", "https://publisher.example/other"))
        for key, value in mutations:
            altered = copy.deepcopy(result)
            altered["rows"][0][key] = value
            with self.subTest(key=key):
                self.assertFalse(admitted_page_evidence(altered, raw_document([row]))[0])
        for key, value in (("is_content", True), ("page_type_source", "/Listing/Business"), ("url_to", OTHER_TARGET)):
            altered = copy.deepcopy(result)
            changed = {**row, key: value}
            altered["snapshots"] = [(SUBJECT, [json.dumps(changed)])]
            altered["sample_sha256"] = sample_sha256([(SUBJECT, [changed])])
            with self.subTest(source_field=key):
                self.assertFalse(admitted_page_evidence(altered, raw_document([changed]))[0])

    def test_removing_context_or_rebinding_marker_to_additional_href_is_refused(self):
        row = donor()
        result = result_for(row, read(row))
        del result["rows"][0]["vendor_page_context"]
        legacy = reading_context(PAGE, PAGE, SUBJECT, None, [TARGET])
        result["rows"][0]["context_sha256"] = context_sha256(result["rows"][0]["capture_sha256"], legacy)
        self.assertFalse(admitted_page_evidence(result, raw_document([row]))[0])
        result = result_for(row, read(row))
        result["rows"][0]["nodes"][0].update(link="additional", link_key=OTHER_TARGET)
        self.assertFalse(admitted_page_evidence(result, raw_document([row]))[0])

    def test_rehashed_bool_numeric_aliases_do_not_pass_final_context_validation(self):
        row = donor()
        for key, value in (("version", True), ("donor_index", False), ("is_content", 0)):
            result = result_for(row, read(row))
            saved = result["rows"][0]
            saved["vendor_page_context"][key] = value
            context = reading_context(PAGE, PAGE, SUBJECT, None, [TARGET],
                                      vendor_page_context=saved["vendor_page_context"])
            saved["context_sha256"] = context_sha256(saved["capture_sha256"], context)
            with self.subTest(key=key):
                self.assertFalse(admitted_page_evidence(result, raw_document([row]))[0])

    def test_exact_selected_row_survives_first_lost_row_and_distinct_platform_tenant(self):
        rows = [donor(url_from="https://first.blogspot.com/a", root_name_source="blogspot.com", is_lost=True),
                donor(url_from="https://second.blogspot.com/b", root_name_source="blogspot.com")]
        selected = {"j": 0, "subject": SUBJECT, "donor_index": 1, "donor_domain": "blogspot.com"}
        self.assertEqual(_classify_key(raw_document(rows), selected), (SUBJECT, "second.blogspot.com"))
        selected["donor_index"] = 0
        self.assertIsNone(_classify_key(raw_document(rows), selected))

    def test_bridge_changes_primary_without_changing_vendor_placement_or_spam(self):
        from linkscope.modules.classify import classify

        row = donor()
        raw = raw_document([row])
        admitted = admitted_page_evidence(result_for(row, read(row)), raw)[0]
        before = classify(raw, run_id=RUN)["donors"][0]
        after = classify(raw, run_id=RUN, page_evidence=admitted)["donors"][0]
        self.assertEqual(before["primary_category"], "other")
        self.assertEqual(after["primary_category"], "articles")
        for name in ("is_spam", "placement", "pbn_score", "subject_domain", "donor_domain"):
            self.assertEqual(before[name], after[name])


class RetainedReceiptTests(unittest.TestCase):
    def test_receipt_supplies_target_without_altering_raw_rows(self):
        receipt, raw_rows = retained_receipt([donor()])
        before = copy.deepcopy(raw_rows)
        context = vendor_page_context_from_receipt(receipt, raw_rows=raw_rows, subject=SUBJECT, donor_index=0, run_id=RUN)
        self.assertIsNotNone(context)
        self.assertNotIn("url_to", raw_rows[0])
        self.assertEqual(raw_rows, before)
        self.assertEqual(context["url_to"], TARGET)
        self.assertEqual(context["row_sha256"], row_sha256(raw_rows[0]))
        reading = read(raw_rows[0], context=context)
        result, raw = result_for(raw_rows[0], reading), raw_document(raw_rows)
        self.assertTrue(admitted_page_evidence(result, raw, vendor_receipts=[receipt])[0])
        self.assertFalse(admitted_page_evidence(result, raw)[0])

    def test_receipt_wrong_run_order_subject_profile_and_target_are_refused(self):
        receipt, rows = retained_receipt([donor(), donor(url_from="https://second.example/story",
                                                       root_name_source="second.example", url_to=OTHER_TARGET)])
        for key, value in (("run_id", "earlier-run"), ("subject", "rival.example"),
                           ("profile_sha256", "12" * 32), ("received_rows", True)):
            altered = {**receipt, key: value}
            with self.subTest(key=key):
                self.assertIsNone(vendor_page_context_from_receipt(altered, raw_rows=rows, subject=SUBJECT,
                                                                    donor_index=0, run_id=RUN))
        self.assertIsNone(vendor_page_context_from_receipt(receipt, raw_rows=list(reversed(rows)), subject=SUBJECT,
                                                            donor_index=0, run_id=RUN))
        altered = copy.deepcopy(receipt)
        altered["rows"][0]["context"]["url_to"]["value"] = "https://rival.example/services"
        self.assertIsNone(vendor_page_context_from_receipt(altered, raw_rows=rows, subject=SUBJECT,
                                                            donor_index=0, run_id=RUN))

    def test_receipt_freshness_has_exact_future_and_seven_day_boundaries(self):
        receipt, rows = retained_receipt([donor()])
        captured = datetime.fromisoformat(receipt["collected_at"])
        for age, accepted in ((timedelta(microseconds=-1), False), (timedelta(0), True),
                              (timedelta(days=7, microseconds=-1), True), (timedelta(days=7), False)):
            observed_at = (captured + age).isoformat()
            with self.subTest(age=age):
                context = vendor_page_context_from_receipt(receipt, raw_rows=rows, subject=SUBJECT,
                                                           donor_index=0, run_id=RUN, observed_at=observed_at)
                self.assertEqual(context is not None, accepted)
        context = vendor_page_context_from_receipt(receipt, raw_rows=rows, subject=SUBJECT, donor_index=0, run_id=RUN)
        reading = read(rows[0], context=context)
        result = result_for(rows[0], reading)
        for delta in (timedelta(microseconds=-1), timedelta(days=7)):
            self.assertFalse(admitted_page_evidence(result, raw_document(rows), vendor_receipts=[receipt],
                                                    observed_at=(captured + delta).isoformat())[0])

    def test_raw_launch_time_is_not_mistaken_for_upper_capture_time(self):
        receipt, rows = retained_receipt([donor()])
        captured = datetime.fromisoformat(receipt["collected_at"])
        context = vendor_page_context_from_receipt(receipt, raw_rows=rows, subject=SUBJECT, donor_index=0, run_id=RUN)
        result = result_for(rows[0], read(rows[0], context=context))
        raw = {**raw_document(rows), "produced_at": (captured - timedelta(seconds=10)).isoformat()}
        observed = (captured + timedelta(seconds=10)).isoformat()
        self.assertTrue(admitted_page_evidence(result, raw, vendor_receipts=[receipt], observed_at=observed)[0])
        for produced in (captured - timedelta(days=7), captured + timedelta(minutes=1)):
            altered = {**raw, "produced_at": produced.isoformat()}
            self.assertFalse(admitted_page_evidence(result, altered, vendor_receipts=[receipt], observed_at=observed)[0])

    def test_bool_contract_version_cannot_alias_integer_version_one(self):
        receipt, rows = retained_receipt([donor()])
        receipt["contract"]["version"] = True
        self.assertIsNone(vendor_page_context_from_receipt(receipt, raw_rows=rows, subject=SUBJECT,
                                                            donor_index=0, run_id=RUN))

    def test_receipt_metadata_cannot_alias_boolean_or_coerce_other_types(self):
        receipt, rows = retained_receipt([donor(is_dofollow=True, powered_by=["WordPress"],
                                               domain_rating_source=30)])
        for name, value in (("is_spam", 0), ("is_content", 0.0), ("is_dofollow", 1),
                            ("powered_by", [False]), ("powered_by", "WordPress"),
                            ("domain_rating_source", True), ("page_type_source", False)):
            for side in ("receipt", "raw"):
                with self.subTest(name=name, value=value, side=side):
                    changed, actual = deepcopy(receipt), deepcopy(rows)
                    target = changed["rows"][0]["fields"] if side == "receipt" else actual[0]
                    target[name] = value
                    self.assertIsNone(vendor_page_context_from_receipt(
                        changed, raw_rows=actual, subject=SUBJECT, donor_index=0, run_id=RUN))

    def test_all_retained_context_rows_are_revalidated_before_target_admission(self):
        receipt, rows = retained_receipt([donor(), donor(url_from="https://publisher.example/second")])
        for mutate in (
            lambda r: r["rows"][1]["context"]["sides"]["left"].update(chars=True),
            lambda r: r["rows"][1]["context"].update(not_verified=[]),
            lambda r: r["rows"][1]["context"]["record_identity"].update(url_to=OTHER_TARGET),
            lambda r: r["rows"][1]["context"].update(extra=True),
            lambda r: r.update(extra=True),
        ):
            changed = deepcopy(receipt)
            mutate(changed)
            self.assertIsNone(vendor_page_context_from_receipt(
                changed, raw_rows=rows, subject=SUBJECT, donor_index=0, run_id=RUN))

    def test_identical_rows_with_identical_targets_preserve_exact_receipt_index(self):
        receipt, rows = retained_receipt([donor(), donor()])
        original = deepcopy(receipt)
        for index in range(2):
            context = vendor_page_context_from_receipt(receipt, raw_rows=rows, subject=SUBJECT,
                                                      donor_index=index, run_id=RUN)
            self.assertEqual(context["source"]["receipt_row"], index)
            self.assertEqual(context["source"]["receipt_sha256"], row_sha256(receipt))
        self.assertEqual(receipt, original)

    def test_conflicting_receipts_never_choose_first_target(self):
        first, rows = retained_receipt([donor()])
        second, same_rows = retained_receipt([donor(url_to=OTHER_TARGET)])
        self.assertEqual(rows, same_rows)
        for receipts in ([first, second], [second, first]):
            self.assertIsNone(vendor_context_for_row(rows[0], subject=SUBJECT, donor_index=0, raw_rows=rows,
                                                     vendor_receipts=receipts, run_id=RUN))

    def test_equal_projected_rows_with_different_targets_have_no_provable_assignment(self):
        receipt, rows = retained_receipt([donor(), donor(url_to=OTHER_TARGET)])
        self.assertEqual(rows[0], rows[1])
        for index in range(2):
            self.assertIsNone(vendor_page_context_from_receipt(receipt, raw_rows=rows, subject=SUBJECT,
                                                                donor_index=index, run_id=RUN))

    def test_malformed_retained_records_are_unavailable_instead_of_raising(self):
        receipt, rows = retained_receipt([donor()])
        for value in (None, 1, {}, {"fields": [], "context": None}):
            altered = {**receipt, "rows": [value]}
            self.assertIsNone(vendor_page_context_from_receipt(altered, raw_rows=rows, subject=SUBJECT,
                                                                donor_index=0, run_id=RUN))

    def test_session_rebuilds_receipt_context_and_does_not_accept_a_stale_reader(self):
        receipt, rows = retained_receipt([donor()])
        session = object.__new__(DonorReadSession)
        session._reader = None
        session._owned = None
        session._parsers = dom_reading.ParserOwner()
        session._approved = [SUBJECT]
        session._snapshots = [(SUBJECT, tuple(json.dumps(row) for row in rows))]
        session._vendor_receipts = [receipt]
        session._vendor_run_id = RUN
        session._vendor_observed_at = None
        session._cond = threading.Condition()
        session._reading = 0
        session.should_stop = lambda: False
        session.left = lambda: 20
        candidate = eligible_order(SUBJECT, 0, rows)[0][0]
        fetched = {"body": BODY, "final_url": PAGE, "charset": None}
        with patch.object(dom_reading, "_parse", return_value=found()), \
                patch.object(dom_reading.evidence, "decide_encoding", return_value=("utf-8", "default", False)):
            facts = session._read_page(candidate, fetched)
        self.assertEqual(facts["outcome"], "read_whole")
        self.assertEqual(facts["nodes"][0]["reading"], "articles")
        stale = read()
        session._reader = lambda *args, **kwargs: stale
        refused = session._read_page(candidate, fetched)
        self.assertEqual(refused["outcome"], "unavailable:reading_mismatch")
        self.assertFalse(refused["nodes"])


if __name__ == "__main__":
    unittest.main()
