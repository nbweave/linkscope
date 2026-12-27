"""Explicit offline admission of immutable historical classification evidence.

This local wrapper is an import observation, never a vendor API receipt. Source
capture identity remains historical; only the invocation and admission are new.
"""

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import stat
import time

from linkscope.pipeline import _vendor_classification_context as context
from linkscope.pipeline._vendor_classification_native import finite_number as _finite_number
from linkscope.sources.base import CLASSIFICATION_FIELDS
from linkscope.sources.classification_profiles import resolve_classification_profile

NAME = "historical-classification-replay.json"
RAW_CONTEXT_NAME = "historical-raw-context.json"
CONTRACT = {"id": "historical-host-classification-replay", "version": 1}
PROJECTION = {"id": "historical-raw-classification-projection", "version": 1}
# Version 2 admits one failed service run's exact retained inputs into a fresh
# outdir, with the ORIGINAL collection clock and separately recorded new invocation.
CONTRACT_V2 = {"id": "historical-host-classification-replay", "version": 2}
ORIGIN_NAME = ".retained-origin"
ORIGIN_EVIDENCE = ("identity.json", "final-packet.json", "baseline.json", "prompt.xml", "response.schema.json",
                   "acceptance.json")
# Per carried shard: the original response and the attempt's worker contract (no lease id in any name).
CARRIED_EVIDENCE = ("responses/%s.json", "contracts/%s.prompt.xml", "contracts/%s.response.schema.json")
_EVIDENCE_DIRECTORIES = ["contracts", "responses"]
CARRIED_KEYS = frozenset({"origin_job_id", "origin_session_sha256", "origin_attempt", "donor_ids",
                          "packet_sha256", "response_sha256", "prompt_sha256", "schema_sha256",
                          "code_sha256", "compatibility"})
# ``job_ids`` is the exact origin queue job id list, in queue order: the witness dispositions must
# restate exactly it, so no origin job's worker disposition can be dropped or added after admission.
ORIGIN_KEYS = frozenset({"job_label", "session_sha256", "prompt_sha256", "schema_sha256", "code_sha256",
                         "manifest_code_sha256", "invalid_reason", "job_ids"})
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_LABEL = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")
_LEASE_ID = re.compile(r"[0-9a-f]{32}\Z")
# The one audited code-compatibility table, keyed by the ORIGINAL side only: (the origin queue's
# prompt sha256, the origin queue binding's classification code fingerprint exactly as
# vendor_classification._code_sha256 computed it over that commit's tree). Each entry names the
# current prompt it was audited against and a written justification. The current runtime code
# fingerprint is recorded as provenance (queue binding, eligibility 'current'), never a key: a later
# commit neither silently breaks nor silently widens an entry. Any origin outside this table is not
# reusable (code_incompatible), even when its prompt equals the current one. Schema, policy and
# prompt equality are necessary but are never treated as proof of code compatibility.
# 2026-10-22 scope note: each justification below describes the historical range it audited and is
# kept byte-for-byte with its digest. The later CLASSIFICATION-ROW-REPAIR-20261022 change to the
# fingerprinted files is outside those audits: it adds retry-only, source-free row diagnostics and
# an optional hash-bound previous-response check for a refused attempt's next claim. It changes no
# first-attempt input, no canonical validation and no acceptance of an original attempt, and it adds
# no entry here; carried results still require worker contracts without feedback.
CODE_COMPATIBILITY = {
    ("87b46e4d0adc10f29442f87f619959db8b292afcb235f107aee8a755800a0ef0",
     "17e5e3a6de7a8026ee3a29fc9b4911e8143b492d4b316e201aa7bb3dbf05b2e1"): {
        "origin_commit": "1de3ff6",
        "audited_current_prompt_sha256": "84e006091081f532d1726389895385d8e44657a2f671fa26bfaf805080748d9c",
        "justification": (
            "The audit covers the two changes that bear on acceptance: the prompt transition to the audited "
            "current prompt 84e00609 (editorial 20261007.3 -> 20261020.1) and the acceptance-equivalent "
            "validator change between 1de3ff6 and ca390ed. Over the fingerprinted files between those commits "
            "the shard worker-contract derivation (_vendor_classification_shard), claim and lease bookkeeping, "
            "the os-process bind/renew/exit admission, the native routes and complete() with its envelope, "
            "membership, identity and _check_worker_contract checks are unchanged; "
            "_vendor_classification_response.validate keeps the same accept/reject decision "
            "(_local_network_support was only refactored into the lazy _support_candidates); the additions are "
            "retry feedback for later os-process attempts, which no origin attempt records, and "
            "citation_feedback diagnostics. The prompt change only restates complete-path citation requirements "
            "for new PBN network citations that the unchanged validator already enforced; response schema, "
            "policy, taxonomy and priority are unchanged. Later changes in the fingerprinted files (after "
            "ca390ed) are carry-path additions only: retained admission, carried queue shards, their gates and "
            "assembly, new-work counts that exclude carried jobs, and this table; they change neither the prompt "
            "nor how an original attempt was claimed, completed or accepted. This audits the original acceptance semantics, not model-output equivalence; "
            "every carried result is still re-validated by the current validator."),
    },
}
# Origin identity fields that the admission itself restates.
_IDENTITY_FIELDS = ("raw_sha256", "context_sha256", "baseline_sha256", "dom_sha256", "prefix_sha256",
                    "run_start_sha256")
