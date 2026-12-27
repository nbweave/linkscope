"""Read-only eligibility and fresh admission of one failed service run's retained data.

A failed HOST classification run keeps its exact collected inputs and every
validated shard. ``evaluate`` decides, without writing anything, which original
results stay admissible under the current contracts. ``prepare`` admits the
exact inputs into a NEW outdir (replay admission v2) and freezes a fresh queue:
carried shards are re-derived and re-validated, the remainder is new work. No
source, collection, donor read or model call happens here, and the origin run
is never locked, snapshotted, revived or rewritten.
"""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import time
from typing import Any, Mapping
import uuid

from linkscope.pipeline import _vendor_classification_context as context
from linkscope.pipeline import _vendor_classification_jobs as jobs
from linkscope.pipeline import _vendor_classification_policy as policy
from linkscope.pipeline import _vendor_classification_replay as replay
from linkscope.pipeline import vendor_classification as vendor
from linkscope.pipeline._run_start import RUN_START_VERSION, _valid_start
from linkscope.pipeline.time_policy import deadline_expired

ELIGIBILITY = {"id": "retained-replay-eligibility", "version": 1}
PREFIX_CONTRACT = {"id": "vendor-classification-prefix", "version": 1}
REQUESTED_WORKERS = 10
IMPORTER = "linkscope.pipeline._retained_replay"
# Original results are reusable only through an audited entry of the one table, keyed by the origin
# prompt AND origin code fingerprint, that admission validation and the queue's carried gate also
# consult: replay.CODE_COMPATIBILITY. The current code fingerprint is provenance only.
_PREFIX_KEYS = {"contract", "raw_sha256", "context_sha256", "baseline_sha256", "dom_sha256",
                "clock_sha256", "original_clock"}
_MANIFEST_KEYS = {"manifest_version", "fingerprint", "created_by_run_id", "run_mode",
                  "client_output_eligible", "client_schema_compatible", "input", "hashes",
                  "report_binding_lifecycle", "report_binding_checkpoint"}
_INPUT_HASHES = (("domain_sha256", "domain"), ("competitors_sha256", "competitors"),
                 ("source_sha256", "source"), ("settings_sha256", "settings"),
                 ("delivery_level_sha256", "delivery_level"))
_LATER_STAGES = ("pipeline-result.json", "finish-result.json", "host-state.json",
                 "pipeline/vendor-classification.json", "pipeline/vendor-classification-seal.json",
                 "pipeline/" + vendor.HANDOFF_NAME + "/response.json",
                 "pipeline/" + jobs.QUEUE_NAME + "/response.json")
_FAILED_OUTCOMES = {"malformed_response", "worker_failed"}
_JOB_ID = re.compile(r"job-[0-9]{4,8}\Z")
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_LABEL = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")
_MIB = 1024 * 1024


class RetainedReplayError(ValueError):
    """A finite refusal code (and a fixed artifact label); never source text, paths or lease ids."""

    def __init__(self, code: str, artifact: str | None = None):
        super().__init__(code if artifact is None else "%s:%s" % (code, artifact))
        self.code, self.artifact = code, artifact


def _refuse(condition: Any, code: str, artifact: str | None = None) -> None:
    if not condition:
        raise RetainedReplayError(code, artifact)


def _step(code: str, function, *args, **kwargs):
    """Run one check; any failure becomes this step's finite refusal."""
    try:
        return function(*args, **kwargs)
    except RetainedReplayError:
        raise
    except Exception:
        raise RetainedReplayError(code) from None


