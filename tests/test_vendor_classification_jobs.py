"""Offline job-protocol tests; synthetic worker events do not measure model speed."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from linkscope.pipeline import _vendor_classification_context as context
from linkscope.pipeline import _vendor_classification_jobs as jobs
from linkscope.pipeline import _vendor_classification_job_cli as cli


def receipt(subject="client.example", count=20, *, duplicate=False):
    source = dict(endpoint="https://synthetic.example/all-backlinks", collected_at="2026-10-06T00:00:00Z",
                  request_fingerprint=context.digest(subject))
    result = dict(contract={"id": "vendor-classification-response", "version": 1},
                  profile_id="vendor-context-v1", profile_sha256="a" * 64,
                  subject=subject, run_id="synthetic-jobs", **source,
                  outcome="rows" if count else "zero_rows", received_rows=count, rows=[])
    for index in range(count):
        donor_index = 0 if duplicate and index == count - 1 else index
        domain = "donor-%02d.example" % donor_index
        fields = dict(url_from="https://" + domain + "/story-" + str(index), root_name_source=domain,
                      is_content=False, link_type="text", is_dofollow=True,
                      page_type_source="/Article", page_category_source="/Business",
                      powered_by=["WordPress"], is_spam=index % 5 == 0, domain_rating_source=20)
        snippet = ("Synthetic retained editorial text. " + "x" * (index % 4 * 100)).strip()
        target = "https://" + subject + "/service"
        side = dict(field="snippet_left", status="present", text=snippet, chars=len(snippet), truncated=False)
        right = dict(field="snippet_right", status="missing", text=None, chars=0, truncated=False)
        retained = dict(kind="vendor_link_context_diagnostic", evidence_class="vendor_record_context",
                        not_verified=["current_href", "dom_placement"], subject=subject,
                        url_from=fields["url_from"], url_to={"field": "url_to", "status": "present", "value": target},
                        record_identity={"scope": "vendor_record", "url_from": fields["url_from"], "url_to": target},
                        root_name_source=domain, source=deepcopy(source), sides={"left": side, "right": right})
        result["rows"].append(dict(fields=fields, context=retained))
    return result


def packet(receipts):
    return context.packet({"settings": {"country_code": "US"}},
                          {"profile_id": "vendor-context-v1", "receipts": receipts},
                          taxonomy="b501", resolve=lambda row: row["root_name_source"])


class PartitionTests(unittest.TestCase):
    def test_ten_distinct_nonempty_balanced_groups_and_stable_assembly_order(self):
        source = packet([receipt(count=43, duplicate=True)])
        shards = jobs.partition(source)
        self.assertEqual(len(shards), 10)
        self.assertTrue(all(shard["donors"] for shard in shards))
        ids = [donor["donor_id"] for shard in shards for donor in shard["donors"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(set(ids), {row["donor_id"] for row in source["donors"]})
        self.assertTrue(all(len(shard["donors"]) < len(source["donors"]) for shard in shards))
        multirow = source["donors"][0]
        self.assertEqual(sum(multirow in shard["donors"] for shard in shards), 1)
        self.assertEqual(jobs.partition(source), shards)
        sizes = [len(jobs._bytes(shard)) for shard in shards]
        largest_group = max(len(jobs._bytes(jobs.subset_packet(source, [row["donor_id"]])))
                            for row in source["donors"])
        self.assertLessEqual(max(sizes) - min(sizes), largest_group * 2)

    def test_zero_and_tiny_populations_do_not_create_empty_workers(self):
        self.assertEqual(jobs.partition(packet([receipt(count=0)])), [])
        for count in (1, 2, 9):
            shards = jobs.partition(packet([receipt(count=count)]))
            self.assertEqual(len(shards), count)
            self.assertTrue(all(len(shard["donors"]) == 1 for shard in shards))

    def test_bounds_split_shards_but_never_split_or_duplicate_a_donor(self):
        source = packet([receipt(count=30)])
        minimum = max(len(jobs._bytes(jobs.subset_packet(source, [row["donor_id"]])))
                      for row in source["donors"])
        shards = jobs.partition(source, requested_workers=1, max_job_bytes=minimum + 20)
        self.assertGreater(len(shards), 1)
        self.assertTrue(all(len(jobs._bytes(shard)) <= minimum + 20 for shard in shards))
        with self.assertRaises(jobs.JobProtocolError):
            jobs.partition(source, max_job_bytes=20)

    def test_network_context_is_filtered_without_rebinding_foreign_witnesses(self):
        source = packet([receipt(count=12)])
        ids = [row["donor_id"] for row in source["donors"]]
        family = dict(family_id="f:synthetic", summary_sha256="f" * 64,
                      member_donor_ids=ids[:3], evidence=[{"donor_id": ids[2], "row_id": "foreign-witness"}])
        source["network_families"] = [family]
        one = jobs.subset_packet(source, [ids[0]])
        self.assertEqual(one["network_families"], [family])
        self.assertEqual(one["network_families"][0]["evidence"][0]["donor_id"], ids[2])
        self.assertEqual(jobs.subset_packet(source, [ids[-1]])["network_families"], [])

    def test_duplicate_nonfinite_malformed_json_and_oversized_requests_fail(self):
        for payload in (b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":1e1000}', b'not json'):
            with self.subTest(payload=payload), self.assertRaises(jobs.JobProtocolError):
                jobs.decode(payload)
        with self.assertRaises(jobs.JobProtocolError):
            cli._request(b" " * (cli.MAX_REQUEST_BYTES + 1))


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.queue = self.root / jobs.QUEUE_NAME
        prompt = jobs._ROOT / "docs/contracts/vendor-classification-prompt-v1.xml"
        schema = jobs._ROOT / "design/schemas/vendor-classification-response.schema.json"
        now = time.time()
        self.binding = dict(invocation_id="original-invocation", collection_run_id="synthetic-jobs",
                            profile_id="vendor-context-v1", profile_sha256="a" * 64,
                            manifest_fingerprint="manifest-bound", run_start_sha256="b" * 64,
                            started_unix=now - 1, deadline_unix=now + 240, country="US", taxonomy="b501",
                            prompt_sha256=hashlib.sha256(prompt.read_bytes()).hexdigest(),
                            schema_sha256=hashlib.sha256(schema.read_bytes()).hexdigest())
        jobs.create(self.queue, self.binding)

    def capability(self, count=10):
        return jobs.capability(self.queue, adapter_id="synthetic-test-only", model_subagents=True,
                               capacity=count, available_workers=count)

    def freeze(self, receipts):
        document = packet(receipts)
        baseline = {"donors": [dict(subject_domain=row["subject_domain"], donor_domain=row["donor_domain"],
                                    all_categories=["other"]) for row in document["donors"]]}
        identity = {key: value for key, value in self.binding.items() if key not in
                    {"collection_run_id", "country", "taxonomy", "profile_id", "profile_sha256"}}
        identity.update(contract={"id": "vendor-classification", "version": 1}, run_id="synthetic-jobs",
                        raw_sha256="c" * 64, context_sha256="d" * 64, baseline_sha256="e" * 64,
                        packet_sha256=hashlib.sha256(jobs._bytes(document)).hexdigest())
        jobs.freeze(self.queue, document, identity, receipts, baseline)
        return document, identity, baseline

    def finish(self, claim, worker_id, *, mutate=None, start=True):
        args = dict(job_id=claim["job_id"], lease_id=claim["lease_id"], worker_id=worker_id)
        if start:
            jobs.started(self.queue, **args, observation_kind="host_turn_started")
        document = json.loads(Path(claim["packet_path"]).read_text())
        results = []
        for donor in reversed(document["donors"]):
            item = dict(donor_id=donor["donor_id"], category="other", confidence="low",
                        reason="Synthetic abstention; no model call or measured accuracy.", evidence_refs=[])
            if document["contract"]["version"] == 2:
                item["network_refs"] = []
            results.append(item)
        envelope = dict(contract=jobs.SHARD_CONTRACT, session_sha256=claim["session_sha256"],
                        job_id=claim["job_id"], lease_id=claim["lease_id"], attempt=claim["attempt"],
                        packet_sha256=claim["packet_sha256"], results=results)
        if mutate:
            mutate(envelope, document)
        Path(claim["response_path"]).write_bytes(jobs._bytes(envelope))
        jobs.ended(self.queue, **args, observation_kind="host_turn_ended")
        return jobs.complete(self.queue, **args)

    def test_ten_overlapping_useful_shards_assemble_once_in_original_order(self):
        records = [receipt(count=30, duplicate=True)]
        jobs.enqueue(self.queue, packet(records), records)
        self.capability()
        full, _, _ = self.freeze(records)
        claims = [jobs.claim(self.queue, worker_id="worker-%s" % index) for index in range(10)]
        for index, claim in enumerate(claims):
            jobs.started(self.queue, job_id=claim["job_id"], lease_id=claim["lease_id"],
                         worker_id="worker-%s" % index, observation_kind="host_turn_started")
        self.assertIsNone(jobs.claim(self.queue, worker_id="worker-over-capacity"))
        self.assertEqual(jobs.snapshot(self.queue)["metrics"]["peak_concurrency"], 10)
        for index in reversed(range(10)):
            self.finish(claims[index], "worker-%s" % index, start=False)
        result = jobs.assemble(self.queue)
        self.assertEqual([item["donor_id"] for item in result["results"]],
                         [item["donor_id"] for item in full["donors"]])
        self.assertEqual(jobs.assemble(self.queue), result)
        state = jobs.snapshot(self.queue)
        self.assertEqual(state["requested_workers"], 10)
        self.assertEqual(state["effective_workers"], 10)
        self.assertEqual(state["distinct_jobs"], 10)
        self.assertIsNone(state["metrics"]["model_duration_seconds"])
        self.assertTrue(all(attempt["model_start_unix"] is None for job in state["jobs"] for attempt in job["attempts"]))
        self.assertFalse((self.root / "classified.json").exists())

    def test_capacity_three_and_four_reuse_workers_without_losing_donors(self):
        records = [receipt(count=25)]
        jobs.enqueue(self.queue, packet(records), records)
        self.freeze(records)
        for capacity in (3, 4):
            self.capability(capacity)
            active = []
            for index in range(capacity):
                claim = jobs.claim(self.queue, worker_id="worker-%s" % index)
                if claim:
                    jobs.started(self.queue, job_id=claim["job_id"], lease_id=claim["lease_id"],
                                 worker_id="worker-%s" % index)
                    active.append((claim, "worker-%s" % index))
            self.assertIsNone(jobs.claim(self.queue, worker_id="extra"))
            for claim, worker in active:
                self.finish(claim, worker, start=False)
            state = jobs.snapshot(self.queue)
            self.assertLessEqual(state["metrics"]["peak_concurrency"], capacity)
        while (claim := jobs.claim(self.queue, worker_id="worker-0")) is not None:
            self.finish(claim, "worker-0")
        self.assertEqual(len(jobs.assemble(self.queue)["results"]), 25)
        state = jobs.snapshot(self.queue)
        self.assertEqual(state["distinct_jobs"], 10)
        self.assertEqual(state["actual_model_workers"], 4)
        self.assertEqual(state["metrics"]["peak_concurrency"], 4)

    def test_source_arrival_starts_before_unrelated_subject_and_stays_provisional(self):
        first, unrelated = receipt(count=2), receipt("rival.example", 2)
        jobs.enqueue(self.queue, packet([first]), [first])
        self.capability(3)
        claim = jobs.claim(self.queue, worker_id="early-worker")
        self.assertEqual(self.finish(claim, "early-worker")["provisional"], True)
        before = jobs.snapshot(self.queue)
        self.assertEqual(before["status"], "collecting")
        self.assertNotIn("rival.example", before["sources"])
        with self.assertRaisesRegex(jobs.JobProtocolError, "incomplete_prefix"):
            jobs.assemble(self.queue)
        jobs.enqueue(self.queue, packet([unrelated]), [unrelated])
        self.freeze([first, unrelated])
        after = jobs.snapshot(self.queue)
        model = next(row for row in after["events"] if row["kind"] == "host_turn_started")
        frozen = next(row for row in after["events"] if row["kind"] == "frozen")
        self.assertLess(model["at_unix"], frozen["at_unix"])
        while (claim := jobs.claim(self.queue, worker_id="early-worker")) is not None:
            self.finish(claim, "early-worker")
        self.assertEqual(len(jobs.assemble(self.queue)["results"]), 4)
        measured = jobs.snapshot(self.queue)
        self.assertEqual(measured["worker_limit"], 3)
        self.assertEqual(measured["effective_workers"], 1)

    def test_zero_donors_freeze_and_assemble_with_no_adapter_or_empty_job(self):
        records = [receipt(count=0)]
        self.assertEqual(jobs.enqueue(self.queue, packet(records), records)["enqueued"], [])
        self.freeze(records)
        self.assertEqual(jobs.assemble(self.queue)["results"], [])
        state = jobs.snapshot(self.queue)
        self.assertEqual((state["distinct_jobs"], state["effective_workers"], state["actual_model_workers"]), (0, 0, 0))

    def test_indivisible_donor_has_an_explicit_bounded_row_target_exception(self):
        saved = receipt(count=59)
        domain = saved["rows"][0]["fields"]["root_name_source"]
        for index, row in enumerate(saved["rows"]):
            url = "https://" + domain + "/story-" + str(index)
            row["fields"].update(root_name_source=domain, url_from=url)
            row["context"].update(root_name_source=domain, url_from=url)
            row["context"]["record_identity"]["url_from"] = url
        jobs.enqueue(self.queue, packet([saved]), [saved])
        state = jobs.snapshot(self.queue)
        self.assertEqual(len(state["jobs"]), 1)
        job = state["jobs"][0]
        self.assertEqual((job["donor_count"], job["received_rows"], job["row_target"], job["row_target_exception"]),
                         (1, 59, 50, "indivisible_donor"))
        self.assertLessEqual((self.queue / "packets" / (job["job_id"] + ".json")).stat().st_size,
                             jobs.MAX_JOB_BYTES)

    def test_a_stop_observation_before_worker_admission_is_not_terminal_evidence(self):
        saved = receipt(count=1)
        jobs.enqueue(self.queue, packet([saved]), [saved])
        self.capability(1)
        claim = jobs.claim(self.queue, worker_id="worker")
        args = dict(job_id=claim["job_id"], lease_id=claim["lease_id"], worker_id="worker")
        with self.assertRaisesRegex(jobs.JobProtocolError, "invalid_timestamp"):
            jobs.fail(self.queue, **args, stopped=True, at_unix=self.binding["started_unix"])
        with self.assertRaisesRegex(jobs.JobProtocolError, "pending_worker_cancellation"):
            jobs.accept_manual_response(self.queue, response_sha256="c" * 64)
        jobs.fail(self.queue, **args, stopped=True)
        self.assertEqual(jobs.accept_manual_response(self.queue, response_sha256="c" * 64)["status"],
                         "manual_response_accepted")

    def test_leased_worker_failure_without_terminal_evidence_cannot_release_capacity_or_admit_manual(self):
        saved = receipt(count=2)
        jobs.enqueue(self.queue, packet([saved]), [saved])
        self.capability(1)
        claim = jobs.claim(self.queue, worker_id="worker")
        args = dict(job_id=claim["job_id"], lease_id=claim["lease_id"], worker_id="worker")
        with self.assertRaisesRegex(jobs.JobProtocolError, "worker_stop_unconfirmed"):
            jobs.fail(self.queue, **args)
        self.assertIsNone(jobs.claim(self.queue, worker_id="replacement"))
        with self.assertRaisesRegex(jobs.JobProtocolError, "pending_worker_cancellation"):
            jobs.accept_manual_response(self.queue, response_sha256="c" * 64)
        jobs.fail(self.queue, **args, stopped=True)
        self.assertEqual(jobs.accept_manual_response(self.queue, response_sha256="c" * 64)["status"],
                         "manual_response_accepted")

    def test_invalid_source_profile_run_row_and_private_receipts_never_enqueue(self):
        original = receipt(count=1)
        mutations = (
            lambda value: value.update(profile_sha256="f" * 64),
            lambda value: value.update(run_id="foreign-run"),
            lambda value: value.update(outcome="refused", rows=[], reason="credential_in_uri"),
            lambda value: value["rows"][0]["fields"].update(url_from="https://user:password@donor.example/page"),
        )
        for index, mutate in enumerate(mutations):
            queue = self.root / ("invalid-%s" % index)
            jobs.create(queue, self.binding)
            bad = deepcopy(original)
            mutate(bad)
            with self.assertRaises((jobs.JobProtocolError, ValueError)):
                jobs.enqueue(queue, packet([original]), [bad])
            self.assertEqual(jobs.snapshot(queue)["jobs"], [])
            self.assertEqual(jobs.snapshot(queue)["status"], "invalid")

    def test_full_freeze_rejects_changed_receipt_and_original_clock(self):
        records = [receipt(count=2)]
        jobs.enqueue(self.queue, packet(records), records)
        changed = deepcopy(records)
        changed[0]["rows"][0]["fields"]["domain_rating_source"] = 77
        with self.assertRaises(jobs.JobProtocolError):
            self.freeze(changed)
        self.assertEqual(jobs.snapshot(self.queue)["status"], "invalid")
        with self.assertRaises(jobs.JobProtocolError):
            jobs.create(self.queue, dict(self.binding, started_unix=self.binding["started_unix"] - 1))

    def test_expiry_and_cancel_discard_late_worker_results_without_clock_reset(self):
        records = [receipt(count=1)]
        jobs.enqueue(self.queue, packet(records), records)
        self.capability(1)
        claim = jobs.claim(self.queue, worker_id="worker")
        jobs.started(self.queue, job_id=claim["job_id"], lease_id=claim["lease_id"], worker_id="worker")
        jobs.invalidate(self.queue, "cancelled")
        with self.assertRaises(jobs.JobProtocolError):
            self.finish(claim, "worker", start=False)
        self.assertEqual(jobs.snapshot(self.queue)["binding"], self.binding)
        fresh = self.root / "expired"
        jobs.create(fresh, self.binding)
        with patch.object(jobs.time, "time", return_value=self.binding["deadline_unix"] + 1):
            self.assertEqual(jobs.snapshot(fresh)["invalid_reason"], "expired")
            with self.assertRaises(jobs.JobProtocolError):
                jobs.enqueue(fresh, packet(records), records)

    def test_lease_expiry_keeps_capacity_until_confirmed_stop_and_rejects_late_attempt(self):
        queue = self.root / "short-lease"
        jobs.create(queue, self.binding, lease_seconds=1)
        records = [receipt(count=2)]
        jobs.enqueue(queue, packet(records), records)
        jobs.capability(queue, adapter_id="synthetic-test-only", model_subagents=True, capacity=1, available_workers=1)
        first = jobs.claim(queue, worker_id="first")
        args = dict(job_id=first["job_id"], lease_id=first["lease_id"], worker_id="first")
        jobs.started(queue, **args)
        with patch.object(jobs.time, "time", return_value=first["deadline_unix"] + 0.1):
            self.assertEqual(jobs.snapshot(queue)["jobs"][0]["status"], "cancelling")
            self.assertIsNone(jobs.claim(queue, worker_id="second"))
            jobs.fail(queue, **args, reason="worker_cancelled", stopped=True)
            retry = jobs.claim(queue, worker_id="second")
            self.assertEqual(retry["attempt"], 2)
            with self.assertRaisesRegex(jobs.JobProtocolError, "stale_lease"):
                jobs.ended(queue, **args)

    def test_resume_reuses_completed_jobs_and_never_changes_binding(self):
        records = [receipt(count=3)]
        jobs.enqueue(self.queue, packet(records), records)
        self.capability(1)
        claim = jobs.claim(self.queue, worker_id="worker")
        self.finish(claim, "worker")
        resumed = jobs.create(self.queue, self.binding)
        self.assertEqual(resumed["jobs"][0]["status"], "completed")
        self.assertEqual(jobs.enqueue(self.queue, packet(records), records)["enqueued"], [])
        self.assertEqual(resumed["binding"], self.binding)

    def test_duplicate_foreign_and_missing_donors_and_citations_are_rejected(self):
        mutations = (
            lambda envelope, _packet: envelope["results"].pop(),
            lambda envelope, _packet: envelope["results"].append(deepcopy(envelope["results"][0])),
            lambda envelope, _packet: envelope["results"][0].update(donor_id="foreign-donor"),
            lambda envelope, _packet: envelope["results"][0].update(evidence_refs=[
                dict(row_id="foreign-row", field="url_from", quote="https://")]),
            lambda envelope, shard: envelope["results"][0].update(evidence_refs=[
                dict(row_id=shard["donors"][0]["rows"][0]["row_id"], field="is_content", value=0)]),
        )
        records = [receipt(count=10)]
        jobs.enqueue(self.queue, packet(records), records)
        self.capability(1)
        for mutate in mutations:
            claim = jobs.claim(self.queue, worker_id="worker")
            with self.assertRaises(jobs.JobProtocolError):
                self.finish(claim, "worker", mutate=mutate)
            jobs.fail(self.queue, job_id=claim["job_id"], lease_id=claim["lease_id"], worker_id="worker",
                      reason="malformed_response")
            retry = jobs.claim(self.queue, worker_id="worker")
            self.finish(retry, "worker")

    def test_concurrent_claims_and_duplicate_completion_have_one_owner(self):
        records = [receipt(count=20)]
        jobs.enqueue(self.queue, packet(records), records)
        self.capability(4)
        with ThreadPoolExecutor(max_workers=10) as pool:
            claims = list(pool.map(lambda index: (index, jobs.claim(self.queue, worker_id="w%s" % index)), range(10)))
        claimed = [(index, claim) for index, claim in claims if claim]
        self.assertEqual(len(claimed), 4)
        self.assertEqual(len({claim["job_id"] for _, claim in claimed}), 4)
        index, claim = claimed[0]
        worker = "w%s" % index
        self.finish(claim, worker)
        args = dict(job_id=claim["job_id"], lease_id=claim["lease_id"], worker_id=worker)
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _index: jobs.complete(self.queue, **args), range(2)))
        self.assertTrue(all(result["status"] == "completed" for result in outcomes))

    def test_modified_packet_missing_shards_and_unsupported_adapter_fail_explicitly(self):
        records = [receipt(count=2)]
        jobs.enqueue(self.queue, packet(records), records)
        with self.assertRaisesRegex(jobs.JobProtocolError, "unsupported_adapter"):
            jobs.claim(self.queue, worker_id="worker")
        with self.assertRaises(jobs.JobProtocolError):
            jobs.capability(self.queue, adapter_id="threads-are-not-models", model_subagents=False,
                            capacity=10, available_workers=10)
        self.capability(1)
        self.freeze(records)
        with self.assertRaisesRegex(jobs.JobProtocolError, "incomplete_shards"):
            jobs.assemble(self.queue)
        path = self.queue / "packets/job-0001.json"
        path.write_bytes(path.read_bytes() + b" ")
        with self.assertRaisesRegex(jobs.JobProtocolError, "packet_changed"):
            jobs.claim(self.queue, worker_id="worker")

    def test_compact_events_have_monotonic_cursor_and_no_full_population(self):
        initial = jobs.snapshot(self.queue, compact=True)
        records = [receipt(count=10)]
        jobs.enqueue(self.queue, packet(records), records)
        new = jobs.snapshot(self.queue, compact=True, event_cursor=initial["event_cursor"])
        self.assertTrue(all(item["sequence"] > initial["event_cursor"] for item in new["events"]))
        self.assertNotIn("donor_ids", new["jobs"][0])
        self.assertNotIn("attempts", new["jobs"][0])

    def test_delayed_end_receipt_does_not_inflate_observed_peak(self):
        records = [receipt(count=2)]
        jobs.enqueue(self.queue, packet(records), records)
        self.capability(2)
        clock = {"now": time.time()}
        beginning = clock["now"]
        with patch.object(jobs.time, "time", side_effect=lambda: clock["now"]):
            first = jobs.claim(self.queue, worker_id="first")
            args1 = dict(job_id=first["job_id"], lease_id=first["lease_id"], worker_id="first")
            jobs.started(self.queue, **args1, observation_kind="host_turn_started")
            clock["now"] += 1
            second = jobs.claim(self.queue, worker_id="second")
            args2 = dict(job_id=second["job_id"], lease_id=second["lease_id"], worker_id="second")
            jobs.started(self.queue, **args2, observation_kind="host_turn_started")
            clock["now"] += 1
            jobs.ended(self.queue, **args1, at_unix=beginning + 0.5, observation_kind="host_turn_ended")
            jobs.ended(self.queue, **args2, observation_kind="host_turn_ended")
        measured = jobs.snapshot(self.queue)["metrics"]
        self.assertEqual(measured["peak_recorded_concurrency"], 2)
        self.assertEqual(measured["peak_concurrency"], 1)

    def test_same_tick_started_and_ended_turn_still_records_one_observed_worker(self):
        records = [receipt(count=1)]
        jobs.enqueue(self.queue, packet(records), records)
        self.capability(1)
        with patch.object(jobs.time, "time", return_value=time.time()):
            claim = jobs.claim(self.queue, worker_id="worker")
            args = dict(job_id=claim["job_id"], lease_id=claim["lease_id"], worker_id="worker")
            jobs.started(self.queue, **args, observation_kind="host_turn_started")
            jobs.ended(self.queue, **args, observation_kind="host_turn_ended")
        measured = jobs.snapshot(self.queue)
        attempt = measured["jobs"][0]["attempts"][0]
        self.assertEqual(attempt["host_turn_start_unix"], attempt["host_turn_end_unix"])
        self.assertEqual(measured["actual_model_workers"], 1)
        self.assertEqual(measured["metrics"]["peak_concurrency"], 1)
        self.assertIsNone(attempt["model_duration_seconds"])

    def test_resume_after_assembly_before_handoff_publication_requires_exact_complete_basis(self):
        records = [receipt(count=2)]
        jobs.enqueue(self.queue, packet(records), records)
        self.capability(1)
        document, identity, baseline = self.freeze(records)
        while (claim := jobs.claim(self.queue, worker_id="worker")) is not None:
            self.finish(claim, "worker")
        assembled = jobs.assemble(self.queue)
        self.assertFalse((self.root / "handoff-response.json").exists())
        jobs.create(self.queue, self.binding)
        resumed = jobs.freeze(self.queue, document, identity, records, baseline)
        self.assertEqual(resumed["status"], "assembled")
        self.assertEqual(jobs.assemble(self.queue), assembled)
        with self.assertRaises(jobs.JobProtocolError):
            jobs.freeze(self.queue, document, dict(identity, started_unix=identity["started_unix"] - 1), records, baseline)
        self.assertEqual(jobs.snapshot(self.queue)["status"], "invalid")

    def test_assembled_resume_rejects_changed_baseline_receipt_or_expired_clock(self):
        records = [receipt(count=0)]
        document, identity, baseline = self.freeze(records)
        jobs.assemble(self.queue)
        with self.assertRaises(jobs.JobProtocolError):
            jobs.freeze(self.queue, document, identity, records, {"donors": [], "changed": True})
        queue = self.root / "assembled-expiry"
        jobs.create(queue, self.binding)
        jobs.freeze(queue, document, identity, records, baseline)
        jobs.assemble(queue)
        with patch.object(jobs.time, "time", return_value=self.binding["deadline_unix"] + 1):
            with self.assertRaises(jobs.JobProtocolError):
                jobs.freeze(queue, document, identity, records, baseline)
        self.assertEqual(jobs.snapshot(queue)["invalid_reason"], "expired")

    @staticmethod
    def family_records():
        path = "/campaigns/independent-business-resource-distribution"
        offer = "Buy link placements from our private blog network."
        first, later = receipt(count=3), receipt("rival.example", 3)
        for record in (first, later):
            for row in record["rows"]:
                url = "https://" + row["fields"]["root_name_source"] + path
                row["fields"]["url_from"] = url
                row["context"]["url_from"] = url
                row["context"]["record_identity"]["url_from"] = url
                row["context"]["sides"]["left"].update(text=offer, chars=len(offer))
        return first, later

    def test_family_growth_supersedes_early_labels_and_keeps_cancelled_capacity_reserved(self):
        first, later = self.family_records()
        jobs.enqueue(self.queue, packet([first]), [first])
        self.capability(1)
        completed = jobs.claim(self.queue, worker_id="worker")
        self.finish(completed, "worker")
        running = jobs.claim(self.queue, worker_id="worker")
        args = dict(job_id=running["job_id"], lease_id=running["lease_id"], worker_id="worker")
        jobs.started(self.queue, **args)
        jobs.enqueue(self.queue, packet([later]), [later])
        self.freeze([first, later])
        state = jobs.snapshot(self.queue)
        self.assertEqual(sum(job["status"] == "superseded" for job in state["jobs"]), 6)
        self.assertIsNone(jobs.claim(self.queue, worker_id="replacement"))
        jobs.fail(self.queue, **args, reason="worker_cancelled", stopped=True)
        while (claim := jobs.claim(self.queue, worker_id="replacement")) is not None:
            self.finish(claim, "replacement")
        result = jobs.assemble(self.queue)
        self.assertEqual(len(result["results"]), 6)
        self.assertEqual(len({row["donor_id"] for row in result["results"]}), 6)
        self.assertEqual(jobs.snapshot(self.queue)["distinct_jobs"], 12)

    def test_assembly_waits_for_superseded_worker_even_after_all_replacements_complete(self):
        first, later = self.family_records()
        jobs.enqueue(self.queue, packet([first]), [first])
        self.capability(2)
        running = jobs.claim(self.queue, worker_id="early-worker")
        args = dict(job_id=running["job_id"], lease_id=running["lease_id"], worker_id="early-worker")
        jobs.started(self.queue, **args, observation_kind="host_turn_started")
        jobs.enqueue(self.queue, packet([later]), [later])
        self.freeze([first, later])
        while (claim := jobs.claim(self.queue, worker_id="replacement")) is not None:
            self.finish(claim, "replacement")
        state = jobs.snapshot(self.queue)
        self.assertEqual(sum(job["status"] == "completed" for job in state["jobs"]), 6)
        self.assertEqual(sum(bool(job.get("cancellation_pending")) for job in state["jobs"]), 1)
        with self.assertRaisesRegex(jobs.JobProtocolError, "pending_worker_cancellation"):
            jobs.assemble(self.queue)
        self.assertFalse((self.queue / "response.json").exists())
        jobs.fail(self.queue, **args, reason="worker_cancelled", stopped=True)
        result = jobs.assemble(self.queue)
        self.assertEqual(len(result["results"]), 6)
        self.assertEqual(jobs.snapshot(self.queue)["status"], "assembled")


if __name__ == "__main__":
    unittest.main()
