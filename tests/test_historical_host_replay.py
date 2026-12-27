"""Offline saved-source HOST admission, immutable provenance and full resume."""

from copy import deepcopy
from pathlib import Path
import socket

import pytest

from linkscope.network_guard import NetworkGuardDenied
from linkscope.pipeline import _vendor_classification_jobs as jobs
from linkscope.pipeline import _vendor_classification_replay as replay
from linkscope.pipeline import vendor_classification as vendor
from linkscope.pipeline.historical_import import (
    HistoricalImportError, prepare_historical_import, recompute_imported_collection,
    validate_historical_inputs,
)
from linkscope.pipeline.status import ResultStatus
from tests.test_historical_offline_import import synthetic_collection as _synthetic_collection
from tests.test_vendor_context_collection import complete, prefix, read, write
from tools.import_historical_collection import main


@pytest.fixture
def synthetic_collection(tmp_path):
    return _synthetic_collection.__wrapped__(tmp_path)


def prepare(source, out, *, retained=None):
    data = validate_historical_inputs(source)
    prepare_historical_import(data, out, classification_mode="host", retained_context=retained)
    result = recompute_imported_collection(out, stop_after="classify")
    assert result.operator_message == "AWAITING_CLASSIFICATION_RESPONSE"
    assert not (out / "analysis.json").exists()
    return out / vendor.HANDOFF_NAME


def finish_queue(out):
    queue = out / jobs.QUEUE_NAME
    jobs.capability(queue, adapter_id="synthetic-offline", model_subagents=True, capacity=2, available_workers=2)
    sequence = 0
    while True:
        sequence += 1
        worker = "synthetic-%s" % sequence
        claim = jobs.claim(queue, worker_id=worker)
        if claim is None:
            break
        shard = read(Path(claim["packet_path"]))
        results = [dict(donor_id=donor["donor_id"], category="other", confidence="low",
                        reason="Synthetic retained-data abstention.", evidence_refs=[], network_refs=[])
                   for donor in shard["donors"]]
        write(Path(claim["response_path"]), dict(contract=jobs.SHARD_CONTRACT,
              **{key: claim[key] for key in ("session_sha256", "job_id", "lease_id", "attempt", "packet_sha256")},
              results=results))
        lease = dict(job_id=claim["job_id"], lease_id=claim["lease_id"], worker_id=worker)
        jobs.started(queue, **lease, observation_kind="host_turn_started")
        jobs.ended(queue, **lease, observation_kind="host_turn_ended")
        jobs.complete(queue, **lease)
    vendor.assemble_jobs(out)


def test_raw_only_replay_rebuilds_baseline_and_uses_typed_unavailable_context(synthetic_collection, tmp_path):
    source = synthetic_collection
    old = read(source / "classified.json")
    for row in old["donors"]:
        row.update(primary_category="articles", all_categories=["articles"])
    write(source / "classified.json", old)
    original = {name: (source / name).read_bytes() for name in ("raw.json", "classified.json")}
    out = tmp_path / "import"
    handoff = prepare(source, out)
    packet = read(handoff / "packet.json")
    assert packet["contract"] == {"id": "vendor-classification", "version": 2}
    assert packet["profile_id"] == "legacy10"
    assert read(out / "run-manifest.json")["input"]["settings"]["classification"]["profile_id"] == "legacy10"
    assert read(out / replay.NAME)["profile_id"] == packet["profile_id"]
    assert packet["availability"]["context"].startswith("unavailable:")
    assert not (out / "vendor-context.json").exists()
    projection = read(out / replay.RAW_CONTEXT_NAME)
    assert projection["contract"] == replay.PROJECTION
    assert all("endpoint" not in receipt and "request_fingerprint" not in receipt for receipt in projection["receipts"])
    assert read(out / "classified.json")["donors"] != old["donors"]
    assert (out / "raw.json").read_bytes() == original["raw.json"]
    clock = (out / "run-start.json").read_bytes()
    identity = (handoff / "identity.json").read_bytes()
    # Reopening the fresh 600-second queue uses the original creation options.
    vendor.prepare_handoff(out, handoff)
    assert jobs.snapshot(out / jobs.QUEUE_NAME)["lease_seconds"] == 600
    assert (handoff / "identity.json").read_bytes() == identity
    finish_queue(out)
    result = recompute_imported_collection(out, stop_after="plan")
    assert result.status is not ResultStatus.FAILED, result.error
    assert result.ran == ("classify", "analyze", "tariffs", "forecast", "plan")
    assert "collect" not in result.ran
    assert vendor.cached_classification_valid(out, cfg=None)
    assert (out / "run-start.json").read_bytes() == clock
    assert original == {name: (source / name).read_bytes() for name in original}
    resumed = recompute_imported_collection(out, stop_after="plan")
    assert resumed.status is not ResultStatus.FAILED, resumed.error
    assert "classify" not in resumed.ran and (out / "run-start.json").read_bytes() == clock