def _sha(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _hash(value: Any) -> bool:
    return type(value) is str and bool(_HASH.fullmatch(value))


# ---- strict, read-only origin access -------------------------------------------------------

def _origin_bytes(path: Path, label: str, limit: int) -> bytes:
    """No-follow, single-link, bounded and stable read; nothing is created or locked."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        raise RetainedReplayError("artifact_missing", label) from None
    except OSError:
        raise RetainedReplayError("artifact_unreadable", label) from None
    _refuse(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "artifact_unsafe", label)
    _refuse(info.st_size <= limit, "artifact_oversize", label)
    try:
        return jobs._read(path, limit)
    except jobs.JobProtocolError as error:
        code = "artifact_unsafe" if str(error) == "unsafe_path" else "artifact_unreadable"
        raise RetainedReplayError(code, label) from None
    except OSError:
        raise RetainedReplayError("artifact_unreadable", label) from None


def _decoded(payload: bytes, label: str) -> dict[str, Any]:
    try:
        value = jobs.decode(payload)
    except jobs.JobProtocolError:
        raise RetainedReplayError("artifact_invalid_json", label) from None
    _refuse(type(value) is dict, "artifact_invalid_json", label)
    return value


def _origin_json(path: Path, label: str, limit: int) -> tuple[bytes, dict[str, Any]]:
    payload = _origin_bytes(path, label, limit)
    return payload, _decoded(payload, label)


def _current() -> dict[str, Any]:
    from linkscope.pipeline.manifest import _REPO_ROOT, _tree_hash
    from linkscope.sources.classification_profiles import resolve_classification_profile

    profile = resolve_classification_profile("vendor-context-v1")
    return dict(prompt_sha256=_sha(vendor._read(vendor._PROMPT, _MIB)),
                schema_sha256=_sha(vendor._read(vendor._SCHEMA, _MIB)),
                policy_id=policy.POLICY_ID, policy_sha256=policy.POLICY_SHA256,
                profile_id=profile.id, profile_sha256=profile.sha256,
                merge_policy=policy.descriptor()["id"], code_sha256=vendor._code_sha256(),
                manifest_code_sha256=_tree_hash([_REPO_ROOT / "linkscope"], suffixes={".py"}, exclude_parts={"tests"}),
                manifest_schema_sha256=_tree_hash([_REPO_ROOT / "design" / "schemas"], suffixes={".json"}))


# ---- admission predicate ---------------------------------------------------------------------

def _run_records(facts: dict[str, Any]) -> None:
    run = facts["run"]
    for name in _LATER_STAGES:
        _refuse(not os.path.lexists(run / name), "later_stage_present", name)
    _, facts["prefix_result"] = _origin_json(run / "classification-prefix-result.json",
                                             "classification-prefix-result.json", _MIB)
    _, facts["run_state"] = _origin_json(run / "classification-state.json", "classification-state.json", 65536)


def _prefix_raw_clock(facts: dict[str, Any]) -> None:
    pipeline = facts["pipeline"]
    facts["prefix_bytes"], prefix = _origin_json(pipeline / "classification-prefix.json",
                                                 "pipeline/classification-prefix.json", _MIB)
    _refuse(prefix.get("contract") == PREFIX_CONTRACT and set(prefix) == _PREFIX_KEYS
            and type(prefix["original_clock"]) is str, "prefix_contract_unsupported")
    facts["prefix"] = prefix
    raw_bytes = _origin_bytes(pipeline / "raw.json", "pipeline/raw.json", vendor._MAX_STAGE)
    _refuse(_sha(raw_bytes) == prefix["raw_sha256"], "raw_hash_mismatch")
    raw = _decoded(raw_bytes, "pipeline/raw.json")
    _step("raw_schema_invalid", vendor._schema_valid, raw, "raw.schema.json")
    clock_bytes = _origin_bytes(pipeline / "run-start.json", "pipeline/run-start.json", 65536)
    _refuse(clock_bytes == prefix["original_clock"].encode("utf-8")
            and _sha(clock_bytes) == prefix["clock_sha256"], "clock_mismatch")
    clock = _decoded(clock_bytes, "pipeline/run-start.json")
    _refuse(_valid_start(clock), "clock_invalid")
    _refuse(not deadline_expired(clock["deadline_unix"]), "clock_deadline_expired")
    facts.update(raw_bytes=raw_bytes, raw=raw, clock_bytes=clock_bytes, clock=clock)


def _context_baseline(facts: dict[str, Any]) -> None:
    pipeline, prefix, raw = facts["pipeline"], facts["prefix"], facts["raw"]
    context_bytes = _origin_bytes(pipeline / "vendor-context.json", "pipeline/vendor-context.json", vendor._MAX_STAGE)
    _refuse(_sha(context_bytes) == prefix["context_sha256"], "context_hash_mismatch")
    retained = _decoded(context_bytes, "pipeline/vendor-context.json")
    _step("context_invalid", replay._validate_source, facts["raw_bytes"], retained, "retained_vendor")
    baseline_bytes = _origin_bytes(pipeline / "classification-baseline.json",
                                   "pipeline/classification-baseline.json", vendor._MAX_STAGE)
    _refuse(_sha(baseline_bytes) == prefix["baseline_sha256"], "baseline_hash_mismatch")
    baseline = _decoded(baseline_bytes, "pipeline/classification-baseline.json")
    _step("baseline_schema_invalid", vendor._schema_valid, baseline, "classified.schema.json")
    _refuse(_step("baseline_identity_mismatch", _baseline_keys_match, raw, baseline), "baseline_identity_mismatch")
    facts.update(context_bytes=context_bytes, retained=retained, baseline_bytes=baseline_bytes, baseline=baseline)


def _baseline_keys_match(raw: Mapping[str, Any], baseline: Mapping[str, Any]) -> bool:
    """Exactly the canonical donor identities; a root-keyed platform tenant is a different donor."""
    from linkscope.modules.classify import resolve_donor_domain

    keys = [(row["subject_domain"], row["donor_domain"]) for row in baseline["donors"]]
    expected = {(subject["domain"], resolve_donor_domain(row)) for subject in context.subjects(raw)
                for row in subject.get("donors") or []}
    return len(keys) == len(set(keys)) and set(keys) == expected


def _donor_reads(facts: dict[str, Any]) -> None:
    from linkscope.pipeline.donor_read_plan import POLICY, policy_sha256

    pipeline, prefix = facts["pipeline"], facts["prefix"]
    facts["dom_bytes"] = facts["dom"] = None
    if prefix["dom_sha256"] is None:
        _refuse(not os.path.lexists(pipeline / "donor-reads.json"), "dom_hash_mismatch")
        return
    dom_bytes = _origin_bytes(pipeline / "donor-reads.json", "pipeline/donor-reads.json", vendor._MAX_STAGE)
    _refuse(_sha(dom_bytes) == prefix["dom_sha256"], "dom_hash_mismatch")
    dom = _decoded(dom_bytes, "pipeline/donor-reads.json")
    _step("dom_invalid", vendor._check_dom, pipeline, prefix, prefix["raw_sha256"],
          facts["raw"]["run_id"], facts["clock"])
    # The retained evidence is admitted only under the donor-read policy in force now; never re-read.
    _refuse(dom.get("policy_id") == POLICY["policy_id"] and dom.get("policy_sha256") == policy_sha256(),
            "dom_policy_changed")
    facts.update(dom_bytes=dom_bytes, dom=dom)


def _manifest(facts: dict[str, Any]) -> None:
    from linkscope.pipeline.donor_read_plan import POLICY, policy_sha256
    from linkscope.pipeline.manifest import _hash_value, verify_stored_manifest_identity

    payload, manifest = _origin_json(facts["pipeline"] / "run-manifest.json", "pipeline/run-manifest.json", _MIB)
    _refuse(_step("manifest_invalid", verify_stored_manifest_identity, manifest), "manifest_invalid")
    _refuse("imported_provenance" not in manifest, "origin_is_import")
    _refuse(set(manifest) <= _MANIFEST_KEYS and manifest["client_output_eligible"] is False
            and set(manifest["input"]) == {field for _, field in _INPUT_HASHES} | {"competitor_selection"},
            "manifest_unknown_field")
    _refuse(all(_hash_value(manifest["input"][field]) == manifest["hashes"][key] for key, field in _INPUT_HASHES),
            "manifest_input_inconsistent")
    _refuse(manifest["fingerprint"] == facts["retained"].get("manifest_fingerprint"), "manifest_fingerprint_mismatch")
    current, settings = facts["current"], manifest["input"]["settings"]
    _refuse(settings.get("classification") == {
        "mode": "host", "profile_id": current["profile_id"], "profile_sha256": current["profile_sha256"],
        "merge_policy": current["merge_policy"]}, "manifest_settings_changed")
    reads = settings.get("donor_reads")
    # Donor reads were enabled, yet the sealed prefix pins no donor-read evidence at all.
    _refuse(reads is None or facts["dom"] is not None, "dom_missing")
    _refuse(reads == ({"policy_id": POLICY["policy_id"], "policy_sha256": policy_sha256()}
                      if facts["dom"] is not None else None), "dom_policy_changed")
    _refuse(type(settings.get("taxonomy")) is str, "manifest_settings_changed")
    facts.update(manifest_bytes=payload, manifest=manifest, taxonomy=settings["taxonomy"])


def _reproduce_baseline(facts: dict[str, Any]) -> None:
    """The DOM-informed baseline is recomputed offline from raw.json and the admitted page evidence."""
    from linkscope.modules.classify import classify
    from linkscope.pipeline import donor_reads_record as record
    from linkscope.pipeline.steps import _raw_target_market

    raw, baseline, dom = facts["raw"], facts["baseline"], facts["dom"]
    common = dict(taxonomy=facts["taxonomy"], run_id=baseline["run_id"], produced_at=baseline["produced_at"],
                  project_target_market=_raw_target_market(raw))
    mapping: dict[Any, Any] = {}
    complete = dom is not None and dom.get("status") == "complete"
    if complete:
        # The offered snapshots are raw.json's own donors; sample_sha256 authenticates the reconstruction.
        snapshots = [(subject.get("domain"), [json.dumps(row, ensure_ascii=False) for row in subject.get("donors") or []])
                     for subject in record._subjects_of(raw)]
        mapping, dropped = record.admitted_page_evidence(dict(dom, snapshots=snapshots), raw,
                                                         observed_at=raw["produced_at"])
        _refuse(dom.get("evidence") == {"admitted_keys": len(mapping), "dropped_keys": dropped},
                "baseline_not_reproducible")
    document = classify(raw, **common, **({"page_evidence": mapping} if mapping else {}))
    _refuse(document == baseline, "baseline_not_reproducible")
    if complete:
        _refuse(record.effects(classify(raw, **common), document) == dom.get("effects"), "baseline_not_reproducible")


def _queue_state(facts: dict[str, Any]) -> None:
    queue, clock, raw = facts["queue"], facts["clock"], facts["raw"]
    facts["state_bytes"], state = _origin_json(queue / "state.json", "queue/state.json", jobs.MAX_STATE_BYTES)
    _refuse(state.get("contract") == jobs.CONTRACT, "queue_contract_unsupported")
    binding = state.get("binding")
    _refuse(type(binding) is dict and state.get("session_sha256") == context.digest(binding), "queue_session_mismatch")
    _refuse(state.get("status") == "invalid", "queue_not_invalid")
    _refuse(not any(key.startswith(("replay_", "historical_")) for key in binding), "origin_is_import")
    _refuse(type(state.get("jobs")) is list and len(state["jobs"]) <= jobs.MAX_JOBS
            and type(state.get("events")) is list and type(state.get("final")) is dict
            and type(state.get("lease_seconds")) is int and 1 <= state["lease_seconds"] <= 600, "queue_state_invalid")
    _refuse(binding.get("collection_run_id") == raw["run_id"] and binding.get("invocation_id") == clock["invocation_id"]
            and binding.get("run_start_sha256") == _sha(facts["clock_bytes"])
            and binding.get("started_unix") == clock["started_unix"]
            and binding.get("deadline_unix") == clock["deadline_unix"]
            and binding.get("manifest_fingerprint") == facts["manifest"]["fingerprint"]
            and binding.get("taxonomy") == facts["taxonomy"] and _hash(binding.get("code_sha256")),
            "queue_binding_mismatch")
    capability = state.get("capability")
    facts["adapter_id"] = capability.get("adapter_id") if type(capability) is dict else None
    facts["state"] = state


def _queue_identity(facts: dict[str, Any]) -> None:
    queue, state, prefix = facts["queue"], facts["state"], facts["prefix"]
    binding = state["binding"]
    facts["identity_bytes"], identity = _origin_json(queue / "identity.json", "queue/identity.json", 65536)
    _refuse(state["final"].get("identity") == identity, "queue_identity_mismatch")
    _refuse(all(identity.get(key) == prefix[key] for key in
                ("raw_sha256", "context_sha256", "baseline_sha256", "dom_sha256"))
            and identity.get("run_start_sha256") == prefix["clock_sha256"]
            and identity.get("prefix_sha256") == _sha(facts["prefix_bytes"])
            and identity.get("invocation_id") == facts["clock"]["invocation_id"]
            and identity.get("started_unix") == facts["clock"]["started_unix"]
            and identity.get("code_sha256") == binding.get("code_sha256")
            and identity.get("run_id") == facts["raw"]["run_id"]
            and identity.get("manifest_fingerprint") == facts["manifest"]["fingerprint"]
            and "replay_admission_sha256" not in identity, "queue_identity_mismatch")
    facts["prompt_bytes"] = _origin_bytes(queue / "prompt.xml", "queue/prompt.xml", _MIB)
    facts["schema_bytes"] = _origin_bytes(queue / "response.schema.json", "queue/response.schema.json", _MIB)
    _refuse(_sha(facts["prompt_bytes"]) == binding.get("prompt_sha256") == identity.get("prompt_sha256")
            and _sha(facts["schema_bytes"]) == binding.get("schema_sha256") == identity.get("schema_sha256"),
            "queue_contract_changed")
    facts["identity"] = identity


def _queue_basis(facts: dict[str, Any]) -> None:
    from linkscope.modules.classify import resolve_donor_domain

    queue, state, identity = facts["queue"], facts["state"], facts["identity"]
    final_bytes = _origin_bytes(queue / "final-packet.json", "queue/final-packet.json", jobs.MAX_PACKET_BYTES)
    original = _decoded(final_bytes, "queue/final-packet.json")
    evidence_policy = original.get("evidence_policy")
    _refuse(type(evidence_policy) is dict
            and (evidence_policy.get("id"), evidence_policy.get("sha256"))
            == (state["binding"].get("policy_id"), state["binding"].get("policy_sha256")),
            "final_packet_mismatch")
    packet = _step("final_packet_mismatch", context._retained_packet, facts["raw"], facts["retained"],
                   taxonomy=facts["taxonomy"], resolve=resolve_donor_domain, evidence_policy=evidence_policy)
    _refuse(final_bytes == jobs._bytes(packet)
            and _sha(final_bytes) == state["final"].get("packet_sha256") == identity.get("packet_sha256"),
            "final_packet_mismatch")
    queue_baseline = _origin_bytes(queue / "baseline.json", "queue/baseline.json", jobs.MAX_STATE_BYTES)
    _refuse(queue_baseline == jobs._bytes(facts["baseline"])
            and _sha(queue_baseline) == state["final"].get("baseline_sha256"), "queue_baseline_mismatch")
    work_packet = _step("final_packet_mismatch", context.packet, facts["raw"], facts["retained"],
                        taxonomy=facts["taxonomy"], resolve=resolve_donor_domain)
    facts.update(final_bytes=final_bytes, packet=packet, work_packet=work_packet,
                 queue_baseline_bytes=queue_baseline)


def _run_binding(facts: dict[str, Any]) -> None:
    """The run-level records written after the original prefix name this exact prefix, clock and queue."""
    from linkscope.launch.spec import fingerprint

    result, record = facts["prefix_result"], facts["run_state"]
    _refuse(result.get("status") == "AWAITING_CLASSIFICATION_RESPONSE"
            and result.get("classification_state_sha256") == fingerprint(record), "run_record_mismatch")
    _refuse(record.get("prefix_sha256") == _sha(facts["prefix_bytes"])
            and record.get("clock_sha256") == fingerprint(facts["clock"])
            and record.get("identity_sha256") == fingerprint(facts["identity"]), "run_record_mismatch")


def _compatibility(facts: dict[str, Any]) -> None:
    """Queue-level compatibility; a mismatch sends every original result to the remainder.

    Equal schema, policy and profile are necessary. Reuse then needs the audited entry of the origin
    side (prompt sha AND code fingerprint), audited against exactly the current prompt."""
    binding, current = facts["state"]["binding"], facts["current"]
    facts["incompatible"], facts["compatibility"] = None, None
    entry = replay.compatibility_entry(binding["prompt_sha256"], binding["code_sha256"])
    if binding.get("schema_sha256") != current["schema_sha256"]:
        facts["incompatible"] = "schema_incompatible"
    elif (binding.get("policy_id"), binding.get("policy_sha256")) != (current["policy_id"], current["policy_sha256"]):
        facts["incompatible"] = "policy_incompatible"
    elif (binding.get("profile_id"), binding.get("profile_sha256")) != (current["profile_id"],
                                                                      current["profile_sha256"]):
        facts["incompatible"] = "profile_incompatible"
    elif entry is None:
        facts["incompatible"] = "code_incompatible"
    elif entry["audited_current_prompt_sha256"] != current["prompt_sha256"]:
        facts["incompatible"] = "prompt_incompatible"
    else:
        facts["compatibility"] = replay.compatibility_label(binding["prompt_sha256"], binding["code_sha256"])


def _load_origin(origin_run: Path | str) -> dict[str, Any]:
    run = _plain(origin_run, "unsafe_origin")
    _refuse(run.is_dir() and not run.is_symlink(), "artifact_missing", "run")
    facts: dict[str, Any] = {"run": run, "pipeline": run / "pipeline", "queue": run / "pipeline" / jobs.QUEUE_NAME,
                             "current": _step("current_contract_unavailable", _current)}
    for check in (_run_records, _prefix_raw_clock, _context_baseline, _donor_reads, _manifest,
                  _reproduce_baseline, _queue_state, _queue_identity, _queue_basis, _run_binding, _compatibility):
        _step(check.__name__.strip("_") + "_refused", check, facts)
    return facts


# ---- result reuse predicate ------------------------------------------------------------------

def _status_reason(state, job, owners, cohort) -> str | None:
    """Finite disposition of an original job before its response is read: only the last attempt,
    finished and accepted by the origin queue itself (one post-freeze validated event of the same
    lease and worker), can be carried.

    The origin queue is invalid (_queue_state), and jobs._invalidate rewrote every job that was
    not superseded to "invalid": any other stored status (queued, leased, returned, completed or
    anything else) is a state the invalidation cannot have left, so that job is never carried."""
    status = job.get("status")
    if status == "superseded":
        return "superseded"
    if status != "invalid":
        return "status_not_invalid"
    attempts = job.get("attempts")
    if not attempts:
        return "never_claimed"
    outcome = attempts[-1].get("outcome") if type(attempts[-1]) is dict else None
    if outcome != "completed":
        return "failed_attempts_refused" if outcome in _FAILED_OUTCOMES else "cancelled_without_response"
    reason = replay.acceptance_reason(job, state["events"])
    if reason is not None:
        return reason
    ids = job.get("donor_ids")
    if not set(ids) <= cohort:
        return "foreign_donor"
    if len(ids) != len(set(ids)) or any(owners[donor] > 1 for donor in ids):
        return "duplicate_donor"
    return None


def _envelope_reason(facts, job, payload) -> str | None:
    state, ids = facts["state"], job["donor_ids"]
    try:
        envelope = jobs.decode(payload)
    except jobs.JobProtocolError:
        return "envelope_mismatch"
    if not (type(envelope) is dict and set(envelope) == jobs._SHARD_KEYS and envelope["contract"] == jobs.SHARD_CONTRACT):
        return "envelope_mismatch"
    if envelope["session_sha256"] != state["session_sha256"]:
        return "foreign_session"
    if (envelope["job_id"], envelope["lease_id"], envelope["attempt"], envelope["packet_sha256"]) != (
            job["job_id"], job["lease"]["lease_id"], job["attempt"], job["packet_sha256"]) \
            or type(envelope["attempt"]) is not int or job["attempts"][-1].get("attempt") != job["attempt"]:
        return "envelope_mismatch"
    results = envelope["results"]
    found = [row.get("donor_id") for row in results if type(row) is dict] if type(results) is list else []
    if not (len(found) == len(results) == len(ids) == len(set(found)) and set(found) == set(ids)):
        return "membership_mismatch"
    shard = jobs.subset_packet(facts["packet"], ids)
    try:
        jobs._validate_results(results, shard, facts["identity"], facts["baseline"])
    except jobs.JobProtocolError:
        return "revalidation_refused"
    return None


def _packet_reason(facts, job) -> str | None:
    """The job packet is regenerated from the final packet; a retained copy must equal it."""
    payload = jobs._bytes(jobs.subset_packet(facts["packet"], job["donor_ids"]))
    if _sha(payload) != job.get("packet_sha256"):
        return "packet_mismatch"
    path = facts["queue"] / "packets" / (job["job_id"] + ".json")
    if os.path.lexists(path):
        try:
            if _origin_bytes(path, "queue/packets", jobs.MAX_JOB_BYTES) != payload:
                return "packet_mismatch"
        except RetainedReplayError:
            return "packet_mismatch"
    return None


def _response(facts, job) -> tuple[str | None, bytes | None]:
    if not _hash(job.get("response_sha256")):
        return "response_changed", None
    path = facts["queue"] / "workers" / job["job_id"] / job["lease"]["lease_id"] / "response.json"
    try:
        payload = _origin_bytes(path, "queue/workers/response", jobs.MAX_RESPONSE_BYTES)
    except RetainedReplayError as error:
        return ("response_missing" if error.code == "artifact_missing" else "response_unsafe"), None
    if _sha(payload) != job["response_sha256"]:
        return "response_changed", None
    return None, payload


def _contract_reason(facts, job) -> str | None:
    """The attempt's own worker contract files, checked and re-derived as the origin queue would."""
    directory = facts["queue"] / "workers" / job["job_id"] / job["lease"]["lease_id"]
    files = []
    for name in ("prompt.xml", "response.schema.json"):
        try:
            files.append(_origin_bytes(directory / name, "queue/workers/contract", _MIB))
        except RetainedReplayError as error:
            if error.code != "artifact_missing":
                return "worker_contract_unsafe"
            files.append(None)
    reason = replay.worker_contract_reason(
        job, tuple(files), session_sha256=facts["state"]["session_sha256"], adapter_id=facts["adapter_id"],
        canonical_prompt=facts["prompt_bytes"], canonical_schema=facts["schema_bytes"],
        packet=jobs.subset_packet(facts["packet"], job["donor_ids"]))
    if reason is None:
        facts["contracts"][job["job_id"]] = tuple(files)
    return reason


def _verdict(facts, job, owners, cohort) -> tuple[str | None, bytes | None]:
    reason = _status_reason(facts["state"], job, owners, cohort)
    if reason is not None:
        return reason, None
    if facts["incompatible"] is not None:
        return facts["incompatible"], None
    reason, payload = _response(facts, job)
    reason = (reason or _packet_reason(facts, job) or _envelope_reason(facts, job, payload)
              or _contract_reason(facts, job))
    return (reason, None) if reason else (None, payload)


def _entry(facts, job) -> dict[str, Any]:
    binding = facts["state"]["binding"]
    return dict(origin_job_id=job["job_id"], origin_session_sha256=facts["state"]["session_sha256"],
                origin_attempt=job["attempt"], donor_ids=list(job["donor_ids"]),
                packet_sha256=job["packet_sha256"], response_sha256=job["response_sha256"],
                prompt_sha256=binding["prompt_sha256"], schema_sha256=binding["schema_sha256"],
                code_sha256=binding["code_sha256"], compatibility=facts["compatibility"])


def _job_shape(job: Any) -> bool:
    return (type(job) is dict and type(job.get("job_id")) is str and bool(_JOB_ID.fullmatch(job["job_id"]))
            and type(job.get("donor_ids")) is list and all(type(item) is str for item in job["donor_ids"])
            and type(job.get("attempts")) is list and type(job.get("attempt")) is int)


def _assign_reasons(original_jobs, refused, owners, remainder) -> None:
    """Exactly one reason per remainder donor: the first refused live job that owns it; a donor
    only a superseded job held keeps 'superseded'; one no original job held is 'not_in_original_queue'.
    A superseded job whose donors a live job re-owned stays listed with its job id only."""
    reason_of = {job_id: item["reason"] for item in refused.values() for job_id in item["jobs"]}
    pending, assigned = set(remainder), {}
    for job in original_jobs:
        reason = reason_of.get(job["job_id"])
        if reason is None:
            continue
        live = job.get("status") != "superseded"
        for donor in job["donor_ids"]:
            if donor in pending and donor not in assigned and (live or owners[donor] == 0):
                assigned[donor] = reason
    for donor in remainder:
        reason = assigned.setdefault(donor, "not_in_original_queue")
        refused.setdefault(reason, {"reason": reason, "jobs": [], "donors": []})["donors"].append(donor)


def _reuse(facts: dict[str, Any]) -> None:
    state = facts["state"]
    _refuse(all(_job_shape(job) for job in state["jobs"])
            and len({job["job_id"] for job in state["jobs"]}) == len(state["jobs"]), "queue_state_invalid")
    # A genuinely running or cancellation-pending predecessor is never replayed beside itself.
    _refuse(not any(replay.worker_unresolved(job) for job in state["jobs"]), "origin_worker_unresolved")
    facts["contracts"] = {}
    cohort_list = [donor["donor_id"] for donor in facts["packet"]["donors"]]
    cohort = set(cohort_list)
    owners = Counter(donor for job in state["jobs"] if job.get("status") != "superseded" for donor in job["donor_ids"])
    carried, payloads, refused = [], {}, {}
    for job in state["jobs"]:
        reason, payload = _verdict(facts, job, owners, cohort)
        if reason is None:
            carried.append(_entry(facts, job))
            payloads[job["job_id"]] = payload
        else:
            refused.setdefault(reason, {"reason": reason, "jobs": [], "donors": []})["jobs"].append(job["job_id"])
    taken = {donor for entry in carried for donor in entry["donor_ids"]}
    remainder = [donor for donor in cohort_list if donor not in taken]
    _assign_reasons(state["jobs"], refused, owners, remainder)
    shards = _step("partition_refused", jobs.partition,
                   jobs.subset_packet(facts["work_packet"], remainder), REQUESTED_WORKERS)
    facts.update(cohort=cohort_list, carried=carried, payloads=payloads,
                 not_carried=[refused[key] for key in sorted(refused)], remainder=remainder,
                 remainder_jobs=[[donor["donor_id"] for donor in shard["donors"]] for shard in shards])


# ---- record ----------------------------------------------------------------------------------

def _origin_identity(facts: dict[str, Any]) -> dict[str, Any]:
    state, binding, raw, clock = facts["state"], facts["state"]["binding"], facts["raw"], facts["clock"]
    return dict(
        collection_run_id=raw["run_id"], invocation_id=clock["invocation_id"], started_unix=clock["started_unix"],
        captured_at=raw["produced_at"],
        hashes={"raw_sha256": facts["prefix"]["raw_sha256"], "context_sha256": facts["prefix"]["context_sha256"],
                "baseline_sha256": facts["prefix"]["baseline_sha256"], "dom_sha256": facts["prefix"]["dom_sha256"],
                "clock_sha256": facts["prefix"]["clock_sha256"], "prefix_sha256": _sha(facts["prefix_bytes"]),
                "manifest_sha256": _sha(facts["manifest_bytes"]), "queue_state_sha256": _sha(facts["state_bytes"]),
                "queue_identity_sha256": _sha(facts["identity_bytes"]),
                "final_packet_sha256": _sha(facts["final_bytes"])},
        manifest_fingerprint=facts["manifest"]["fingerprint"],
        manifest_code_sha256=facts["manifest"]["hashes"]["code_sha256"],
        queue=dict(session_sha256=state["session_sha256"], prompt_sha256=binding["prompt_sha256"],
                   schema_sha256=binding["schema_sha256"], code_sha256=binding["code_sha256"],
                   policy_id=binding.get("policy_id"), policy_sha256=binding.get("policy_sha256"),
                   profile_id=binding.get("profile_id"), profile_sha256=binding.get("profile_sha256"),
                   invalid_reason=state.get("invalid_reason"), requested_workers=state.get("requested_workers"),
                   max_attempts=state.get("max_attempts"), lease_seconds=state["lease_seconds"]))


def _authorizing(facts: dict[str, Any]) -> dict[str, Any]:
    """Everything that authorizes work; its digest is what a caller must present to prepare."""
    current = facts["current"]
    return dict(contracts=dict(eligibility=ELIGIBILITY, admission=replay.CONTRACT_V2, queue=jobs.CONTRACT,
                               prefix=PREFIX_CONTRACT, acceptance=replay.ACCEPTANCE,
                               code_compatibility=replay.contract_digest()),
                origin=_origin_identity(facts), carried=facts["carried"], remainder_donors=facts["remainder"],
                current=current, requested_workers=REQUESTED_WORKERS)


def _record(facts: dict[str, Any]) -> dict[str, Any]:
    carried_donors = sum(len(entry["donor_ids"]) for entry in facts["carried"])
    return dict(
        contract=dict(ELIGIBILITY), eligible=True, refusal=None, refusal_artifact=None,
        origin=_origin_identity(facts), current=dict(facts["current"]), compatibility=facts["compatibility"],
        compatibility_justification=_justification(facts),
        cohort_donors=list(facts["cohort"]), carried=deepcopy(facts["carried"]),
        carried_donors=[donor for entry in facts["carried"] for donor in entry["donor_ids"]],
        not_carried=deepcopy(facts["not_carried"]), remainder_donors=list(facts["remainder"]),
        remainder_jobs=deepcopy(facts["remainder_jobs"]),
        counts=dict(cohort_donors=len(facts["cohort"]), carried_jobs=len(facts["carried"]),
                    carried_donors=carried_donors, remainder_donors=len(facts["remainder"]),
                    remainder_jobs=len(facts["remainder_jobs"]),
                    not_carried={item["reason"]: dict(jobs=len(item["jobs"]), donors=len(item["donors"]))
                                 for item in facts["not_carried"]}),
        digest=context.digest(_authorizing(facts)))


def _justification(facts: dict[str, Any]) -> str | None:
    if facts["compatibility"] is None:
        return None
    binding = facts["state"]["binding"]
    return replay.compatibility_entry(binding["prompt_sha256"], binding["code_sha256"])["justification"]


def _refused(error: RetainedReplayError) -> dict[str, Any]:
    return dict(contract=dict(ELIGIBILITY), eligible=False, refusal=error.code, refusal_artifact=error.artifact,
                origin=None, current=None, compatibility=None, compatibility_justification=None,
                cohort_donors=[], carried=[], carried_donors=[], not_carried=[], remainder_donors=[],
                remainder_jobs=[], counts=None, digest=None)


def _evaluate(origin_run: Path | str) -> tuple[dict[str, Any], dict[str, Any] | None]:
    try:
        facts = _load_origin(origin_run)
        _step("reuse_refused", _reuse, facts)
        return _record(facts), facts
    except RetainedReplayError as error:
        return _refused(error), None


def evaluate(origin_run: Path | str) -> dict[str, Any]:
    """Read-only eligibility of one failed service run directory (``run-N``).

    Never creates, locks, snapshots, chmods or rewrites anything under ``origin_run``.
    """
    return _evaluate(origin_run)[0]


# ---- fresh admission -------------------------------------------------------------------------

def _replay_manifest(facts: dict[str, Any], run_id: str) -> dict[str, Any]:
    """The original input semantics, byte for byte, bound to the current code and schemas."""
    from linkscope.pipeline.manifest import MANIFEST_VERSION, _hash_value

    original, current = facts["manifest"], facts["current"]
    hashes = dict(original["hashes"], schema_sha256=current["manifest_schema_sha256"],
                  code_sha256=current["manifest_code_sha256"])
    return {"manifest_version": MANIFEST_VERSION,
            "fingerprint": _hash_value({"manifest_version": MANIFEST_VERSION, "run_mode": original["run_mode"],
                                        **hashes}),
            "created_by_run_id": run_id, "run_mode": original["run_mode"], "client_output_eligible": False,
            "client_schema_compatible": original["client_schema_compatible"],
            "input": deepcopy(original["input"]), "hashes": hashes}


def _acceptance_witness(facts: dict[str, Any]) -> dict[str, Any]:
    """The bounded original-state subset that proves each carried acceptance on continuation.

    Lease ids stay inside this private run file; no source text and no unrelated job record."""
    state = facts["state"]
    by_id = {job["job_id"]: job for job in state["jobs"]}
    carried = [entry["origin_job_id"] for entry in facts["carried"]]
    return dict(contract=dict(replay.ACCEPTANCE), session_sha256=state["session_sha256"],
                binding=deepcopy(state["binding"]), adapter_id=facts["adapter_id"],
                frozen=[deepcopy(event) for event in state["events"] if event.get("kind") == "frozen"],
                dispositions=[replay.disposition(job) for job in state["jobs"]],
                jobs={job_id: dict(job=deepcopy(by_id[job_id]), validated=[
                    deepcopy(event) for event in state["events"]
                    if event.get("kind") == "validated" and event.get("job_id") == job_id]) for job_id in carried})


def _evidence_files(facts: dict[str, Any]) -> dict[str, bytes]:
    files = {"identity.json": facts["identity_bytes"], "final-packet.json": facts["final_bytes"],
             "baseline.json": facts["queue_baseline_bytes"], "prompt.xml": facts["prompt_bytes"],
             "response.schema.json": facts["schema_bytes"],
             replay.ACCEPTANCE_NAME: jobs._bytes(_acceptance_witness(facts))}
    for job_id, payload in facts["payloads"].items():
        response, prompt, schema = (name % job_id for name in replay.CARRIED_EVIDENCE)
        files[response] = payload
        files[prompt], files[schema] = facts["contracts"][job_id]
    return files


def _admission(facts, record, manifest, invocation, label, evidence) -> dict[str, Any]:
    state, prefix, raw, retained = facts["state"], facts["prefix"], facts["raw"], facts["retained"]
    binding = state["binding"]
    return dict(
        contract=dict(replay.CONTRACT_V2), context_kind="retained_vendor", manifest_fingerprint=manifest["fingerprint"],
        invocation=facts["clock"], run_start_sha256=_sha(facts["clock_bytes"]), raw_sha256=prefix["raw_sha256"],
        context_sha256=prefix["context_sha256"], collection_run_id=raw["run_id"], captured_at=raw["produced_at"],
        admitted_unix=time.time(), original_manifest_fingerprint=retained.get("manifest_fingerprint"),
        original_context_path=None, profile_id=retained["profile_id"], profile_sha256=retained["profile_sha256"],
        lease_seconds=state["lease_seconds"], prefix_sha256=_sha(facts["prefix_bytes"]),
        baseline_sha256=prefix["baseline_sha256"], dom_sha256=prefix["dom_sha256"],
        replay_invocation=dict(invocation),
        origin=dict(job_label=label, session_sha256=state["session_sha256"], prompt_sha256=binding["prompt_sha256"],
                    schema_sha256=binding["schema_sha256"], code_sha256=binding["code_sha256"],
                    manifest_code_sha256=facts["manifest"]["hashes"]["code_sha256"],
                    invalid_reason=state.get("invalid_reason"), job_ids=[job["job_id"] for job in state["jobs"]]),
        eligibility=dict(contract=dict(ELIGIBILITY), digest=record["digest"]),
        carried=deepcopy(facts["carried"]), carried_sha256=context.digest(facts["carried"]),
        compatibility=facts["compatibility"], evidence={name: _sha(payload) for name, payload in evidence.items()})


def _populate(target: Path, facts, record, invocation, label, claim) -> None:
    files = {"raw.json": facts["raw_bytes"], "vendor-context.json": facts["context_bytes"],
             "run-start.json": facts["clock_bytes"], "classified.json": facts["baseline_bytes"]}
    if facts["dom_bytes"] is not None:
        files["donor-reads.json"] = facts["dom_bytes"]
    for name, payload in files.items():
        vendor._new(target / name, payload)
    evidence = _evidence_files(facts)
    for directory in ("responses", "contracts"):
        (target / replay.ORIGIN_NAME / directory).mkdir(parents=True, mode=0o700)
    for name, payload in evidence.items():
        vendor._new(target / replay.ORIGIN_NAME / name, payload)
    manifest = _replay_manifest(facts, "replay-" + invocation["invocation_id"][:12])
    admission = vendor._bytes(_admission(facts, record, manifest, invocation, label, evidence))
    vendor._new(target / replay.NAME, admission)
    manifest["imported_provenance"] = {
        "original_task_id": facts["raw"].get("task_id"), "original_collected_at": facts["raw"]["produced_at"],
        "raw_sha256": facts["prefix"]["raw_sha256"], "classified_sha256": facts["prefix"]["baseline_sha256"],
        "imported_at": datetime.now(timezone.utc).isoformat(), "importer": IMPORTER, "origin_label": label,
        "eligibility_digest": record["digest"], "classification_replay_sha256": _sha(admission)}
    vendor._new(target / "run-manifest.json", vendor._bytes(manifest))
    _step("prefix_not_reproduced", vendor._seal_prefix_under_claim, target, claim=claim)
    _refuse(vendor._read(target / "classification-prefix.json") == facts["prefix_bytes"], "prefix_not_reproduced")
    _step("admission_invalid", replay.validate, target, manifest, clock_bytes=facts["clock_bytes"])


_BUILD = re.compile(r"build-[0-9a-f]{32}\Z")
_CLAIM_TRIES = 3


def _staging(out: Path) -> Path:
    """The one scratch area of this outdir's admissions: a fixed sibling holding its own claim.

    It lies in the outdir's own physical parent, so every spelling of the outdir (absolute,
    bind-mounted) names the same directory and the same claim marker."""
    staging = out.parent / (".%s.admission" % out.name)
    try:
        staging.mkdir(mode=0o700)
    except FileExistsError:
        pass
    except OSError:
        raise RetainedReplayError("unsafe_outdir") from None
    info = os.lstat(staging)  # FileNotFoundError: a finishing prepare removed it; the caller retries
    _refuse(stat.S_ISDIR(info.st_mode), "unsafe_outdir")
    return staging


def _holds_current_marker(staging: Path, claim) -> bool:
    """The locked inode is still the marker this staging path names (it may have been removed)."""
    try:
        held = os.fstat(claim._fd)  # the descriptor that carries the kernel lock
        named = os.lstat(claim.path)
        directory = os.lstat(staging)
    except (OSError, TypeError):
        return False
    return (stat.S_ISDIR(directory.st_mode) and stat.S_ISREG(named.st_mode)
            and (held.st_dev, held.st_ino) == (named.st_dev, named.st_ino))


def _claim_staging(out: Path):
    """Take the staging claim that serializes every prepare of ``out``; never waits.

    The empty staging area is removed after use (``_release_staging``), so a claimant can lock a
    marker that was unlinked meanwhile; it then holds nothing and retries on the current path."""
    from linkscope.pipeline.outdir_lock import OutdirBusyError, claim_outdir_writer

    for _ in range(_CLAIM_TRIES):
        try:
            staging = _staging(out)
            claim = claim_outdir_writer(staging)
        except OutdirBusyError:
            raise RetainedReplayError("outdir_busy") from None
        except FileNotFoundError:
            continue
        except OSError:
            raise RetainedReplayError("unsafe_outdir") from None
        if _holds_current_marker(staging, claim):
            return staging, claim
        claim.release()
    raise RetainedReplayError("outdir_busy")


def _release_staging(staging: Path, claim) -> None:
    """Remove the staging area only when its sole entry is the claim marker this call holds.

    Anything else found there (a foreign file, a build another prepare could not sweep) keeps the
    directory in place. The marker is unlinked while still locked, so a later prepare either finds
    no marker, or a fresh one, and never shares this inode (see ``_claim_staging``)."""
    from linkscope.pipeline.outdir_lock import WRITER_CLAIM_NAME

    try:
        if (_holds_current_marker(staging, claim) and os.lstat(claim.path).st_size == 0
                and sorted(os.listdir(staging)) == [WRITER_CLAIM_NAME]):
            os.unlink(claim.path)
            os.rmdir(staging)
    except OSError:
        pass  # a concurrent prepare created its marker in between: the directory is now its own
    finally:
        claim.release()


def _sweep(staging: Path) -> None:
    """Drop builds an earlier, killed prepare left behind (raw, context and responses copies).

    Only called under the staging claim, so no live prepare is building there."""
    for entry in os.scandir(staging):
        if _BUILD.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False):
            shutil.rmtree(entry.path)


