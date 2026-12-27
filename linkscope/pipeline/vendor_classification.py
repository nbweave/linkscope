"""Bound collection-time host classification; no source or model invocation."""

from __future__ import annotations

import argparse
from functools import wraps
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import sys
import time
from types import SimpleNamespace
import warnings
from typing import Any, Mapping

from jsonschema import Draft202012Validator, FormatChecker

from linkscope.collect._projection import _donor
from linkscope.collect.models import Scratch
from linkscope.modules.classify import classify, resolve_donor_domain
from linkscope.modules.classify_rules import CATEGORIES, CATEGORY_PRIORITY, pick_primary
from linkscope.modules.collect import AHREFS_LINK_TYPES
from linkscope.pipeline import _vendor_classification_context as _context
from linkscope.pipeline import _vendor_classification_merge as _merge
from linkscope.pipeline import _vendor_classification_policy as _policy
from linkscope.pipeline import _vendor_classification_response as _response
from linkscope.pipeline import _vendor_classification_replay as _replay
from linkscope.pipeline._run_start import _valid_start, run_start_matches
from linkscope.pipeline.manifest import _tree_hash, settings_descriptor, verify_stored_manifest_identity
from linkscope.pipeline.outdir_lock import OutdirWriterClaim, claim_outdir_writer
from linkscope.pipeline.stages import PipelineError
from linkscope.pipeline.settings import PipelineSettings
from linkscope.pipeline.time_policy import deadline_expired
from linkscope.sources.base import CLASSIFICATION_FIELDS, parse_classification_backlink
from linkscope.sources.classification_profiles import profile_for_source, resolve_classification_profile
from linkscope.sources.vendor_link_context import _validate_row

_ROOT = Path(__file__).resolve().parents[2]
_SCHEMA = _ROOT / "design/schemas/vendor-classification-response.schema.json"
_PROMPT = _ROOT / "docs/contracts/vendor-classification-prompt-v1.xml"
_PROFILE_ID = "vendor-context-v1"
_POLICY = _policy.POLICY_ID
_MAX_STAGE = 104_857_600
_MAX_PACKET = 8 * 1024 * 1024
_MAX_RESPONSE = 4 * 1024 * 1024
HANDOFF_NAME = ".classification-handoff"
INPUT_NAMES = ("identity.json", "packet.json", "prompt.xml", "response.schema.json", "response.json")
SNAPSHOT_NAMES = (
    _replay.NAME, _replay.RAW_CONTEXT_NAME,
    "vendor-context.json", "classification-baseline.json", "classification-prefix.json",
    "vendor-classification.json", "vendor-classification-seal.json", "donor-reads.json",
    *(HANDOFF_NAME + "/" + name for name in INPUT_NAMES),
)


class VendorClassificationError(PipelineError, ValueError):
    """Finite diagnostics only; source values never cross this boundary."""


def _guard(function):
    @wraps(function)
    def guarded(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except VendorClassificationError:
            raise
        except Exception:
            raise VendorClassificationError("Vendor classification basis or response is unavailable, changed or invalid.") from None
    return guarded


def _path(path: Path | str) -> Path:
    value = Path(path).absolute()
    _context.require(not any(item.is_symlink() or item.is_junction() for item in (value, *value.parents)))
    return value


def _read(path: Path, limit: int = _MAX_STAGE) -> bytes:
    path = _path(path)
    before = path.stat()
    _context.require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and before.st_size <= limit)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as handle:
        _context.require(_file_identity(before) == _file_identity(os.fstat(handle.fileno())))
        value = handle.read(limit + 1)
        after = os.fstat(handle.fileno())
    _context.require(len(value) == before.st_size and len(value) <= limit)
    _context.require(_file_identity(before) == _file_identity(after) == _file_identity(_path(path).stat()))
    return value


def _file_identity(value: os.stat_result) -> tuple[int, ...]:
    return (value.st_dev, value.st_ino, value.st_mode, value.st_nlink, value.st_size,
            value.st_mtime_ns, value.st_ctime_ns)


def _pairs(items):
    result = dict(items)
    _context.require(len(result) == len(items))
    return result


def _number(value):
    parsed = float(value)
    _context.require(math.isfinite(parsed))
    return parsed


