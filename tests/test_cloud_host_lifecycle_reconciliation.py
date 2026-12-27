"""Direct offline controls for host admission, cancellation and focused packets."""

from copy import deepcopy
from datetime import datetime, timezone
import time

import pytest

from linkscope.pipeline import _vendor_classification_jobs as jobs
from linkscope.pipeline import runner, vendor_classification as vendor
from linkscope.pipeline._vendor_classification_arrival import ReceiptObserver, require_complete
from linkscope.pipeline.status import ResultStatus
from linkscope.sources.vendor_link_context import _Capture
from tests import test_vendor_context_collection as fixtures
from tests import test_vendor_classification_jobs as job_fixtures

packet = job_fixtures.packet
receipt = job_fixtures.receipt


def raw_and_retained(count):
    saved = receipt(count=count)
    raw = {"run_id": saved["run_id"], "client": {
        "domain": saved["subject"],
        "donors": [vendor._project(row["fields"], saved["subject"]) for row in saved["rows"]],
    }, "competitors": [], "diagnostics": [
        {"code": "API_PARTIAL_DATA", "detail": "Synthetic unrelated metric warning"},
        {"code": "API_PARTIAL_DATA", "detail": "Synthetic short requested sample"},
    ]}
    retained = {"collection_run_id": saved["run_id"], "profile_id": saved["profile_id"],
                "profile_sha256": saved["profile_sha256"], "receipts": [saved]}
    return raw, retained


@pytest.mark.parametrize("count", [0, 5, 59, 100])
def test_complete_received_population_does_not_require_a_requested_minimum(count):
    raw, retained = raw_and_retained(count)
    before = deepcopy((raw, retained))
    require_complete(raw, retained)
    assert (raw, retained) == before


@pytest.mark.parametrize("kind", ["failed", "refused", "missing", "membership", "run", "private"])
def test_actual_incomplete_or_changed_classification_evidence_is_rejected(kind):
    raw, retained = raw_and_retained(5)
    saved = retained["receipts"][0]
    if kind in {"failed", "refused"}:
        saved["outcome"] = kind
    elif kind == "missing":
        retained["receipts"] = []
    elif kind == "membership":
        raw["client"]["donors"].pop()
    elif kind == "run":
        saved["run_id"] = "changed-run"
    else:
        saved["rows"][0]["fields"]["url_from"] = "https://user:password@donor.example/page"
    with pytest.raises(jobs.JobProtocolError, match="invalid_source_receipt"):
        require_complete(raw, retained)


def parsed_rows(subject, count):
    originals = fixtures.vendor_rows(subject)
    result = []
    for index in range(count):
        row = deepcopy(originals[index % len(originals)])
        domain = "sample-%03d-%s.example" % (index, subject.replace(".", "-"))
        row.update(root_name_source=domain, url_from="https://" + domain + "/story")
        result.append(row)
    return result


@pytest.mark.parametrize("count", [0, 5, 59])
def test_real_source_parser_short_and_zero_samples_reach_canonical_seal(tmp_path, monkeypatch, count):
    by_subject = {subject: parsed_rows(subject, count) for subject in fixtures.SUBJECTS}
    monkeypatch.setattr(fixtures, "vendor_rows", lambda subject: by_subject[subject])
    instance, result, _, handoff = fixtures.ready(tmp_path, monkeypatch)
    assert result.status is not ResultStatus.FAILED
    raw, retained = fixtures.read(tmp_path / "raw.json"), fixtures.read(tmp_path / "vendor-context.json")
    assert all(item["received_rows"] == count for item in retained["receipts"])
    assert all(item["outcome"] == ("zero_rows" if count == 0 else "rows") for item in retained["receipts"])
    assert any(item["code"] == "API_PARTIAL_DATA" for item in raw["diagnostics"])
    calls_before = deepcopy(instance._transport.calls)
    fixtures.complete(handoff)
    vendor.apply_handoff(tmp_path, handoff)
    assert vendor.cached_classification_valid(tmp_path, cfg=type("Cfg", (), {"classification_handoff": None})())
    assert instance._transport.calls == calls_before
    seal = (tmp_path / "vendor-classification-seal.json").read_bytes()
    with pytest.raises(vendor.VendorClassificationError):
        vendor.apply_handoff(tmp_path, handoff)
    assert (tmp_path / "vendor-classification-seal.json").read_bytes() == seal