def _fsync_path(path: Path, *, directory: bool = False) -> None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | (getattr(os, "O_DIRECTORY", 0) if directory else 0)
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_tree(root: Path) -> None:
    """Every staged file, then every directory bottom-up, the build root last."""
    for directory, _names, files in os.walk(root, topdown=False, onerror=_raise):
        for name in files:
            _fsync_path(Path(directory) / name)
        _fsync_path(Path(directory), directory=True)


def _raise(error: OSError) -> None:
    raise error


def _admit(out: Path, temporary: Path, facts, record, invocation, label) -> None:
    """All-or-nothing: build in the staging area, make it durable, then one rename publishes it."""
    from linkscope.pipeline.outdir_lock import claim_outdir_writer

    temporary.mkdir(mode=0o700)
    try:
        with claim_outdir_writer(temporary) as claim:
            _populate(temporary, facts, record, invocation, label, claim)
            _step("admission_not_durable", _fsync_tree, temporary)
            _step("admission_not_durable", _fsync_path, temporary.parent, directory=True)
            try:
                os.rename(temporary, out)
            except OSError:
                raise RetainedReplayError("outdir_not_fresh") from None
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    # The rename itself is durable only once the outdir's parent directory is.
    _step("admission_not_durable", _fsync_path, out.parent, directory=True)