def test_vendor_context_is_unchanged_and_binds_original_capture_to_fresh_invocation(tmp_path, monkeypatch):
    source = tmp_path / "old"
    prefix(source, monkeypatch)
    names = ("raw.json", "classified.json", "vendor-context.json", "run-start.json", "run-manifest.json")
    original = {name: (source / name).read_bytes() for name in names}
    out = tmp_path / "new"
    handoff = prepare(source, out, retained=source / "vendor-context.json")
    retained = read(source / "vendor-context.json")
    admission = read(out / replay.NAME)
    assert (out / "vendor-context.json").read_bytes() == original["vendor-context.json"]
    assert admission["original_manifest_fingerprint"] == retained["manifest_fingerprint"]
    assert admission["manifest_fingerprint"] != retained["manifest_fingerprint"]
    assert admission["captured_at"] == read(source / "raw.json")["produced_at"]
    assert admission["invocation"]["invocation_id"] != read(source / "run-start.json")["invocation_id"]
    assert read(handoff / "packet.json")["profile_id"] == "vendor-context-v1"
    assert read(out / "run-manifest.json")["input"]["settings"]["classification"]["profile_id"] == admission["profile_id"]
    complete(handoff, predictions=lambda donor: "articles" if donor["donor_domain"].startswith("story-") else "other")
    result = recompute_imported_collection(out, stop_after="plan")
    assert result.status is not ResultStatus.FAILED, result.error
    fresh = read(out / "classified.json")
    assert any(row["method"] == "llm" and row["primary_category"] == "articles" for row in fresh["donors"])
    assert original == {name: (source / name).read_bytes() for name in names}


@pytest.mark.parametrize("artifact", ["raw.json", replay.RAW_CONTEXT_NAME, replay.NAME, "run-start.json",
                                      "classification-baseline.json"])
def test_changed_replay_evidence_refuses_before_any_downstream(synthetic_collection, tmp_path, artifact):
    out = tmp_path / "new"
    prepare(synthetic_collection, out)
    path = out / artifact
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises((ValueError, HistoricalImportError)):
        recompute_imported_collection(out)
    assert not (out / "analysis.json").exists()


@pytest.mark.parametrize("mutation", ["absent", "duplicate", "foreign", "partial", "malformed"])
def test_explicit_vendor_context_cannot_downgrade_or_rewrite(synthetic_collection, tmp_path, monkeypatch, mutation):
    old = tmp_path / "old"
    prefix(old, monkeypatch)
    path = tmp_path / "context.json"
    retained = read(old / "vendor-context.json")
    if mutation == "duplicate":
        retained["receipts"][1] = deepcopy(retained["receipts"][0])
    elif mutation == "partial":
        retained["receipts"].pop()
    elif mutation == "foreign":
        retained["receipts"][0]["subject"] = "foreign.example"
    write(path, retained)
    if mutation == "malformed":
        path.write_bytes(b'{"receipts":[],"receipts":[]}')
    if mutation == "absent":
        path.unlink()
    data = validate_historical_inputs(old)
    with pytest.raises((ValueError, OSError)):
        prepare_historical_import(data, tmp_path / "failed", classification_mode="host", retained_context=path)
    assert not (tmp_path / "failed" / jobs.QUEUE_NAME).exists()


def test_mode_downgrade_force_collect_and_legacy_host_switch_are_rejected(synthetic_collection, tmp_path):
    out = tmp_path / "host"
    prepare(synthetic_collection, out)
    for kwargs in ({"classification_mode": "off"}, {"force_from": "collect"}, {"force_from": "classify"}):
        with pytest.raises(HistoricalImportError):
            recompute_imported_collection(out, **kwargs)
    data = validate_historical_inputs(synthetic_collection)
    with pytest.raises(HistoricalImportError):
        prepare_historical_import(data, out, classification_mode="host", force=True)
    legacy = tmp_path / "legacy"
    prepare_historical_import(data, legacy)
    with pytest.raises(HistoricalImportError):
        recompute_imported_collection(legacy, classification_mode="host")
    with pytest.raises(NetworkGuardDenied):
        socket.getaddrinfo("synthetic.example", 443)


def test_cli_persists_explicit_host_mode_on_continuation(synthetic_collection, tmp_path, capsys):
    out = tmp_path / "cli"
    assert main(["--input-dir", str(synthetic_collection), "--outdir", str(out),
                 "--classification", "host", "--recompute", "--stop-after", "classify"]) == 0
    before = (out / "run-start.json").read_bytes()
    assert main(["--outdir", str(out), "--continue-classification", "--stop-after", "classify"]) == 0
    assert (out / "run-start.json").read_bytes() == before
    import json

    receipt = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert receipt["status"] == "AWAITING_CLASSIFICATION_RESPONSE"
    assert receipt["host_queue"] == str(out / jobs.QUEUE_NAME)
    assert "--continue-classification" in receipt["continuation_argv"]
    assert receipt["report"] is None and receipt["client_approved"] is False