# The bounded per-replay acceptance witness: the original state subset that proves each carried
# shard was accepted by its own queue, plus every origin job's worker disposition.
ACCEPTANCE = {"id": "retained-acceptance-witness", "version": 1}
ACCEPTANCE_NAME = "acceptance.json"
_WITNESS_KEYS = frozenset({"contract", "session_sha256", "binding", "adapter_id", "frozen", "dispositions", "jobs"})
_DISPOSITION_FIELDS = ("attempt", "outcome", "host_turn_start_unix", "host_turn_end_unix", "stop_confirmed_unix")
# A 1de3ff6 attempt records exactly these worker-contract hashes (no retry feedback existed then).
_CONTRACT_KEYS = frozenset({"prompt_sha256", "schema_sha256"})
_TASK_PREFIX = "Read only the assigned packet and focused response schema. Write only "
_TASK_AFTER_PATH = ". Return one result for every assigned donor_id"


class _ReplayCompatibilityError(ValueError):
    """A fully validated replay source no longer has a current carry audit."""

    def __init__(self, admission, retained):
        super().__init__("carried_incompatible")
        self._source = admission, retained


def compatibility_label(origin_prompt, origin_code):
    return "%s:%s" % (origin_prompt, origin_code)


def compatibility_entry(origin_prompt, origin_code):
    return CODE_COMPATIBILITY.get((origin_prompt, origin_code))


def compatibility_admits(label, origin_prompt, origin_code, current_prompt):
    """Whether ``label`` names reusable results of exactly this origin under the current prompt.

    Only an audited table entry keyed by the origin prompt AND origin code fingerprint, whose audited
    current prompt is the prompt bound now, admits; any other label or origin is never reusable.
    """
    if not (_hash(origin_prompt) and _hash(origin_code) and _hash(current_prompt)):
        return False
    entry = compatibility_entry(origin_prompt, origin_code)
    return (entry is not None and label == compatibility_label(origin_prompt, origin_code)
            and entry["audited_current_prompt_sha256"] == current_prompt)


def contract_digest():
    """Digest of the audited table, part of what authorizes a replay admission."""
    return context.digest(sorted([list(key), value] for key, value in CODE_COMPATIBILITY.items()))


# ---- original acceptance predicates (evaluate and continuation share them) -----------------------

def worker_unresolved(job):
    """The canonical pending-worker rule: a pending cancellation, or an attempt with neither a
    terminal host-turn end nor a confirmed stop. Malformed records count as unresolved."""
    attempts = job.get("attempts") if type(job) is dict else None
    if type(attempts) is not list or job.get("cancellation_pending") not in (None, False):
        return True
    return any(not _attempt_stopped(attempt) for attempt in attempts)


def _attempt_stopped(attempt):
    """Check only timing that the existing disposition actually retains."""
    if type(attempt) is not dict:
        return False
    start = attempt.get("host_turn_start_unix")
    terminals = (attempt.get("host_turn_end_unix"), attempt.get("stop_confirmed_unix"))
    present = [value for value in (start, *terminals) if value is not None]
    # Live routes validate observation time; persisted stops survive later wall-clock changes.
    if any(not _finite_number(value) for value in present):
        return False
    return (any(value is not None for value in terminals)
            and (start is None or all(value is None or value >= start for value in terminals)))


def disposition(job):
    """The lease-free worker disposition of one origin job."""
    return dict(job_id=job["job_id"], status=job.get("status"), cancellation_pending=job.get("cancellation_pending"),
                attempts=[{key: attempt.get(key) for key in _DISPOSITION_FIELDS} for attempt in job["attempts"]])


