"""Observe retained source receipts while collection runs; never call a model.

The small observer thread only copies the existing locked capture and publishes
bounded local jobs. A separate installed HOST driver owns model workers. No
source callback, parser, transport, authorization or request is replaced here.
"""

from __future__ import annotations

from datetime import datetime
from threading import Event, Thread
import time
import warnings

from linkscope.pipeline import _vendor_classification_context as context
from linkscope.pipeline import _vendor_classification_jobs as jobs

POLL_SECONDS = 0.05
JOIN_SECONDS = 3.0


class ReceiptObserver:
    """One invocation's append-only capture, with finite failure diagnostics."""

    def __init__(self, capture, queue, binding, *, expected_subjects=None):
        self.capture = capture
        self.queue = queue
        self.binding = dict(binding)
        self.expected_subjects = None if expected_subjects is None else set(expected_subjects)
        self._stop = Event()
        self._seen = []
        self._subjects = set()
        self._failure = None
        self._next_control_check = 0.0
        self._event_cursor = 0
        self._thread = Thread(target=self._observe, name="classification-receipt-observer", daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def _refuse(self, reason):
        if self._failure is None:
            self._failure = reason
        self._stop.set()
        jobs.invalidate(self.queue, reason)

    def _persist_refusal(self, records):
        from linkscope.pipeline._collection_diagnostics import persist_collection_diagnostic
        from linkscope.sources._safe_diagnostics import refused_receipt

        for receipt in records:
            diagnostic = refused_receipt(receipt)
            if diagnostic is not None:
                context.require(receipt.get("run_id") == self.binding["collection_run_id"]
                                and receipt.get("profile_id") == self.binding["profile_id"]
                                and receipt.get("profile_sha256") == self.binding["profile_sha256"])
                context.require(self.expected_subjects is None or receipt.get("subject") in self.expected_subjects)
                persist_collection_diagnostic(self.queue, diagnostic)
                return True
        return False

    def _drain(self):
        from linkscope.modules.classify import resolve_donor_domain
        from linkscope.sources.base import CLASSIFICATION_FIELDS
        from linkscope.sources.vendor_link_context import _validate_row

        if jobs.global_expired(self.binding):
            self._refuse("expired")
            return
        if time.monotonic() >= self._next_control_check:
            state = jobs.snapshot(self.queue, compact=True, event_cursor=self._event_cursor)
            self._event_cursor = state["event_cursor"]
            self._next_control_check = time.monotonic() + 0.2
            if state["status"] == "invalid":
                self._failure = "cancelled"
                self._stop.set()
                return
        records = self.capture.snapshot()
        context.require(type(records) is list and len(self._seen) <= len(records) <= 7)
        context.require([context.digest(row) for row in records[:len(self._seen)]] == self._seen)
        for receipt in records[len(self._seen):]:
            if self._failure is not None:
                return
            context.require(type(receipt) is dict)
            if receipt.get("outcome") == "refused":
                self._persist_refusal([receipt])
                self._refuse("privacy_refused")
                return
            subject = receipt.get("subject")
            context.require(type(subject) is str and subject not in self._subjects)
            context.require(self.expected_subjects is None or subject in self.expected_subjects)
            context._receipt(receipt, subject=subject, run_id=self.binding["collection_run_id"],
                             profile_id=self.binding["profile_id"], profile_sha256=self.binding["profile_sha256"])
            for row in receipt["rows"]:
                context._row(row, receipt, CLASSIFICATION_FIELDS, _validate_row)
            packet = context.packet(
                {"settings": {"country_code": self.binding["country"]}},
                {"profile_id": self.binding["profile_id"], "receipts": [receipt]},
                taxonomy=self.binding["taxonomy"], resolve=resolve_donor_domain,
            )
            # collected_at is source receipt time, not a model latency estimate.
            source_time = datetime.fromisoformat(receipt["collected_at"].replace("Z", "+00:00"))
            context.require(source_time.tzinfo is not None)
            jobs.enqueue(self.queue, packet, [receipt], source_ready_unix=source_time.timestamp())
            self._seen.append(context.digest(receipt))
            self._subjects.add(subject)

    def _observe(self):
        try:
            while not self._stop.is_set():
                self._drain()
                self._stop.wait(POLL_SECONDS)
        except Exception:
            try:
                self._refuse("protocol_invalid")
            except Exception:
                self._failure = "protocol_invalid"
                self._stop.set()

    def __exit__(self, exc_type, _exc, _traceback):
        self._stop.set()
        self._thread.join(JOIN_SECONDS)
        try:
            # Retain the source refusal even if expiry or another queue failure
            # prevented the observer from draining the final captured response.
            refused = self._persist_refusal(self.capture.snapshot())
        except Exception:
            refused = False
            if exc_type is None:
                self._refuse("protocol_invalid")
            else:
                warnings.warn("Host source refusal diagnostic could not be recorded; collection failed.", RuntimeWarning)
        if exc_type is not None:
            try:
                self._refuse("privacy_refused" if refused else "collection_failed")
            except Exception:
                warnings.warn("Host job invalidation could not be recorded; collection failed.", RuntimeWarning)
            return False
        if self._thread.is_alive():
            self._refuse("collection_failed")
        elif self._failure is None:
            try:
                self._drain()
            except Exception:
                self._refuse("protocol_invalid")
        if exc_type is None and self._failure is not None:
            raise jobs.JobProtocolError(self._failure)
        return False


def observing(capture, *, outdir, cfg, source, collection_run_id, expected_subjects=None):
    """Bind the observer only after ordinary pipeline admission and clock setup."""
    from linkscope.pipeline import vendor_classification as vendor

    profile = vendor.profile_for_source(source)
    binding = vendor.job_binding(
        outdir, collection_run_id=collection_run_id, profile_id=profile.id,
        profile_sha256=profile.sha256, country=cfg.country_code, taxonomy=cfg.taxonomy,
    )
    queue = outdir / jobs.QUEUE_NAME
    jobs.create(queue, binding, requested_workers=10)
    return ReceiptObserver(capture, queue, binding, expected_subjects=expected_subjects)


def invalidate_pending(outdir, reason):
    """Invalidate provisional work on every failed collect/classify prefix."""
    try:
        queue = outdir / jobs.QUEUE_NAME
        if queue.is_dir() and (queue / "state.json").is_file():
            state = jobs.snapshot(queue, compact=True)
            if state["status"] not in {"invalid", "assembled"}:
                jobs.invalidate(queue, reason)
        return True
    except Exception:
        # Never replace the collection/guard/interrupt error being unwound.
        # The failed child and missing prefix still bar assembly and resume.
        warnings.warn("Host job invalidation could not be recorded; the failed invocation is not resumable.", RuntimeWarning)
        return False


def require_complete(raw, retained):
    """Require complete classification evidence, regardless of metric warnings.

    A short or empty successful response is a complete received population.
    Raw warnings also describe unrelated metrics and requested sample sizes;
    only the bound receipts and their exact raw membership admit host work.
    """
    from linkscope.pipeline import vendor_classification as vendor
    from linkscope.modules.classify import resolve_donor_domain
    from linkscope.sources.base import CLASSIFICATION_FIELDS
    from linkscope.sources.vendor_link_context import _validate_row

    try:
        context.require(type(raw) is dict and type(retained) is dict)
        context.require(raw.get("run_id") == retained["collection_run_id"])
        context.validated_receipts(
            raw, retained["receipts"], run_id=retained["collection_run_id"],
            profile_id=retained["profile_id"], profile_sha256=retained["profile_sha256"],
            fields=CLASSIFICATION_FIELDS, validate_row=_validate_row,
            project=vendor._project, resolve=resolve_donor_domain,
        )
    except Exception:
        raise jobs.JobProtocolError("invalid_source_receipt") from None
