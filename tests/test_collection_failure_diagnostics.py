"""Finite receipt diagnostics survive the real queue failure boundary offline."""

from datetime import datetime, timezone
import json
import os

import pytest

from linkscope.pipeline import _vendor_classification_arrival as arrival
from linkscope.pipeline import _vendor_classification_jobs as jobs
from linkscope.pipeline._collection_diagnostics import NAME, read_collection_diagnostic
from linkscope.pipeline._collection_diagnostics import persist_collection_diagnostic
from linkscope.sources import vendor_link_context as source
from linkscope.sources._safe_diagnostics import RECEIPT_CATEGORIES, receipt_diagnostic
from tests import test_vendor_classification_arrival as fixtures
from tests import test_vendor_context_collection as vendor
from tests.offline_ahrefs import block_sockets


@pytest.fixture(autouse=True)
def sockets_blocked():
    with block_sockets():
        yield


def receipt(body, *, limit=100):
    return source.response_receipt(body, profile=vendor.profile(), subject=vendor.CLIENT,
                                   run_id="synthetic-jobs", endpoint="site-explorer/all-backlinks",
                                   params={}, limit=limit)


@pytest.mark.parametrize("category,field,changes", [
    ("wrong_type", "snippet_left", {"snippet_left": 7}),
    ("oversized", "root_name_source", {"root_name_source": "x" * 254}),
    ("missing_identity", "url_from", {"url_from": None}),
    ("out_of_scope", "url_to", {"url_to": "https://foreign.example/secret-query"}),
    ("privacy_unknown_uri", "url_from", {"url_from": "https:broken"}),
    ("credential_in_uri", "url_from", {"url_from": "https://user:private@donor.example/a"}),
])
def test_refused_row_exact_finite_metadata_and_no_source_reflection(category, field, changes):
    rows = vendor.vendor_rows(vendor.CLIENT)[:2]
    rows[1].update(changes)
    answer = receipt({"backlinks": rows})
    assert answer["reason"] == category and answer["rows"] == []
    assert answer["diagnostic"] == dict(category=category, field=field, row_index=1, received_rows=2)
    assert "private" not in json.dumps(answer["diagnostic"])
    assert "foreign.example" not in json.dumps(answer["diagnostic"])


def test_malformed_packet_limit_and_count_sentinel(monkeypatch):
    assert receipt({})["diagnostic"] == dict(category="malformed", field="backlinks", row_index=None, received_rows=None)
    assert receipt({"backlinks": [None]})["diagnostic"]["row_index"] == 0
    rows = vendor.vendor_rows(vendor.CLIENT)[:1]
    assert receipt({"backlinks": rows * 102})["diagnostic"]["received_rows"] == 101
    monkeypatch.setattr(source, "_PACKET_BYTES", 1)
    answer = receipt({"backlinks": rows})
    assert answer["reason"] == "packet_limit"
    assert answer["diagnostic"]["field"] == "receipt"