def _prior_admission(out: Path, record, invocation, label) -> None:
    """An existing outdir is accepted only as this exact, complete earlier admission."""
    def admitted():
        manifest = vendor._json(out / "run-manifest.json")
        return replay.validate(out, manifest, clock_bytes=vendor._read(out / "run-start.json"))[0]

    admission = _step("outdir_not_fresh", admitted)
    _refuse(admission["contract"] == replay.CONTRACT_V2 and admission["eligibility"]["digest"] == record["digest"]
            and admission["replay_invocation"] == invocation and admission["origin"]["job_label"] == label,
            "outdir_not_fresh")


def _check_request(invocation, label, expected_digest) -> None:
    _refuse(type(invocation) is dict and _valid_start(invocation) and invocation["version"] == RUN_START_VERSION
            and invocation["started_unix"] <= time.time(), "invalid_replay_invocation")
    _refuse(type(label) is str and bool(_LABEL.fullmatch(label)), "invalid_origin_label")
    _refuse(_hash(expected_digest), "stale_eligibility")


def _plain(value: Path | str, code: str) -> Path:
    """An absolute, symlink-free spelling with no '.' or '..' alias components."""
    _refuse(not any(part in (".", "..") for part in Path(value).parts), code)
    return _step(code, jobs._path, value)