@pytest.mark.parametrize("mode", ["private", "partial", "protocol"])
def test_lifecycle_receipt_failure_is_a_finite_failed_pipeline(tmp_path, monkeypatch, mode):
    instance = fixtures.source(row_changes={"url_from": "https://user:secret@private.example/path"}
                               if mode == "private" else None)
    if mode == "partial":
        monkeypatch.setattr(instance, "classification_backlinks", lambda *_args, **_kwargs: [])
    elif mode == "protocol":
        def invalid(*_args, **_kwargs):
            raise jobs.JobProtocolError("synthetic arbitrary source text must not escape")
        monkeypatch.setattr(ReceiptObserver, "_drain", invalid)
    result = runner.run_pipeline(
        fixtures.CLIENT, list(fixtures.RIVALS), fixtures.settings(), outdir=tmp_path,
        source=instance, run_id=fixtures.RUN_ID, classification_mode="host", stop_after="classify",
    )
    assert result.status is ResultStatus.FAILED
    assert result.error == "Vendor classification basis or response is unavailable, changed or invalid."
    assert not (tmp_path / "classification-prefix.json").exists()
    assert not (tmp_path / "vendor-classification-seal.json").exists()
    assert jobs.snapshot(tmp_path / jobs.QUEUE_NAME)["status"] == "invalid"


def active_host(queue):
    jobs.capability(queue, adapter_id="synthetic-lifecycle-control", model_subagents=True,
                    capacity=10, available_workers=10)
    claim = jobs.claim(queue, worker_id="synthetic-worker")
    args = {"job_id": claim["job_id"], "lease_id": claim["lease_id"], "worker_id": "synthetic-worker"}
    jobs.started(queue, **args, observation_kind="host_turn_started")
    return claim, args


def test_manual_response_waits_for_actual_terminal_worker_before_sealing(tmp_path, monkeypatch):
    _, _, _, handoff = fixtures.ready(tmp_path, monkeypatch)
    queue = tmp_path / jobs.QUEUE_NAME
    _, args = active_host(queue)
    fixtures.complete(handoff)
    before = (tmp_path / "classified.json").read_bytes()
    with pytest.raises(vendor.VendorClassificationError):
        vendor.apply_handoff(tmp_path, handoff)
    assert not (tmp_path / "vendor-classification-seal.json").exists()
    assert (tmp_path / "classified.json").read_bytes() == before
    assert jobs.snapshot(queue)["status"] == "frozen"
    jobs.fail(queue, **args, stopped=True, reason="worker_cancelled")
    vendor.apply_handoff(tmp_path, handoff)
    state = jobs.snapshot(queue)
    assert state["status"] == "invalid"
    assert not any(job.get("cancellation_pending") for job in state["jobs"])
    assert (tmp_path / "vendor-classification-seal.json").is_file()


def test_interrupted_manual_application_recovers_only_the_already_admitted_response(tmp_path, monkeypatch):
    _, _, _, handoff = fixtures.ready(tmp_path, monkeypatch)
    fixtures.complete(handoff)
    queue = tmp_path / jobs.QUEUE_NAME
    original = vendor._merged

    def interrupted(_validated):
        raise vendor.VendorClassificationError("Synthetic interruption before publication.")

    monkeypatch.setattr(vendor, "_merged", interrupted)
    with pytest.raises(vendor.VendorClassificationError):
        vendor.apply_handoff(tmp_path, handoff)
    state = jobs.snapshot(queue)
    assert state["manual_response_sha256"] == fixtures.digest(handoff / "response.json")
    assert not (tmp_path / "vendor-classification-seal.json").exists()
    with pytest.raises(jobs.JobProtocolError, match="manual_response_changed"):
        jobs.accept_manual_response(queue, response_sha256="f" * 64)
    monkeypatch.setattr(vendor, "_merged", original)
    vendor.apply_handoff(tmp_path, handoff)
    assert (tmp_path / "vendor-classification-seal.json").is_file()
    assert sum(event["kind"] == "manual_response_accepted" for event in jobs.snapshot(queue)["events"]) == 1


@pytest.mark.parametrize("reason", ["cancelled", "worker_failed"])
def test_invalid_queue_cannot_be_revived_by_a_manual_response(tmp_path, monkeypatch, reason):
    _, _, _, handoff = fixtures.ready(tmp_path, monkeypatch)
    queue = tmp_path / jobs.QUEUE_NAME
    _, args = active_host(queue)
    jobs.invalidate(queue, reason)
    state = jobs.snapshot(queue)
    assert any(job.get("cancellation_pending") for job in state["jobs"])
    fixtures.complete(handoff)
    with pytest.raises(vendor.VendorClassificationError):
        vendor.apply_handoff(tmp_path, handoff)
    jobs.fail(queue, **args, stopped=True, reason="worker_cancelled")
    with pytest.raises(vendor.VendorClassificationError):
        vendor.apply_handoff(tmp_path, handoff)
    assert not (tmp_path / "vendor-classification-seal.json").exists()
    assert jobs.snapshot(queue)["status"] == "invalid"