def _attempt_finished(job, attempt):
    """A completed attempt with a terminal end, recorded the way its own route records one."""
    end = attempt.get("host_turn_end_unix")
    if (attempt.get("outcome") != "completed" or job.get("cancellation_pending") not in (None, False)
            or type(end) not in (int, float) or attempt.get("stop_confirmed_unix") is not None):
        return False
    if "os_process" in attempt:
        process = attempt["os_process"]
        terminal = process.get("terminal") if type(process) is dict else None
        if not (type(terminal) is dict and terminal.get("accept_result") is True
                and terminal.get("result_admitted") is True and terminal.get("observed_unix") == end):
            return False
    if "native_task" in attempt:
        native = attempt["native_task"]
        return type(native) is dict and native.get("terminal") == "completed"
    return True


def _single_acceptance(job, events):
    """The one post-freeze, non-provisional validated event of this job, or None."""
    frozen = [event.get("sequence") for event in events if type(event) is dict and event.get("kind") == "frozen"]
    if len(frozen) != 1 or type(frozen[0]) is not int:
        return None
    validated = [event for event in events if type(event) is dict and event.get("kind") == "validated"
                 and event.get("job_id") == job["job_id"] and event.get("provisional") is False
                 and type(event.get("sequence")) is int and event["sequence"] > frozen[0]]
    return validated[0] if len(validated) == 1 else None


def acceptance_reason(job, events):
    """None only when the origin queue itself accepted this job's last attempt after freeze."""
    attempt, lease = job["attempts"][-1], job.get("lease")
    lease_id = lease.get("lease_id") if type(lease) is dict else None
    if not (type(lease_id) is str and _LEASE_ID.fullmatch(lease_id) and type(attempt) is dict
            and attempt.get("lease_id") == lease_id and type(attempt.get("worker_id")) is str
            and attempt["worker_id"] == lease.get("worker_id") and attempt.get("attempt") == job.get("attempt")):
        return "envelope_mismatch"
    if not _attempt_finished(job, attempt):
        return "attempt_unfinished"
    accepted = _single_acceptance(job, events)
    if accepted is None:
        return "provisional_completion"
    if (accepted.get("lease_id"), accepted.get("worker_id")) != (lease_id, attempt["worker_id"]):
        return "acceptance_mismatch"
    return None


def _response_path(prompt_bytes):
    from xml.etree import ElementTree

    task = ElementTree.fromstring(prompt_bytes).find("task")
    text = task.text if task is not None else None
    context.require(type(text) is str and text.startswith(_TASK_PREFIX))
    path, found, _ = text[len(_TASK_PREFIX):].partition(_TASK_AFTER_PATH)
    context.require(bool(found) and path.startswith("/"))
    return path


def _derived_contract(job, prompt_bytes, *, session_sha256, adapter_id, canonical_prompt, canonical_schema, packet):
    """The worker prompt/schema the origin queue derived for this attempt (jobs._prepare_worker_contract)."""
    from linkscope.pipeline import _vendor_classification_jobs as jobs
    from linkscope.pipeline import _vendor_classification_shard as shard

    lease_id = job["lease"]["lease_id"]
    identity = dict(session_sha256=session_sha256, job_id=job["job_id"], lease_id=lease_id,
                    attempt=job["attempt"], packet_sha256=job["packet_sha256"])
    schema = jobs._bytes(shard.schema(jobs.decode(canonical_schema), packet, identity))
    path = _response_path(prompt_bytes)
    context.require(path.endswith("/workers/%s/%s/response.json" % (job["job_id"], lease_id)))
    prompt = shard.prompt(canonical_prompt, response_path=path, packet_version=packet["contract"]["version"],
                          check_available=adapter_id == "native-host")
    return prompt, schema


def worker_contract_reason(job, files, **origin):
    """Canonical _check_worker_contract, then the shard derivation from the origin canonical contract.

    ``files`` is the attempt's (prompt.xml, response.schema.json) bytes, None when absent; ``origin``
    names session_sha256, adapter_id, canonical_prompt, canonical_schema and the shard packet.
    """
    recorded = job["attempts"][-1].get("worker_contract")
    prompt, schema = files
    if recorded is None or prompt is None or schema is None:
        return "worker_contract_missing"
    if type(recorded) is not dict or set(recorded) != _CONTRACT_KEYS:
        return "worker_contract_unsupported"
    if (_sha(prompt), _sha(schema)) != (recorded["prompt_sha256"], recorded["schema_sha256"]):
        return "worker_contract_changed"
    try:
        derived = _derived_contract(job, prompt, **origin)
    except Exception:
        return "worker_contract_not_derived"
    return None if derived == (prompt, schema) else "worker_contract_not_derived"


def _sha(payload):
    return hashlib.sha256(payload).hexdigest()


def _max_jobs():
    from linkscope.pipeline import _vendor_classification_jobs as jobs

    return jobs.MAX_JOBS


def _vendor():
    from linkscope.pipeline import vendor_classification

    return vendor_classification


