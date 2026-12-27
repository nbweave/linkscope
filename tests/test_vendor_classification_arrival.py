"""Real receipt observation with synthetic arrivals; no model or source calls."""

from datetime import datetime, timezone
import hashlib
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import warnings

from linkscope.pipeline import _vendor_classification_jobs as jobs
from linkscope.pipeline._vendor_classification_arrival import (
    ReceiptObserver, invalidate_pending, require_complete,
)
from linkscope.sources.vendor_link_context import _Capture
from tests.test_vendor_classification_jobs import receipt


class ArrivalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.queue = self.root / jobs.QUEUE_NAME
        now = time.time()
        self.binding = dict(
            invocation_id="arrival-test", collection_run_id="synthetic-jobs",
            profile_id="vendor-context-v1", profile_sha256="a" * 64,
            manifest_fingerprint="bound-manifest", run_start_sha256="b" * 64,
            started_unix=now - 1, deadline_unix=now + 120, country="US", taxonomy="b501",
            prompt_sha256=hashlib.sha256((jobs._ROOT / "docs/contracts/vendor-classification-prompt-v1.xml").read_bytes()).hexdigest(),
            schema_sha256=hashlib.sha256((jobs._ROOT / "design/schemas/vendor-classification-response.schema.json").read_bytes()).hexdigest(),
        )
        jobs.create(self.queue, self.binding)
        self.capture = _Capture(object(), "synthetic-jobs")

    def source_receipt(self, subject="client.example", count=20):
        value = receipt(subject, count)
        stamp = datetime.now(timezone.utc).isoformat()
        value["collected_at"] = stamp
        for row in value["rows"]:
            row["context"]["source"]["collected_at"] = stamp
        return value

    def wait_for(self, predicate):
        limit = time.monotonic() + 2
        while time.monotonic() < limit:
            state = jobs.snapshot(self.queue)
            if predicate(state):
                return state
            time.sleep(0.01)
        self.fail("Expected observable queue transition did not occur")

    def test_useful_job_starts_before_delayed_unrelated_receipt(self):
        jobs.capability(self.queue, adapter_id="synthetic-event-test", model_subagents=True,
                        capacity=3, available_workers=3)
        first = self.source_receipt()
        with ReceiptObserver(self.capture, self.queue, self.binding,
                             expected_subjects=["client.example", "rival.example"]):
            self.capture.append(first)
            state = self.wait_for(lambda value: len(value["jobs"]) == 10)
            claim = jobs.claim(self.queue, worker_id="synthetic-worker-1")
            jobs.started(self.queue, job_id=claim["job_id"], lease_id=claim["lease_id"],
                         worker_id="synthetic-worker-1", observation_kind="host_turn_started")
            self.assertEqual(state["status"], "collecting")
            self.assertEqual(set(state["sources"]), {"client.example"})
            self.assertFalse((self.root / "classified.json").exists())
            self.assertFalse((self.queue / "response.json").exists())
            self.capture.append(self.source_receipt("rival.example", 2))
            self.wait_for(lambda value: len(value["sources"]) == 2)
        self.assertEqual(self.capture.snapshot()[0], first)

    def test_private_wrong_run_profile_and_foreign_subject_never_enqueue(self):
        for kind in ("private", "run", "profile", "subject"):
            with self.subTest(kind=kind):
                queue = self.root / kind
                jobs.create(queue, self.binding)
                capture = _Capture(object(), "synthetic-jobs")
                value = self.source_receipt()
                if kind == "private":
                    row = value["rows"][0]
                    url = "https://user:secret@donor-00.example/story-0"
                    row["fields"]["url_from"] = url
                    row["context"]["url_from"] = url
                    row["context"]["record_identity"]["url_from"] = url
                elif kind == "run":
                    value["run_id"] = "another-run"
                elif kind == "profile":
                    value["profile_sha256"] = "c" * 64
                else:
                    value = self.source_receipt("foreign.example")
                capture.append(value)
                with self.assertRaises(jobs.JobProtocolError):
                    with ReceiptObserver(capture, queue, self.binding, expected_subjects=["client.example"]):
                        pass
                state = jobs.snapshot(queue)
                self.assertEqual(state["status"], "invalid")
                self.assertEqual(state["jobs"], [])

    def test_capture_change_invalidates_all_early_contributions(self):
        with self.assertRaises(jobs.JobProtocolError):
            with ReceiptObserver(self.capture, self.queue, self.binding):
                self.capture.append(self.source_receipt())
                self.wait_for(lambda value: bool(value["jobs"]))
                with self.capture._lock:
                    self.capture._records[0]["request_fingerprint"] = "d" * 64
        self.assertEqual(jobs.snapshot(self.queue)["status"], "invalid")

    def test_cancel_stops_idle_observer_without_waiting_for_another_receipt(self):
        observer = ReceiptObserver(self.capture, self.queue, self.binding)
        with self.assertRaises(jobs.JobProtocolError):
            with observer:
                jobs.invalidate(self.queue, "cancelled")
                observer._thread.join(1)
                self.assertFalse(observer._thread.is_alive())
        self.assertEqual(jobs.snapshot(self.queue)["jobs"], [])

    def test_expired_original_binding_never_enqueues(self):
        expired = dict(self.binding, deadline_unix=time.time() - 1)
        self.capture.append(self.source_receipt())
        with self.assertRaises(jobs.JobProtocolError):
            with ReceiptObserver(self.capture, self.queue, expired):
                pass
        self.assertEqual(jobs.snapshot(self.queue)["jobs"], [])

    def test_concurrent_captures_remain_in_their_own_subject_and_run(self):
        other_queue = self.root / "second-run"
        other_binding = dict(self.binding, invocation_id="second-invocation", collection_run_id="second-run")
        jobs.create(other_queue, other_binding)
        other_capture = _Capture(object(), "second-run")
        other_receipt = self.source_receipt("rival.example", 3)
        other_receipt["run_id"] = "second-run"
        with ReceiptObserver(self.capture, self.queue, self.binding, expected_subjects=["client.example"]), \
                ReceiptObserver(other_capture, other_queue, other_binding, expected_subjects=["rival.example"]):
            self.capture.append(self.source_receipt())
            other_capture.append(other_receipt)
        one, two = jobs.snapshot(self.queue), jobs.snapshot(other_queue)
        self.assertEqual(set(one["sources"]), {"client.example"})
        self.assertEqual(set(two["sources"]), {"rival.example"})
        self.assertNotEqual(one["session_sha256"], two["session_sha256"])

    def test_failed_partial_and_cleanup_errors_cannot_promote_early_work(self):
        self.capture.append(self.source_receipt())
        with self.assertRaisesRegex(RuntimeError, "original collection failure"):
            with ReceiptObserver(self.capture, self.queue, self.binding):
                raise RuntimeError("original collection failure")
        self.assertEqual(jobs.snapshot(self.queue)["status"], "invalid")
        with self.assertRaisesRegex(jobs.JobProtocolError, "invalid_source_receipt"):
            require_complete({"diagnostics": [{"code": "API_PARTIAL_DATA"}]}, {"receipts": []})
        with patch.object(jobs, "snapshot", side_effect=ValueError("corrupt queue")), warnings.catch_warnings(record=True) as caught:
            self.assertFalse(invalidate_pending(self.root, "collection_failed"))
            self.assertEqual(len(caught), 1)


if __name__ == "__main__":
    unittest.main()