def _physical_ancestry(path: Path) -> set[tuple[int, int]]:
    """(st_dev, st_ino) of a directory and every ancestor: bind mounts and spellings collapse."""
    found, current = set(), Path(os.path.realpath(path))
    while True:
        info = os.stat(current)
        found.add((info.st_dev, info.st_ino))
        if current.parent == current:
            return found
        current = current.parent


def _target(outdir, run: Path) -> Path:
    """The outdir lies physically outside the origin, and the origin outside the outdir."""
    out = _plain(outdir, "unsafe_outdir")
    _refuse(out.parent.is_dir(), "unsafe_outdir")

    def disjoint() -> bool:
        origin = os.stat(run)
        if (origin.st_dev, origin.st_ino) in _physical_ancestry(out.parent):
            return False
        if not os.path.lexists(out):
            return True
        target = os.lstat(out)
        return (target.st_dev, target.st_ino) not in _physical_ancestry(run)

    _refuse(_step("unsafe_outdir", disjoint), "unsafe_outdir")
    return out


def prepare(origin_run: Path | str, outdir: Path | str, *, replay_invocation: Mapping[str, Any],
            origin_job_id: str, expected_digest: str) -> dict[str, Any]:
    """Admit an eligible failed run's retained inputs into a FRESH outdir and freeze its replay queue.

    ``expected_digest`` must equal a current ``evaluate`` digest; ``replay_invocation`` is the new
    run-start-shaped clock, recorded apart from the original collection clock that stays in force.
    The digest is not single-use here: the caller owns single-use admission (the service layer
    allows one active replay per original run).

    Serialization: every prepare of one outdir first takes the writer claim of the fixed sibling
    ``OUT.parent/.OUT.name.admission`` (same physical parent, so every spelling of the outdir meets
    the same marker) and holds it, without waiting, from the leftover sweep through the build,
    publication, ``prepare_handoff`` and the queue snapshot. The new outdir's own claim cannot be
    held across that span: ``prepare_handoff`` takes it itself, and ``claim_outdir_writer`` neither
    waits nor re-enters, so holding it would turn every admission into a busy refusal. It is held
    during the build (the marker moves with the renamed directory) and released at publication.
    In the gap until ``prepare_handoff`` re-takes it, no other prepare can touch the outdir (each
    needs the staging claim first and refuses with ``outdir_busy``); a non-prepare writer that slips
    in makes this call fail closed (``handoff_refused``) and a repeated prepare resumes through the
    prior-admission path. The staging area is removed when only its marker remains.
    """
    from linkscope.pipeline.historical_import import install_socket_guard

    install_socket_guard()
    _check_request(replay_invocation, origin_job_id, expected_digest)
    record, facts = _evaluate(origin_run)
    _refuse(record["eligible"], record["refusal"] or "not_eligible", record["refusal_artifact"])
    _refuse(record["digest"] == expected_digest, "stale_eligibility")
    _refuse(replay_invocation["invocation_id"] != record["origin"]["invocation_id"]
            and replay_invocation["started_unix"] >= record["origin"]["started_unix"], "invalid_replay_invocation")
    out = _target(outdir, facts["run"])
    staging, serial = _claim_staging(out)
    try:
        _sweep(staging)
        if os.path.lexists(out):
            _prior_admission(out, record, dict(replay_invocation), origin_job_id)
        else:
            _admit(out, staging / ("build-" + uuid.uuid4().hex), facts, record, dict(replay_invocation),
                   origin_job_id)
        result = _step("handoff_refused", vendor.prepare_handoff, out, out / vendor.HANDOFF_NAME)
        state = jobs.snapshot(out / jobs.QUEUE_NAME, compact=True)
    finally:
        _release_staging(staging, serial)
    return dict(result, eligibility_digest=record["digest"], carried_jobs=state["carried_jobs"],
                carried_donors=state["carried_donors"], remainder_jobs=state["distinct_jobs"],
                remainder_donors=len(record["remainder_donors"]))