def _missing_side(name):
    return dict(field="snippet_" + name, status="missing", text=None, chars=0, truncated=False)


def raw_projection(raw, raw_sha256):
    """Project only retained ten fields, with richer context explicitly absent."""
    vendor = _vendor()
    sources = []
    for subject in context.subjects(raw):
        rows = []
        for index, row in enumerate(subject.get("donors") or []):
            if vendor._project(row, subject["domain"]) is None:
                continue
            fields = {field: deepcopy(row.get(field)) for field in CLASSIFICATION_FIELDS}
            source = dict(kind="historical_raw_projection", raw_sha256=raw_sha256,
                          captured_at=raw["produced_at"], subject=subject["domain"], raw_row_index=index)
            diagnostic = dict(kind="historical_raw_projection", evidence_class="saved_raw_fields",
                              not_verified=["current_href", "dom_placement", "vendor_context"],
                              subject=subject["domain"], url_from=fields["url_from"],
                              root_name_source=fields["root_name_source"], source=source,
                              url_to=dict(field="url_to", status="missing", value=None),
                              sides={name: _missing_side(name) for name in ("left", "right")})
            rows.append(dict(fields=fields, context=diagnostic))
        context.require(len(rows) <= 100)
        sources.append(dict(contract=PROJECTION, subject=subject["domain"],
                            source_identity=context.digest((raw_sha256, subject["domain"])),
                            collected_at=raw["produced_at"], received_rows=len(rows), rows=rows))
    profile = resolve_classification_profile("legacy10")
    return dict(contract=PROJECTION, raw_sha256=raw_sha256, collection_run_id=raw["run_id"],
                profile_id=profile.id, profile_sha256=profile.sha256, receipts=sources,
                context_availability="unavailable")


def source_context(outdir, admission):
    name = "vendor-context.json" if admission["context_kind"] == "retained_vendor" else RAW_CONTEXT_NAME
    return _vendor()._json(outdir / name)


def _validate_source(raw_bytes, retained, kind):
    vendor = _vendor()
    raw = vendor._decode(raw_bytes)
    vendor._schema_valid(raw, "raw.schema.json")
    if kind == "retained_vendor":
        rebuilt = vendor.build_context_record(
            raw_bytes, retained["receipts"], collection_run_id=raw["run_id"],
            manifest_fingerprint=retained["manifest_fingerprint"],
            profile_sha256=retained["profile_sha256"])
    else:
        context.require(kind == "raw_projection")
        rebuilt = raw_projection(raw, vendor._sha(raw_bytes))
    context.require(rebuilt == retained)
    return raw


def admit(outdir, manifest, *, retained_context=None):
    """Caller holds the outdir writer claim and has installed the socket guard."""
    vendor = _vendor()
    raw_bytes = vendor._read(outdir / "raw.json")
    kind = "raw_projection" if retained_context is None else "retained_vendor"
    if retained_context is None:
        retained_bytes = vendor._bytes(raw_projection(vendor._decode(raw_bytes), vendor._sha(raw_bytes)))
        context_path = outdir / RAW_CONTEXT_NAME
        original_path = None
    else:
        original_path = str(vendor._path(retained_context))
        retained_bytes = vendor._read(vendor._path(retained_context))
        context_path = outdir / "vendor-context.json"
    retained = vendor._decode(retained_bytes)
    raw = _validate_source(raw_bytes, retained, kind)
    clock_bytes = vendor._read(outdir / "run-start.json")
    clock = vendor._decode(clock_bytes)
    context.require(vendor._valid_start(clock))
    admission = dict(contract=CONTRACT, context_kind=kind,
                     manifest_fingerprint=manifest["fingerprint"], invocation=clock,
                     run_start_sha256=vendor._sha(clock_bytes), raw_sha256=vendor._sha(raw_bytes),
                     context_sha256=vendor._sha(retained_bytes), collection_run_id=raw["run_id"],
                     captured_at=raw["produced_at"], admitted_unix=time.time(),
                     original_manifest_fingerprint=retained.get("manifest_fingerprint"),
                     original_context_path=original_path, profile_id=retained["profile_id"],
                     profile_sha256=retained["profile_sha256"], lease_seconds=600)
    vendor._new(context_path, retained_bytes)
    vendor._new(outdir / NAME, vendor._bytes(admission))
    manifest["imported_provenance"]["classification_replay_sha256"] = vendor._sha(vendor._read(outdir / NAME))
    return admission