@pytest.mark.parametrize("count", [0, 1, 49, 50, 51, 359, 700])
def test_focused_row_packets_keep_exact_membership_order_and_bytes(count):
    records = [receipt("subject-%d.example" % index, min(100, count - index * 100))
               for index in range((count + 99) // 100)]
    source = packet(records)
    shards = jobs.partition(source)
    expected = [item["donor_id"] for item in source["donors"]]
    actual = [item["donor_id"] for shard in shards for item in shard["donors"]]
    assert len(actual) == len(set(actual)) == len(expected)
    assert set(actual) == set(expected)
    assert sum(shard["received_rows"] for shard in shards) == count
    assert len(shards) >= min(10, count)
    assert all(0 < shard["received_rows"] <= jobs.TARGET_JOB_ROWS for shard in shards)
    assert all(len(jobs._bytes(shard)) <= jobs.MAX_JOB_BYTES for shard in shards)
    positions = {value: index for index, value in enumerate(expected)}
    for shard in shards:
        assert [positions[item["donor_id"]] for item in shard["donors"]] == sorted(
            positions[item["donor_id"]] for item in shard["donors"])
        assert all(item in source["donors"] for item in shard["donors"])
    assert jobs.partition(source) == shards
    if count == 700:
        assert len(shards) == 14


def test_indivisible_large_donor_uses_one_bounded_explicit_exception():
    source = packet([receipt(count=59)])
    donor = source["donors"][0]
    donor["rows"] = [row for item in source["donors"] for row in item["rows"]]
    donor["source_row_ids"] = [row["row_id"] for row in donor["rows"]]
    source["donors"] = [donor]
    source["unique_donors"] = 1
    shards = jobs.partition(source)
    assert len(shards) == 1 and shards[0]["received_rows"] == 59
    assert shards[0]["donors"] == [donor]
    assert len(jobs._bytes(shards[0])) <= jobs.MAX_JOB_BYTES
    donor["rows"] = donor["rows"] * 2
    with pytest.raises(jobs.JobProtocolError, match="donor_group_row_limit"):
        jobs.partition(source)


def test_nullable_global_clock_keeps_original_start_and_finite_120_second_lease(tmp_path, monkeypatch):
    fixture = job_fixtures.QueueTests()
    fixture.setUp()
    try:
        now = time.time()
        binding = dict(fixture.binding, deadline_unix=None)
        queue = tmp_path / jobs.QUEUE_NAME
        jobs.create(queue, binding, lease_seconds=120)
        jobs.enqueue(queue, packet([receipt(count=1)]), [receipt(count=1)])
        jobs.capability(queue, adapter_id="synthetic-clock-control", model_subagents=True,
                        capacity=1, available_workers=1)
        claim = jobs.claim(queue, worker_id="worker")
        assert now + 119 <= claim["deadline_unix"] <= time.time() + 120
        assert jobs.snapshot(queue)["binding"] == binding
        monkeypatch.setattr(jobs.time, "time", lambda: claim["deadline_unix"] + 1)
        state = jobs.snapshot(queue)
        assert state["status"] == "collecting"
        assert state["jobs"][0]["cancellation_pending"] is True
        assert state["binding"]["started_unix"] == binding["started_unix"]
        with pytest.raises(jobs.JobProtocolError, match="pending_worker_cancellation"):
            jobs.accept_manual_response(queue, response_sha256="e" * 64)
    finally:
        fixture.doCleanups()


def test_nullable_observer_does_not_expire_its_global_context(tmp_path):
    fixture = job_fixtures.QueueTests()
    fixture.setUp()
    try:
        queue = tmp_path / jobs.QUEUE_NAME
        binding = dict(fixture.binding, deadline_unix=None)
        jobs.create(queue, binding)
        capture = _Capture(object(), binding["collection_run_id"])
        saved = receipt(count=0)
        saved["collected_at"] = datetime.now(timezone.utc).isoformat()
        with ReceiptObserver(capture, queue, binding):
            capture.append(saved)
        assert jobs.snapshot(queue)["status"] == "collecting"
        assert len(jobs.snapshot(queue)["sources"]) == 1
    finally:
        fixture.doCleanups()