@pytest.mark.parametrize("report_stage", ["report", "7", " REPORT "])
def test_full_replay_host_narrative_and_bound_report_suffix_have_no_source_or_clock_reset(
        synthetic_collection, tmp_path, monkeypatch, report_stage):
    from linkscope.narrative.cli import main as narrative_main
    from linkscope.pipeline import runner
    from linkscope.pipeline.report_binding import is_valid_bound_report
    from tests.donor_read_fakes import write_author_response
    from tests.test_historical_import_narrative_acceptance import _assert_mandatory_final_artifacts

    out = tmp_path / "full"
    prepare(synthetic_collection, out)
    monkeypatch.setattr(runner, "resolve_source", lambda *args, **kwargs: pytest.fail("No source during replay"))
    finish_queue(out)
    result = recompute_imported_collection(out, stop_after="plan", narrative_mode="host")
    assert result.status is not ResultStatus.FAILED, result.error
    frozen = {name: (out / name).read_bytes() for name in
              ("raw.json", "classified.json", "vendor-classification.json", "run-start.json")}
    monkeypatch.setattr(vendor, "_apply_handoff_under_claim", lambda *args, **kwargs: pytest.fail("No second apply"))
    resumed = recompute_imported_collection(out, stop_after="plan", narrative_mode="host")
    assert resumed.status is not ResultStatus.FAILED, resumed.error
    assert frozen == {name: (out / name).read_bytes() for name in frozen}
    narrative = out / ".narrative-handoff"
    assert narrative_main(["prepare", "--outdir", str(out), "--handoff", str(narrative), "--provider", "host"]) == 0
    # A synthetic provider authors a fresh response against this HOST handoff;
    # this verifies routing and validation, not a real host model invocation.
    write_author_response(narrative)
    assert narrative_main(["validate", "--handoff", str(narrative)]) == 0
    report = recompute_imported_collection(out, force_from=report_stage, narrative_mode="host",
                                          narrative_handoff=narrative)
    assert report.status is not ResultStatus.FAILED, report.error
    assert report.ran == ("report",)
    assert is_valid_bound_report(out / "report.xlsx")
    _assert_mandatory_final_artifacts(out)
    assert frozen == {name: (out / name).read_bytes() for name in frozen}


@pytest.mark.parametrize("force_from", [
    "collection", " COLLECT ", "1", "classifier", " CLASSIFY ", "2",
    "analyze", "analysis", "3", "tariffs", "4", "forecast", "5", "plan", "6",
    "unknown-stage", "collector",
])
def test_host_replay_force_aliases_unknown_and_unsupported_suffixes_refuse_before_handoff(
        synthetic_collection, tmp_path, monkeypatch, force_from):
    from linkscope.pipeline.stages import PipelineError

    out = tmp_path / "force-guard"
    prepare(synthetic_collection, out)
    names = ("raw.json", "run-start.json", replay.NAME, jobs.QUEUE_NAME + "/state.json")
    before = {name: (out / name).read_bytes() for name in names}
    monkeypatch.setattr(vendor, "prepare_handoff", lambda *args, **kwargs: pytest.fail("Force guard must run first"))
    expected = PipelineError if force_from in {"unknown-stage", "collector"} else HistoricalImportError
    with pytest.raises(expected):
        recompute_imported_collection(out, force_from=force_from)
    assert before == {name: (out / name).read_bytes() for name in names}
    assert not (out / "analysis.json").exists()


@pytest.mark.parametrize("field,value", [
    ("country", "FOREIGN"), ("taxonomy", "tza"), ("profile_id", "vendor-context-v1"),
    ("profile_sha256", "0" * 64), ("run_start_sha256", "0" * 64),
    ("started_unix", 1), ("deadline_unix", 9_999_999_999), ("prompt_sha256", "0" * 64),
    ("schema_sha256", "0" * 64), ("policy_sha256", "0" * 64), ("code_sha256", "0" * 64),
])
def test_direct_replay_queue_source_gate_checks_every_canonical_binding(synthetic_collection, tmp_path, field, value):
    out = tmp_path / "gate"
    handoff = prepare(synthetic_collection, out)
    binding = deepcopy(jobs.snapshot(out / jobs.QUEUE_NAME)["binding"])
    binding[field] = value
    receipts = read(out / replay.RAW_CONTEXT_NAME)["receipts"]
    with pytest.raises(jobs.JobProtocolError, match="invalid_replay_source"):
        jobs._checked_sources(read(handoff / "packet.json"), receipts, binding)


def test_replay_source_gate_enforces_packet_byte_limit_before_branch(synthetic_collection, tmp_path, monkeypatch):
    out = tmp_path / "limit"
    handoff = prepare(synthetic_collection, out)
    binding = jobs.snapshot(out / jobs.QUEUE_NAME)["binding"]
    monkeypatch.setattr(jobs, "MAX_PACKET_BYTES", 1)
    with pytest.raises(jobs.JobProtocolError, match="packet_limit"):
        jobs._checked_sources(read(handoff / "packet.json"), read(out / replay.RAW_CONTEXT_NAME)["receipts"], binding)