def validate(outdir, manifest, *, clock_bytes):
    vendor = _vendor()
    payload = vendor._read(outdir / NAME)
    admission = vendor._decode(payload)
    if type(admission) is dict and admission.get("contract") == CONTRACT_V2:
        admission, retained = _validate_v2(outdir, manifest, clock_bytes, payload, admission)
        if admission["compatibility"] is not None:
            # Source, witness and provenance checks finish before current audit incompatibility.
            origin = admission["origin"]
            current_prompt = vendor._sha(vendor._read(vendor._PROMPT, 1024 * 1024))
            current_schema = vendor._sha(vendor._read(vendor._SCHEMA, 1024 * 1024))
            if not (compatibility_admits(admission["compatibility"], origin["prompt_sha256"],
                                         origin["code_sha256"], current_prompt)
                    and origin["schema_sha256"] == current_schema):
                raise _ReplayCompatibilityError(admission, retained)
        return admission, retained
    context.require(admission["contract"] == CONTRACT and type(admission["contract"]["version"]) is int)
    context.require(admission["lease_seconds"] == 600 and type(admission["lease_seconds"]) is int)
    return _validate_common(outdir, manifest, clock_bytes, payload, admission)


def _validate_common(outdir, manifest, clock_bytes, payload, admission):
    vendor = _vendor()
    context.require(vendor._sha(payload) == manifest["imported_provenance"]["classification_replay_sha256"])
    context.require(admission["manifest_fingerprint"] == manifest["fingerprint"])
    context.require(manifest["input"]["settings"]["classification"]["mode"] == "host")
    context.require(admission["invocation"] == vendor._decode(clock_bytes)
                    and admission["run_start_sha256"] == vendor._sha(clock_bytes))
    raw_bytes = vendor._read(outdir / "raw.json")
    context.require(vendor._sha(raw_bytes) == admission["raw_sha256"]
                    == manifest["imported_provenance"]["raw_sha256"])
    retained = source_context(outdir, admission)
    name = "vendor-context.json" if admission["context_kind"] == "retained_vendor" else RAW_CONTEXT_NAME
    context.require(vendor._sha(vendor._read(outdir / name)) == admission["context_sha256"])
    raw = _validate_source(raw_bytes, retained, admission["context_kind"])
    context.require(admission["collection_run_id"] == raw["run_id"]
                    and admission["captured_at"] == raw["produced_at"])
    context.require(admission["original_manifest_fingerprint"] == retained.get("manifest_fingerprint"))
    context.require((admission["profile_id"], admission["profile_sha256"])
                    == (retained["profile_id"], retained["profile_sha256"]))
    selected = manifest["input"]["settings"]["classification"]
    context.require((selected["profile_id"], selected["profile_sha256"])
                    == (admission["profile_id"], admission["profile_sha256"]))
    context.require(type(admission["admitted_unix"]) in (int, float)
                    and admission["invocation"]["started_unix"] <= admission["admitted_unix"] <= time.time())
    datetime.fromisoformat(admission["captured_at"].replace("Z", "+00:00")).astimezone(timezone.utc)
    return admission, retained


def _hash(value):
    return type(value) is str and bool(_HASH.fullmatch(value))


def _label(value):
    return type(value) is str and bool(_LABEL.fullmatch(value))


def _validate_v2(outdir, manifest, clock_bytes, payload, admission):
    """Every v1 check, then the retained prefix, DOM, baseline, origin and carried bindings."""
    from linkscope.pipeline._run_start import RUN_START_VERSION, _valid_start

    vendor = _vendor()
    context.require(admission["context_kind"] == "retained_vendor")
    lease = admission["lease_seconds"]
    context.require(type(lease) is int and 1 <= lease <= 600)
    admission, retained = _validate_common(outdir, manifest, clock_bytes, payload, admission)
    prefix_bytes = vendor._read(outdir / "classification-prefix.json")
    prefix = vendor._decode(prefix_bytes)
    context.require(vendor._sha(prefix_bytes) == admission["prefix_sha256"])
    context.require(prefix["clock_sha256"] == admission["run_start_sha256"]
                    and prefix["original_clock"].encode("utf-8") == clock_bytes)
    context.require(all(prefix[key] == admission[key] for key in
                        ("raw_sha256", "context_sha256", "baseline_sha256", "dom_sha256")))
    context.require(vendor._sha(vendor._read(outdir / "classification-baseline.json")) == admission["baseline_sha256"])
    dom = outdir / "donor-reads.json"
    context.require(dom.exists() == (admission["dom_sha256"] is not None))
    context.require(admission["dom_sha256"] is None or vendor._sha(vendor._read(dom)) == admission["dom_sha256"])
    _validate_origin(outdir, admission, manifest, retained)
    replay = admission["replay_invocation"]
    context.require(_valid_start(replay) and replay["version"] == RUN_START_VERSION
                    and replay["invocation_id"] != admission["invocation"]["invocation_id"])
    context.require(admission["invocation"]["started_unix"] <= replay["started_unix"] <= admission["admitted_unix"])
    provenance = manifest["imported_provenance"]
    context.require(provenance["importer"] == "linkscope.pipeline._retained_replay"
                    and provenance["origin_label"] == admission["origin"]["job_label"])
    return admission, retained