def _constant(_value):
    raise ValueError("Nonfinite vendor JSON is invalid.")


def _decode(payload: bytes) -> Any:
    return json.loads(payload.decode("utf-8"), object_pairs_hook=_pairs,
                      parse_constant=_constant, parse_float=_number)


def _json(path: Path, limit: int = _MAX_STAGE) -> Mapping[str, Any]:
    value = _decode(_read(path, limit))
    _context.require(type(value) is dict)
    return value


def _bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")


def _sha(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _new(path: Path, payload: bytes) -> None:
    path = _path(path)
    if path.exists():
        _context.require(_read(path) == payload)
        return
    with path.open("xb") as handle:
        handle.write(payload)


def _atomic(path: Path, payload: bytes) -> None:
    path = _path(path)
    temporary = _path(path.with_name(path.name + ".tmp"))
    created = False
    try:
        with temporary.open("xb") as handle:
            created = True
            handle.write(payload)
        temporary.replace(path)
    finally:
        if created:
            temporary.unlink(missing_ok=True)


def _schema_valid(document: Any, filename: str) -> None:
    schema = _json(_ROOT / "design/schemas" / filename)
    _context.require(not any(Draft202012Validator(schema, format_checker=FormatChecker()).iter_errors(document)))


def _code_sha256() -> str:
    paths = [Path(__file__), *Path(__file__).parent.glob("_vendor_classification*.py")]
    return _context.digest({str(path.relative_to(_ROOT)): _sha(_read(path, 1024 * 1024))
                            for path in sorted(paths)})


@_guard
def job_binding(outdir, *, collection_run_id, profile_id, profile_sha256, country, taxonomy):
    """Use the already-admitted invocation before raw/context are complete."""
    outdir = _path(outdir)
    manifest = _json(outdir / "run-manifest.json")
    _context.require(verify_stored_manifest_identity(manifest))
    clock_bytes = _read(outdir / "run-start.json", 65536)
    clock = _decode(clock_bytes)
    _context.require(_valid_start(clock) and not deadline_expired(clock["deadline_unix"]))
    replay = manifest.get("imported_provenance", {}).get("classification_replay_sha256")
    admission = _replay.validate(outdir, manifest, clock_bytes=clock_bytes)[0] if replay else None
    profile = resolve_classification_profile(admission["profile_id"] if admission else _PROFILE_ID)
    _context.require(profile_id == profile.id and profile_sha256 == profile.sha256)
    return {
        "invocation_id": clock["invocation_id"], "collection_run_id": collection_run_id,
        "started_unix": clock["started_unix"], "deadline_unix": clock["deadline_unix"],
        "run_start_sha256": _sha(clock_bytes), "manifest_fingerprint": manifest["fingerprint"],
        "profile_id": profile_id, "profile_sha256": profile_sha256,
        "country": country, "taxonomy": taxonomy, "code_sha256": _code_sha256(),
        "policy_id": _POLICY, "policy_sha256": _policy.POLICY_SHA256,
        "prompt_sha256": _sha(_read(_PROMPT, 1024 * 1024)),
        "schema_sha256": _sha(_read(_SCHEMA, 1024 * 1024)),
        **(_replay.binding_fields(outdir, admission) if admission else {}),
    }


def _project(fields, subject):
    parsed = parse_classification_backlink(fields, CLASSIFICATION_FIELDS)
    return _donor(parsed, Scratch(), subject, AHREFS_LINK_TYPES)


@_guard
def build_context_record(raw_bytes, receipts, *, collection_run_id, manifest_fingerprint, profile_sha256):
    profile = resolve_classification_profile(_PROFILE_ID)
    _context.require(profile_sha256 == profile.sha256)
    return _context.context_record(
        raw_bytes, _decode(raw_bytes), receipts, run_id=collection_run_id,
        manifest_fingerprint=manifest_fingerprint, profile_id=profile.id,
        profile_sha256=profile.sha256, fields=CLASSIFICATION_FIELDS,
        validate_row=_validate_row, project=_project, resolve=resolve_donor_domain,
    )


@_guard
def assert_source_profile(source) -> None:
    _context.require(profile_for_source(source).id == _PROFILE_ID)
    _context.require(callable(getattr(source, "_capture_classification_context", None)))


def _held_claim(outdir: Path, claim: Any) -> None:
    _context.require(type(claim) is OutdirWriterClaim and claim.held)
    _context.require(_path(claim.path.parent) == _path(outdir))


@_guard
def _seal_prefix_under_claim(outdir, *, claim):
    outdir = _path(outdir)
    _held_claim(outdir, claim)
    raw = _read(outdir / "raw.json")
    baseline = _read(outdir / "classified.json")
    _schema_valid(_decode(baseline), "classified.schema.json")
    clock_bytes = _read(outdir / "run-start.json")
    _context.require(_valid_start(_decode(clock_bytes)))
    _new(outdir / "classification-baseline.json", baseline)
    dom_path = outdir / "donor-reads.json"
    dom = _read(dom_path) if dom_path.exists() else None
    manifest = _json(outdir / "run-manifest.json")
    replay = manifest.get("imported_provenance", {}).get("classification_replay_sha256")
    context_path = outdir / ("vendor-context.json" if not replay else
                             ("vendor-context.json" if _json(outdir / _replay.NAME)["context_kind"] == "retained_vendor"
                              else _replay.RAW_CONTEXT_NAME))
    _new(outdir / "classification-prefix.json", _bytes({
        "contract": {"id": "vendor-classification-prefix", "version": 1},
        "raw_sha256": _sha(raw), "context_sha256": _sha(_read(context_path)),
        "baseline_sha256": _sha(baseline), "dom_sha256": None if dom is None else _sha(dom),
        "clock_sha256": _sha(clock_bytes), "original_clock": clock_bytes.decode("utf-8"),
    }))


def _check_dom(outdir, prefix, raw_sha, run_id, clock):
    path = outdir / "donor-reads.json"
    expected = prefix["dom_sha256"]
    _context.require(path.exists() == (expected is not None))
    if expected is not None:
        _context.require(_sha(_read(path)) == expected)
        dom = _json(path)
        _context.require(dom["raw_sha256"] == raw_sha and dom["run_id"] == run_id)
        _context.require(dom["started_unix"] == clock["started_unix"])
        _context.require(dom["contract"] == "donor-reads" and type(dom["version"]) is int and dom["version"] == 1)
        status = dom["status"]
        _context.require(type(status) is str and len(status) <= 100
                         and (status == "complete" or status.startswith("discarded:")))


def _basis_document(outdir, name, field, prefix, freeze_baseline):
    path = outdir / name
    if name == "classification-baseline.json" and freeze_baseline and not path.exists():
        path = outdir / "classified.json"
    payload = _read(path)
    _context.require(_sha(payload) == prefix[field])
    return _decode(payload)


def _basis(outdir, *, historical=False, applied=False, freeze_baseline=False):
    outdir = _path(outdir)
    manifest = _json(outdir / "run-manifest.json")
    _context.require(verify_stored_manifest_identity(manifest))
    _context.require(manifest["hashes"]["code_sha256"] == _tree_hash(
        [_ROOT / "linkscope"], suffixes={".py"}, exclude_parts={"tests"}))
    _context.require(manifest["hashes"]["schema_sha256"] == _tree_hash(
        [_ROOT / "design/schemas"], suffixes={".json"}))
    prefix = _json(outdir / "classification-prefix.json")
    clock_bytes = prefix["original_clock"].encode("utf-8")
    clock = _decode(clock_bytes)
    _context.require(_valid_start(clock) and _sha(clock_bytes) == prefix["clock_sha256"])
    if not historical:
        _context.require(_read(outdir / "run-start.json") == clock_bytes)
        _context.require(not deadline_expired(clock["deadline_unix"]))
    raw = _basis_document(outdir, "raw.json", "raw_sha256", prefix, freeze_baseline)
    baseline = _basis_document(outdir, "classification-baseline.json", "baseline_sha256", prefix, freeze_baseline)
    if not applied:
        _context.require(_sha(_read(outdir / "classified.json")) == prefix["baseline_sha256"])
    context = _basis_context(outdir, manifest, prefix, clock_bytes, freeze_baseline)
    _schema_valid(raw, "raw.schema.json")
    _schema_valid(baseline, "classified.schema.json")
    keys = {(row["subject_domain"], row["donor_domain"]) for row in baseline["donors"]}
    expected = {(subject["domain"], resolve_donor_domain(row)) for subject in _context.subjects(raw)
                for row in subject.get("donors") or []}
    _context.require(keys == expected and len(keys) == len(baseline["donors"]))
    _check_dom(outdir, prefix, prefix["raw_sha256"], raw["run_id"], clock)
    return manifest, prefix, clock, raw, context, baseline


def _basis_context(outdir, manifest, prefix, clock_bytes, freeze_baseline):
    if manifest.get("imported_provenance", {}).get("classification_replay_sha256"):
        admission, retained = _replay.validate(outdir, manifest, clock_bytes=clock_bytes)
        _context.require(admission["context_sha256"] == prefix["context_sha256"])
        return retained
    retained = _basis_document(outdir, "vendor-context.json", "context_sha256", prefix, freeze_baseline)
    rebuilt = build_context_record(_read(outdir / "raw.json"), retained["receipts"],
                                   collection_run_id=retained["collection_run_id"],
                                   manifest_fingerprint=manifest["fingerprint"],
                                   profile_sha256=retained["profile_sha256"])
    _context.require(rebuilt == retained)
    return retained


def _identity(outdir, basis, packet_bytes, prompt, schema):
    manifest, prefix, clock, raw, _, _ = basis
    return {
        "contract": {"id": "vendor-classification", "version": 1}, "run_id": raw["run_id"],
        "invocation_id": clock["invocation_id"], "started_unix": clock["started_unix"],
        "deadline_unix": clock["deadline_unix"], "run_start_sha256": prefix["clock_sha256"],
        "raw_sha256": prefix["raw_sha256"], "context_sha256": prefix["context_sha256"],
        "baseline_sha256": prefix["baseline_sha256"], "dom_sha256": prefix["dom_sha256"],
        "prefix_sha256": _sha(_read(outdir / "classification-prefix.json")),
        "manifest_fingerprint": manifest["fingerprint"], "code_sha256": _code_sha256(),
        "policy_id": _POLICY, "policy_sha256": _policy.POLICY_SHA256,
        "packet_sha256": _sha(packet_bytes), "prompt_sha256": _sha(prompt), "schema_sha256": _sha(schema),
        **({"replay_admission_sha256": manifest["imported_provenance"]["classification_replay_sha256"]}
           if manifest.get("imported_provenance", {}).get("classification_replay_sha256") else {}),
    }


def _prepared(outdir, basis):
    manifest, _, _, raw, context, _ = basis
    packet = _context.packet(raw, context, taxonomy=manifest["input"]["settings"]["taxonomy"], resolve=resolve_donor_domain)
    payload = _bytes(packet)
    _context.require(len(payload) <= _MAX_PACKET)
    prompt, schema = _read(_PROMPT, 1024 * 1024), _read(_SCHEMA, 1024 * 1024)
    return packet, {"packet.json": payload, "prompt.xml": prompt, "response.schema.json": schema}, _identity(outdir, basis, payload, prompt, schema)


@_guard
def prepare_handoff(outdir, handoff):
    outdir, handoff = _path(outdir), _path(handoff)
    with claim_outdir_writer(outdir):
        basis = _basis(outdir, freeze_baseline=True)
        if not (outdir / "classification-baseline.json").exists():
            _new(outdir / "classification-baseline.json", _read(outdir / "classified.json"))
        packet, files, identity = _prepared(outdir, basis)
        if handoff.exists():
            existing = _json(handoff / "identity.json")
            _context.require({key: value for key, value in existing.items() if key != "ready_unix"} == identity)
            _context.require(all(_read(handoff / name) == value for name, value in files.items()))
        else:
            handoff.mkdir(parents=True, exist_ok=False)
            identity["ready_unix"] = time.time()
            files["identity.json"] = _bytes(identity)
            for name, payload in files.items():
                _new(handoff / name, payload)
        _basis(outdir)
        _freeze_jobs(outdir, packet, _json(handoff / "identity.json"), basis)
    return {"status": "AWAITING_CLASSIFICATION_RESPONSE", "handoff": str(handoff),
            "host_queue": str(outdir / ".classification-jobs"),
            "report": None, "provisional_report": None, "client_approved": False}


def _freeze_jobs(outdir, packet, identity, basis):
    from linkscope.pipeline import _vendor_classification_jobs as jobs
    from linkscope.pipeline._vendor_classification_arrival import require_complete

    replay = basis[0].get("imported_provenance", {}).get("classification_replay_sha256")
    if not replay:
        require_complete(basis[3], basis[4])
    retained = basis[4]
    queue = outdir / jobs.QUEUE_NAME
    binding = job_binding(outdir, collection_run_id=retained["collection_run_id"],
                          profile_id=retained["profile_id"], profile_sha256=retained["profile_sha256"],
                          country=packet["country"], taxonomy=packet["taxonomy"])
    options, carried = _replay.queue_options(outdir, basis[0]) if replay else ({}, None)
    jobs.create(queue, binding, requested_workers=10, **options)
    return jobs.freeze(queue, packet, identity, retained["receipts"], basis[-1],
                       **({} if carried is None else {"carried": carried}))


@_guard
def assemble_jobs(outdir, *, queue=None, handoff=None):
    """Reconcile the queue, publish one response, then use canonical validation."""
    from linkscope.pipeline import _vendor_classification_jobs as jobs

    outdir = _path(outdir)
    queue = _path(queue or outdir / jobs.QUEUE_NAME)
    handoff = _path(handoff or outdir / HANDOFF_NAME)
    _context.require(queue == outdir / jobs.QUEUE_NAME)
    with claim_outdir_writer(outdir):
        if (outdir / "vendor-classification.json").exists():
            validated = validate_continuation(handoff, outdir=outdir)
            _context.require(jobs.snapshot(queue, compact=True)["status"] == "assembled")
            _context.require(_sha(_read(queue / "response.json", _MAX_RESPONSE)) == validated["response_sha256"])
            return {"status": "ASSEMBLED", "response_path": str(handoff / "response.json"),
                    "donors": len(validated["packet"]["donors"]), "classification_applied": True}
        basis = _basis(outdir)
        packet, files, expected = _prepared(outdir, basis)
        identity = _json(handoff / "identity.json", 65536)
        _context.require({key: value for key, value in identity.items() if key != "ready_unix"} == expected)
        _context.require(all(_read(handoff / name, _MAX_PACKET) == payload for name, payload in files.items()))
        _freeze_jobs(outdir, packet, identity, basis)
        answer = jobs.assemble(queue)
        _schema_valid(answer, "vendor-classification-response.schema.json")
        _response.validate(answer, packet, identity, basis[-1], CATEGORIES)
        _new(handoff / "response.json", _bytes(answer))
        _validated(handoff, outdir)
    return {"status": "ASSEMBLED", "response_path": str(handoff / "response.json"),
            "donors": len(packet["donors"]), "classification_applied": False}


def record_job_phase(outdir, phase):
    """Optional timing from the automatic route; manual handoffs stay valid."""
    from linkscope.pipeline import _vendor_classification_jobs as jobs

    try:
        queue = _path(outdir) / jobs.QUEUE_NAME
        if queue.is_dir():
            state = jobs.snapshot(queue, compact=True)
            if state["status"] != "assembled":
                return None
            if any(event["kind"] == phase for event in state["events"]):
                return {"status": "already_recorded", "phase": phase}
            at_unix = None
            if phase == "narrative_ready":
                # A recovered launcher checkpoint retains the original ready
                # receipt; finishing its publication is not a new ready time.
                at_unix = _json(_path(outdir) / ".narrative-handoff" / "authoring-start.json")["handoff_ready_unix"]
            return jobs.metric(queue, phase=phase, at_unix=at_unix)
        return None
    except Exception:
        warnings.warn("Host phase timing could not be recorded; this phase is unmeasured.", RuntimeWarning)
        return {"status": "NOT_MEASURED", "phase": phase}


def _job_apply_basis(outdir, validated):
    from linkscope.pipeline import _vendor_classification_jobs as jobs

    queue = outdir / jobs.QUEUE_NAME
    if not queue.is_dir():
        return None
    state = jobs.snapshot(queue, compact=True)
    if state["status"] != "assembled":
        # Admission and terminal-worker checks share the queue's writer claim.
        # Invalidation alone cannot prove that an admitted host turn stopped.
        jobs.accept_manual_response(queue, response_sha256=validated["response_sha256"])
        return {"route": "manual_complete_response", "acceleration": "NOT_MEASURED"}
    _context.require(_sha(_read(queue / "response.json", _MAX_RESPONSE)) == validated["response_sha256"])
    record_job_phase(outdir, "apply_started")
    basis = {"route": "host_jobs", "queue_contract": jobs.CONTRACT,
             "requested_workers": state["requested_workers"], "effective_workers": state["effective_workers"],
             "worker_limit": state["worker_limit"], "actual_model_workers": state["actual_model_workers"],
             "host_capability": state["capability"],
             "distinct_jobs": state["distinct_jobs"], "metrics": state["metrics"],
             "classification_accuracy": "NOT_MEASURED"}
    if "carried_jobs" in state:
        # Retained-run replay only: earlier results are reported apart from new inference.
        basis["carried"] = dict(state["carried"], carried_jobs=state["carried_jobs"],
                                carried_donors=state["carried_donors"])
    return basis


def _validated(handoff, outdir, *, historical=False, applied=False):
    started = time.monotonic()
    basis = _basis(outdir, historical=historical, applied=applied)
    packet, files, expected = _prepared(outdir, basis)
    identity = _json(handoff / "identity.json", 65536)
    _context.require({key: value for key, value in identity.items() if key != "ready_unix"} == expected)
    _context.require(run_start_matches(basis[2], identity))
    _context.require(all(_read(handoff / name, _MAX_PACKET) == payload for name, payload in files.items()))
    response_bytes = _read(handoff / "response.json", _MAX_RESPONSE)
    response = _decode(response_bytes)
    _schema_valid(response, "vendor-classification-response.schema.json")
    predictions = _response.validate(response, packet, identity, basis[-1], CATEGORIES)
    if not historical:
        _context.require(not deadline_expired(identity["deadline_unix"]))
    return dict(predictions=predictions, packet=packet, identity=identity, basis=basis,
                response_sha256=_sha(response_bytes), validation_seconds=time.monotonic() - started,
                response_observed_unix=time.time(), diagnostics=[])


@_guard
def validate_handoff(handoff, *, outdir):
    return _validated(_path(handoff), _path(outdir))


@_guard
def validate_continuation(handoff, *, outdir):
    """Resume a sealed apply without applying labels or recomputing the clock."""
    outdir, handoff = _path(outdir), _path(handoff)
    applied = (outdir / "vendor-classification.json").exists()
    if applied:
        _context.require(cached_classification_valid(
            outdir, cfg=SimpleNamespace(classification_handoff=str(handoff))))
    validated = _validated(handoff, outdir, applied=applied)
    validated["already_applied"] = applied
    return validated


def _prediction_basis(validated):
    return _context.digest({"identity": validated["identity"], "response_sha256": validated["response_sha256"],
                            "policy": _POLICY})


def _merged(validated):
    return _merge.merge(validated["basis"][-1], validated["packet"], validated["predictions"],
                        basis_sha256=_prediction_basis(validated), priority=CATEGORY_PRIORITY, pick_primary=pick_primary)


def _retain(outdir, handoff):
    target = _path(outdir / HANDOFF_NAME)
    target.mkdir(exist_ok=True)
    for name in INPUT_NAMES:
        _new(target / name, _read(handoff / name, _MAX_RESPONSE if name == "response.json" else _MAX_PACKET))


@_guard
def _apply_handoff_under_claim(outdir, handoff, *, claim):
    started = time.monotonic()
    outdir, handoff = _path(outdir), _path(handoff)
    _held_claim(outdir, claim)
    _context.require(not (outdir / "vendor-classification.json").exists())
    validated = _validated(handoff, outdir)
    host_jobs = _job_apply_basis(outdir, validated)
    document, host, conflicts = _merged(validated)
    _schema_valid(document, "classified.schema.json")
    raw, baseline = validated["basis"][3], validated["basis"][-1]
    pure = classify(raw, taxonomy=validated["packet"]["taxonomy"], run_id=raw["run_id"],
                    project_target_market=validated["packet"]["country"])
    audit = {
        "contract": {"id": "vendor-classification-applied", "version": 1},
        "identity": validated["identity"], "response_sha256": validated["response_sha256"],
        "prediction_basis_sha256": _prediction_basis(validated), "predictions": validated["predictions"],
        "conflicts": conflicts, "coverage_status": "NOT_MEASURED" if not document["donors"] else "OBSERVED",
        "host_jobs": host_jobs,
        "views": _merge.views(dict(pure_rule=pure, pre_host=baseline, host=host, combined=document),
                              [item["subject_domain"] for item in validated["packet"]["subjects"]], CATEGORIES),
        "timing": dict(model_generation_seconds=None, tokens=None, cost=None,
                       model_status="NOT_MEASURED", full_report_status="NOT_MEASURED",
                       ready_unix=validated["identity"]["ready_unix"],
                       response_observed_unix=validated["response_observed_unix"],
                       validation_seconds=validated["validation_seconds"], application_seconds=time.monotonic() - started),
    }
    payload = _read(outdir / "classification-baseline.json") if document == baseline else _bytes(document)
    audit["classified_sha256"] = _sha(payload)
    _retain(outdir, handoff)
    _validated(handoff, outdir)
    _context.require(not deadline_expired(validated["identity"]["deadline_unix"]))
    _atomic(outdir / "classified.json", payload)
    audit_bytes = _bytes(audit)
    _new(outdir / "vendor-classification.json", audit_bytes)
    _new(outdir / "vendor-classification-seal.json", _bytes({
        "audit_sha256": _sha(audit_bytes), "classified_sha256": _sha(payload),
        "prediction_basis_sha256": _prediction_basis(validated),
    }))
    if host_jobs and host_jobs["route"] == "host_jobs":
        record_job_phase(outdir, "apply_ended")
    return document, audit


@_guard
def apply_handoff(outdir, handoff):
    outdir = _path(outdir)
    with claim_outdir_writer(outdir) as claim:
        return _apply_handoff_under_claim(outdir, handoff, claim=claim)


def cached_classification_valid(outdir, *, cfg):
    try:
        outdir = _path(outdir)
        handoff = outdir / HANDOFF_NAME
        validated = _validated(handoff, outdir, historical=True, applied=True)
        if isinstance(cfg, PipelineSettings):
            _context.require(settings_descriptor(cfg) == validated["basis"][0]["input"]["settings"])
        audit_bytes = _read(outdir / "vendor-classification.json")
        audit, seal = _decode(audit_bytes), _json(outdir / "vendor-classification-seal.json")
        _context.require(seal["audit_sha256"] == _sha(audit_bytes))
        _context.require(audit["identity"] == validated["identity"])
        _context.require(audit["response_sha256"] == validated["response_sha256"])
        expected, _, _ = _merged(validated)
        _context.require(_json(outdir / "classified.json") == expected)
        class_sha = _sha(_read(outdir / "classified.json"))
        _context.require(class_sha == audit["classified_sha256"] == seal["classified_sha256"])
        _context.require(_prediction_basis(validated) == audit["prediction_basis_sha256"] == seal["prediction_basis_sha256"])
        custom = getattr(cfg, "classification_handoff", None)
        if custom:
            _context.require(all(_read(_path(custom) / name) == _read(handoff / name) for name in INPUT_NAMES))
        return True
    except Exception:
        return False


def main(argv=None):
    parser = argparse.ArgumentParser(description="Prepare a local vendor classification handoff; no model or source calls.")
    parser.add_argument("command", choices=("prepare", "validate", "assemble-jobs"))
    parser.add_argument("--outdir", type=Path, required=True)
    parser.add_argument("--handoff", type=Path)
    parser.add_argument("--queue", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "assemble-jobs":
            result = assemble_jobs(args.outdir, queue=args.queue, handoff=args.handoff)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.handoff is None:
            parser.error("--handoff is required for prepare and validate")
        result = prepare_handoff(args.outdir, args.handoff) if args.command == "prepare" else {
            "status": "VALIDATED", "diagnostics": validate_handoff(args.handoff, outdir=args.outdir)["diagnostics"],
        }
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except VendorClassificationError as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