def test_success_receipt_unchanged_and_exact_limits(monkeypatch):
    class FixedDatetime:
        @staticmethod
        def now(_timezone):
            return datetime(2026, 10, 30, tzinfo=timezone.utc)

    monkeypatch.setattr(source, "datetime", FixedDatetime)
    row = vendor.vendor_rows(vendor.CLIENT)[0]
    row.update(root_name_source="x" * 253, powered_by=["x" * 256])
    assert receipt({"backlinks": [row]})["outcome"] == "rows"
    assert "diagnostic" not in receipt({"backlinks": []})
    row["root_name_source"] += "x"
    assert receipt({"backlinks": [row]})["reason"] == "oversized"
    rows = vendor.vendor_rows(vendor.CLIENT)[:1] * 100
    assert receipt({"backlinks": rows})["outcome"] == "limit_reached"
    answer = receipt({"backlinks": rows[:1]})
    size = len(json.dumps(answer, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())
    # Freeze the timestamp to compare the exact serialized packet boundary.
    original = source._PACKET_BYTES
    monkeypatch.setattr(source, "_PACKET_BYTES", size)
    assert receipt({"backlinks": rows[:1]})["outcome"] == "rows"
    monkeypatch.setattr(source, "_PACKET_BYTES", size - 1)
    assert receipt({"backlinks": rows[:1]})["reason"] == "packet_limit"
    monkeypatch.setattr(source, "_PACKET_BYTES", original)


@pytest.mark.parametrize("category", sorted(RECEIPT_CATEGORIES))
def test_fast_collection_exception_persists_first_specific_reason_before_reraise(category, monkeypatch):
    fixture = fixtures.ArrivalTests()
    fixture.setUp()
    try:
        # Deterministically outrun polling: failure is retained by __exit__.
        monkeypatch.setattr(arrival.ReceiptObserver, "_observe", lambda self: None)
        observer = arrival.ReceiptObserver(fixture.capture, fixture.queue, fixture.binding)
        value = fixture.source_receipt(count=1)
        value.update(outcome="refused", reason=category, rows=[])
        with pytest.raises(RuntimeError, match="original failure"):
            with observer:
                fixture.capture.append(value)
                raise RuntimeError("original failure")
        saved = read_collection_diagnostic(fixture.queue)
        assert saved["diagnostic"] == dict(category=category, field=None, row_index=None, received_rows=1)
        state = jobs.snapshot(fixture.queue)
        assert state["invalid_reason"] == "privacy_refused" and state["jobs"] == []
        arrival.invalidate_pending(fixture.root, "collection_failed")
        assert read_collection_diagnostic(fixture.queue) == saved
        payload = json.loads((fixture.queue / NAME).read_bytes())
        payload["session_sha256"] = "f" * 64
        (fixture.queue / NAME).write_text(json.dumps(payload))
        assert read_collection_diagnostic(fixture.queue) is None
    finally:
        fixture.doCleanups()


@pytest.mark.parametrize("exit_exception", [False, True], ids=["normal-exit", "exception-exit"])
@pytest.mark.parametrize("earlier_reason", [None, "collection_failed", "worker_failed", "expired", "binding_expired"])
def test_every_exit_preserves_refusal_despite_invalid_or_expired_queue(exit_exception, earlier_reason, monkeypatch):
    fixture = fixtures.ArrivalTests()
    fixture.setUp()
    try:
        monkeypatch.setattr(arrival.ReceiptObserver, "_observe", lambda self: None)
        binding = dict(fixture.binding)
        if earlier_reason == "binding_expired":
            binding["deadline_unix"] = binding["started_unix"] - 1
        observer = arrival.ReceiptObserver(fixture.capture, fixture.queue, binding)
        value = fixture.source_receipt(count=1)
        value.update(outcome="refused", reason="wrong_type", rows=[])
        expected_exception = RuntimeError if exit_exception else jobs.JobProtocolError
        with pytest.raises(expected_exception):
            with observer:
                fixture.capture.append(value)
                if earlier_reason not in {None, "binding_expired"}:
                    jobs.invalidate(fixture.queue, earlier_reason)
                if earlier_reason is not None:
                    observer._drain()
                if exit_exception:
                    raise RuntimeError("original collection failure")
        saved = read_collection_diagnostic(fixture.queue)
        assert saved["diagnostic"] == dict(category="wrong_type", field=None, row_index=None, received_rows=1)
        state = jobs.snapshot(fixture.queue)
        expected_reason = "expired" if earlier_reason == "binding_expired" else earlier_reason or "privacy_refused"
        assert state["invalid_reason"] == expected_reason
        assert state["jobs"] == []
        # A later refusal cannot replace the first retained source diagnostic.
        persist_collection_diagnostic(fixture.queue, dict(category="oversized", field="backlinks", row_index=None, received_rows=101))
        assert read_collection_diagnostic(fixture.queue) == saved
    finally:
        fixture.doCleanups()


def test_safe_reader_legacy_absence_and_malformed_metadata(tmp_path):
    assert read_collection_diagnostic(tmp_path) is None
    good = dict(category="wrong_type", field="url_to", row_index=99, received_rows=101)
    assert receipt_diagnostic(good) == good
    for changed in ({"category": []}, {"field": {}}, {"row_index": 100}, {"received_rows": 102},
                    {"row_index": True}, {"field": "https://private.example"}, {"secret": "private"}):
        assert receipt_diagnostic(dict(good, **changed)) is None


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "parent_symlink", "duplicate", "nan", "oversized", "state_symlink"])
def test_sidecar_reader_refuses_unsafe_paths_and_noncanonical_json(kind, tmp_path):
    fixture = fixtures.ArrivalTests()
    fixture.setUp()
    try:
        safe = dict(category="wrong_type", field="url_to", row_index=0, received_rows=1)
        persist_collection_diagnostic(fixture.queue, safe)
        path = fixture.queue / NAME
        payload = path.read_bytes()
        alias = tmp_path / "foreign.json"
        alias.write_bytes(payload)
        queue = fixture.queue
        if kind in {"symlink", "hardlink"}:
            path.unlink()
            if kind == "symlink":
                path.symlink_to(alias)
            else:
                os.link(alias, path)
        elif kind == "parent_symlink":
            queue = tmp_path / "queue-alias"
            queue.symlink_to(fixture.queue, target_is_directory=True)
        elif kind == "duplicate":
            path.write_bytes(b'{"diagnostic":null,' + payload[1:])
        elif kind == "nan":
            value = json.loads(payload)
            value["diagnostic"]["row_index"] = float("nan")
            path.write_text(json.dumps(value))
        elif kind == "oversized":
            path.write_bytes(payload + b" " * 2048)
        else:
            state = fixture.queue / "state.json"
            alias.write_bytes(state.read_bytes())
            state.unlink()
            state.symlink_to(alias)
        assert read_collection_diagnostic(queue) is None
    finally:
        fixture.doCleanups()


def test_real_collection_source_refusal_is_durable_without_recovery_bundle(tmp_path):
    instance = vendor.source(row_changes={"snippet_right": 7})
    from linkscope.pipeline import runner

    result = runner.run_pipeline(vendor.CLIENT, list(vendor.RIVALS), vendor.settings(),
                                 outdir=tmp_path, source=instance, run_id=vendor.RUN_ID,
                                 classification_mode="host", stop_after="classify")
    assert result.status.value == "FAILED"
    saved = read_collection_diagnostic(tmp_path / jobs.QUEUE_NAME)
    assert saved["diagnostic"]["category"] == "wrong_type"
    assert saved["diagnostic"]["field"] == "snippet_right"
    assert saved["diagnostic"]["row_index"] == 0
    assert not any((tmp_path / name).exists() for name in ("raw.json", "vendor-context.json", "classified.json"))