def _validate_origin(outdir, admission, manifest, retained):
    """The origin, its compatibility label and the exact, cross-checked retained evidence set."""
    vendor = _vendor()
    origin, carried = admission["origin"], admission["carried"]
    context.require(type(origin) is dict and set(origin) == ORIGIN_KEYS and _label(origin["job_label"])
                    and all(_hash(origin[key]) for key in ("session_sha256", "prompt_sha256", "schema_sha256",
                                                            "code_sha256", "manifest_code_sha256")))
    origin_jobs = origin["job_ids"]
    context.require(type(origin_jobs) is list and 0 < len(origin_jobs) <= _max_jobs()
                    and all(_label(job_id) for job_id in origin_jobs) and len(set(origin_jobs)) == len(origin_jobs))
    eligibility = admission["eligibility"]
    context.require(type(eligibility) is dict and _hash(eligibility.get("digest")))
    context.require(type(carried) is list and context.digest(carried) == admission["carried_sha256"])
    compatibility = admission["compatibility"]
    if compatibility is None:
        context.require(not carried)  # an unsupported contract change never carries anything
    else:
        context.require(type(compatibility) is str
                        and compatibility == compatibility_label(origin["prompt_sha256"], origin["code_sha256"]))
    donors = []
    for entry in carried:
        context.require(type(entry) is dict and set(entry) == CARRIED_KEYS and _label(entry["origin_job_id"])
                        and entry["origin_session_sha256"] == origin["session_sha256"]
                        and all(entry[key] == origin[key] for key in ("prompt_sha256", "schema_sha256", "code_sha256"))
                        and entry["compatibility"] == compatibility
                        and entry["origin_job_id"] in origin_jobs
                        and type(entry["donor_ids"]) is list and bool(entry["donor_ids"]))
        donors.extend(entry["donor_ids"])
    context.require(len(donors) == len(set(donors)))
    expected = {*ORIGIN_EVIDENCE, *(name % entry["origin_job_id"] for entry in carried for name in CARRIED_EVIDENCE)}
    evidence = admission["evidence"]
    context.require(type(evidence) is dict and set(evidence) == expected
                    and len(expected) == len(ORIGIN_EVIDENCE) + len(CARRIED_EVIDENCE) * len(carried))
    context.require(_evidence_names(outdir / ORIGIN_NAME) == expected)  # nothing unlisted
    files = {}
    for name, sha in evidence.items():
        files[name] = vendor._read(outdir / ORIGIN_NAME / name)
        context.require(vendor._sha(files[name]) == sha)
    _cross_check(outdir, admission, manifest, retained, files)


def _evidence_names(root):
    """Every file under the evidence root; only the 'contracts' and 'responses' directories and no links."""
    info = os.lstat(root)
    context.require(stat.S_ISDIR(info.st_mode))
    names = set()
    for directory, subdirectories, files in os.walk(root, onerror=_raise):
        relative = Path(directory).relative_to(root)
        context.require(sorted(subdirectories) == _EVIDENCE_DIRECTORIES if relative == Path(".") else not subdirectories)
        context.require(all(stat.S_ISDIR(os.lstat(Path(directory) / name).st_mode) for name in subdirectories))
        for name in files:
            context.require(stat.S_ISREG(os.lstat(Path(directory) / name).st_mode))
            names.add((relative / name).as_posix())
    return names


def _raise(error):
    raise error


def _cross_check(outdir, admission, manifest, retained, files):
    """Retained evidence restates this admission, the new outdir's packet and baseline, and each carried shard."""
    from linkscope.modules.classify import resolve_donor_domain
    from linkscope.pipeline import _vendor_classification_jobs as jobs
    from linkscope.pipeline import _vendor_classification_policy as policy

    vendor, origin = _vendor(), admission["origin"]
    identity = vendor._decode(files["identity.json"])
    context.require(type(identity) is dict and "replay_admission_sha256" not in identity)
    context.require(all(identity.get(key) == admission[key] for key in _IDENTITY_FIELDS))
    context.require(identity.get("run_id") == admission["collection_run_id"]
                    and identity.get("invocation_id") == admission["invocation"]["invocation_id"]
                    and identity.get("started_unix") == admission["invocation"]["started_unix"]
                    and identity.get("manifest_fingerprint") == admission["original_manifest_fingerprint"])
    context.require(identity.get("packet_sha256") == vendor._sha(files["final-packet.json"])
                    and identity.get("prompt_sha256") == origin["prompt_sha256"] == vendor._sha(files["prompt.xml"])
                    and identity.get("schema_sha256") == origin["schema_sha256"]
                    == vendor._sha(files["response.schema.json"])
                    and identity.get("code_sha256") == origin["code_sha256"])
    # Authenticate the original packet under its exact known policy. New work
    # is independently built under the runtime policy by checked_sources().
    raw = vendor._decode(vendor._read(outdir / "raw.json"))
    original = vendor._decode(files["final-packet.json"])
    evidence_policy = original.get("evidence_policy")
    witness = _witness(admission, files)
    binding = witness["binding"]
    context.require(type(evidence_policy) is dict
                    and (evidence_policy.get("id"), evidence_policy.get("sha256"))
                    == (binding.get("policy_id"), binding.get("policy_sha256")))
    context.require(not admission["carried"] or evidence_policy == policy.descriptor())
    packet = context._retained_packet(raw, retained, taxonomy=manifest["input"]["settings"]["taxonomy"],
                                      resolve=resolve_donor_domain, evidence_policy=evidence_policy)
    context.require(files["final-packet.json"] == jobs._bytes(packet))
    baseline = vendor._decode(vendor._read(outdir / "classification-baseline.json"))
    context.require(files["baseline.json"] == jobs._bytes(baseline))
    cohort = {donor["donor_id"] for donor in packet["donors"]}
    for entry in admission["carried"]:
        context.require(vendor._sha(files["responses/%s.json" % entry["origin_job_id"]]) == entry["response_sha256"])
        context.require(set(entry["donor_ids"]) <= cohort and entry["packet_sha256"]
                        == jobs._sha(jobs._bytes(jobs.subset_packet(packet, entry["donor_ids"]))))
    _check_witness(admission, files, packet)


def _witness(admission, files):
    """The detached acceptance witness, bound to the admitted origin queue session and contract."""
    origin = admission["origin"]
    witness = _vendor()._decode(files[ACCEPTANCE_NAME])
    context.require(type(witness) is dict and set(witness) == _WITNESS_KEYS and witness["contract"] == ACCEPTANCE)
    binding = witness["binding"]
    context.require(type(binding) is dict and witness["session_sha256"] == context.digest(binding)
                    == origin["session_sha256"])
    context.require(all(binding.get(key) == origin[key] for key in ("prompt_sha256", "schema_sha256", "code_sha256")))
    dispositions = witness["dispositions"]
    context.require(type(dispositions) is list and all(type(item) is dict for item in dispositions))
    # A detached snapshot does not stop a predecessor: the origin was quiescent when admitted.
    context.require(not any(worker_unresolved(item) for item in dispositions))
    # Exactly the admitted origin job set, in queue order: none dropped, none added, none repeated.
    ids = [item.get("job_id") for item in dispositions]
    context.require(ids == origin["job_ids"] and type(witness["frozen"]) is list and type(witness["jobs"]) is dict
                    and set(witness["jobs"]) == {entry["origin_job_id"] for entry in admission["carried"]})
    return witness


def _check_witness(admission, files, packet):
    """Each carried response is the one its original queue accepted, from a finished, contracted attempt."""
    from linkscope.pipeline import _vendor_classification_jobs as jobs

    witness = _witness(admission, files)
    for entry in admission["carried"]:
        job_id = entry["origin_job_id"]
        record = witness["jobs"][job_id]
        context.require(type(record) is dict and set(record) == {"job", "validated"}
                        and type(record["validated"]) is list)
        job = record["job"]
        # As at evaluate (_retained_replay._status_reason): the invalidation left every carried job
        # "invalid"; any other stored status is a state it cannot have left, so it is never carried.
        context.require(type(job) is dict and job.get("status") == "invalid")
        context.require(job.get("job_id") == job_id and job.get("donor_ids") == entry["donor_ids"]
                        and job.get("packet_sha256") == entry["packet_sha256"]
                        and job.get("response_sha256") == entry["response_sha256"]
                        and job.get("attempt") == entry["origin_attempt"]
                        and type(job.get("attempts")) is list and bool(job["attempts"]))
        context.require(all(type(event) is dict and event.get("kind") == "validated" and event.get("job_id") == job_id
                            for event in record["validated"]))
        context.require(disposition(job) in witness["dispositions"])
        context.require(acceptance_reason(job, [*witness["frozen"], *record["validated"]]) is None)
        names = [name % job_id for name in CARRIED_EVIDENCE]
        context.require(worker_contract_reason(
            job, (files[names[1]], files[names[2]]), session_sha256=witness["session_sha256"],
            adapter_id=witness["adapter_id"], canonical_prompt=files["prompt.xml"],
            canonical_schema=files["response.schema.json"], packet=jobs.subset_packet(packet, entry["donor_ids"])) is None)
        envelope = _vendor()._decode(files[names[0]])
        context.require(type(envelope) is dict and tuple(envelope.get(key) for key in (
            "session_sha256", "job_id", "lease_id", "attempt", "packet_sha256")) == (
            witness["session_sha256"], job_id, job["lease"]["lease_id"], job["attempt"], job["packet_sha256"]))


def queue_options(outdir, manifest):
    """Queue creation options and admitted carried shards; a v1 replay is unchanged."""
    vendor = _vendor()
    payload = vendor._read(outdir / NAME)
    context.require(vendor._sha(payload) == manifest["imported_provenance"]["classification_replay_sha256"])
    admission = vendor._decode(payload)
    if admission.get("contract") != CONTRACT_V2:
        return {"lease_seconds": 600}, None
    responses = outdir / ORIGIN_NAME / "responses"
    carried = [dict(entry, response_path=str(responses / (entry["origin_job_id"] + ".json")))
               for entry in admission["carried"]]
    return {"lease_seconds": admission["lease_seconds"]}, carried


def binding_fields(outdir, admission):
    vendor = _vendor()
    fields = dict(replay_admission_path=str(outdir / NAME),
                  replay_admission_sha256=vendor._sha(vendor._read(outdir / NAME)),
                  historical_raw_sha256=admission["raw_sha256"],
                  historical_context_sha256=admission["context_sha256"])
    if admission["contract"] == CONTRACT_V2:
        # The carry key is what alone lets the queue accept carried shards.
        origin = admission["origin"]
        fields.update(replay_carried_sha256=admission["carried_sha256"],
                      replay_origin_session_sha256=origin["session_sha256"],
                      replay_origin_job_label=origin["job_label"],
                      replay_origin_prompt_sha256=origin["prompt_sha256"],
                      replay_origin_schema_sha256=origin["schema_sha256"],
                      replay_origin_code_sha256=origin["code_sha256"],
                      replay_compatibility=admission["compatibility"])
    return fields


def _checked_binding(binding):
    """Authenticate persisted replay authority without current-code or live-clock admission."""
    vendor = _vendor()
    path = vendor._path(binding["replay_admission_path"])
    context.require(path.name == NAME and vendor._sha(vendor._read(path)) == binding["replay_admission_sha256"])
    outdir = path.parent
    manifest = vendor._json(outdir / "run-manifest.json")
    context.require(vendor.verify_stored_manifest_identity(manifest))
    clock = vendor._read(outdir / "run-start.json")
    incompatible = None
    try:
        admission, retained = validate(outdir, manifest, clock_bytes=clock)
    except _ReplayCompatibilityError as error:
        admission, retained = error._source
        incompatible = error
    reserved = {key: value for key, value in binding.items()
                if isinstance(key, str) and str.startswith(key, ("replay_", "historical_"))}
    context.require(reserved == binding_fields(outdir, admission))
    context.require(binding["collection_run_id"] == admission["collection_run_id"]
                    and binding["manifest_fingerprint"] == manifest["fingerprint"])
    invocation = admission["invocation"]
    context.require(all(binding[key] == invocation[key] for key in
                        ("invocation_id", "started_unix", "deadline_unix"))
                    and binding["run_start_sha256"] == admission["run_start_sha256"]
                    and binding["profile_id"] == admission["profile_id"]
                    and binding["profile_sha256"] == admission["profile_sha256"])
    if incompatible is not None:
        raise incompatible
    return outdir, manifest, admission, retained


def checked_sources(packet, receipts, binding):
    """Queue replay branch authenticates the wrapper and exact source population."""
    vendor = _vendor()
    outdir, manifest, admission, retained = _checked_binding(binding)
    context.require(receipts == retained["receipts"])
    raw = vendor._json(outdir / "raw.json")
    settings = raw["settings"]
    country = settings.get("country_code") or (settings.get("geography") or {}).get("country_code")
    taxonomy = manifest["input"]["settings"]["taxonomy"]
    expected_binding = vendor.job_binding(outdir, collection_run_id=admission["collection_run_id"],
                                         profile_id=admission["profile_id"], profile_sha256=admission["profile_sha256"],
                                         country=country, taxonomy=taxonomy)
    context.require(dict(binding) == expected_binding)
    rebuilt = context.packet(raw, retained, taxonomy=taxonomy, resolve=vendor.resolve_donor_domain)
    context.require(packet == rebuilt)
    return {item["subject"]: context.digest(item) for item in receipts}
