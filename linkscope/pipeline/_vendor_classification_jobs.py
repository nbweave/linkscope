"""Durable, model-neutral host classification jobs and final reconciliation.

The host owns real model workers. This module owns only local receipts, leases,
validation, and assembly. An early result is never a classification stage: the
original complete prefix and canonical apply route remain the acceptance gate.
"""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time
from typing import Any, Mapping
import uuid

from linkscope.pipeline import _vendor_classification_context as context
from linkscope.pipeline import _vendor_classification_native as native
from linkscope.pipeline import _vendor_classification_process as process
from linkscope.pipeline import _vendor_classification_response as response
from linkscope.pipeline import _vendor_classification_shard as worker_contract
from linkscope.pipeline.outdir_lock import OutdirBusyError, claim_outdir_writer
from linkscope.pipeline.time_policy import deadline_expired

CONTRACT = {"id": "vendor-classification-jobs", "version": 1}
SHARD_CONTRACT = {"id": "vendor-classification-shard", "version": 1}
QUEUE_NAME = ".classification-jobs"
MAX_DONORS = 700
MAX_JOBS = 1400  # An early pass plus one final family-context reconciliation.
MAX_EVENTS = 16384
MAX_PACKET_BYTES = 8 * 1024 * 1024
MAX_JOB_BYTES = 512 * 1024
TARGET_JOB_ROWS = 50
MAX_DONOR_ROWS = 100  # The unchanged source receipt bound; a donor is indivisible.
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_STATE_BYTES = 32 * 1024 * 1024
MAX_FEEDBACK_BYTES = 64 * 1024
RETRY_FEEDBACK = {"id": "vendor-classification-retry-feedback", "version": 1}
# Present only in a retained-run replay (admission v2) binding; enables carried results.
REPLAY_CARRY_KEY = "replay_carried_sha256"
CARRIED_NAME = "carried"
_CARRIED_FIELDS = ("origin_job_id", "origin_session_sha256", "origin_attempt", "prompt_sha256",
                   "schema_sha256", "code_sha256", "compatibility")
_SHARD_KEYS = {"contract", "session_sha256", "job_id", "lease_id", "attempt", "packet_sha256", "results"}
ACTIVE = {"leased", "running", "returned"}
TERMINAL = {"invalid", "assembled"}
_ROOT = Path(__file__).resolve().parents[2]
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_SAFE_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")
_INVALID_REASONS = {
    "cancelled", "expired", "collection_failed", "privacy_refused",
    "partial_collection", "source_changed", "binding_changed", "worker_failed",
    "protocol_invalid", "unsupported_adapter", "capacity_unavailable",
}


class JobProtocolError(ValueError):
    """Finite diagnostic; never expose source text or arbitrary worker errors."""


def _require(condition: bool, reason: str = "invalid_protocol") -> None:
    if not condition:
        raise JobProtocolError(reason)


def _bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2,
                       allow_nan=False) + "\n").encode("utf-8")


def _sha(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _path(value: Path | str) -> Path:
    path = Path(value).absolute()
    _require(not any(item.is_symlink() or getattr(item, "is_junction", lambda: False)()
                     for item in (path, *path.parents)), "unsafe_path")
    return path


def _read(path: Path, limit: int) -> bytes:
    path = _path(path)
    before = path.stat()
    _require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1
             and before.st_size <= limit, "invalid_artifact")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as handle:
        opened = os.fstat(handle.fileno())
        _require((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                 == (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns))
        payload = handle.read(limit + 1)
        after = os.fstat(handle.fileno())
    final = path.stat()
    _require(len(payload) == before.st_size and len(payload) <= limit)
    _require((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
             == (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
             == (final.st_dev, final.st_ino, final.st_size, final.st_mtime_ns, final.st_ctime_ns),
             "artifact_changed")
    return payload


def _pairs(items):
    result = dict(items)
    _require(len(result) == len(items), "duplicate_json_key")
    return result


def _constant(_value):
    raise JobProtocolError("nonfinite_json")


def decode(payload: bytes) -> Any:
    try:
        result = json.loads(payload.decode("utf-8"), object_pairs_hook=_pairs,
                            parse_constant=_constant)
        # JSON's float parser also accepts a finite-looking exponent as infinity.
        _bytes(result)
        return result
    except (ValueError, TypeError, UnicodeError, OverflowError):
        raise JobProtocolError("invalid_json") from None


def _json(path: Path, limit: int = MAX_STATE_BYTES) -> dict[str, Any]:
    value = decode(_read(path, limit))
    _require(type(value) is dict)
    return value


def _new(path: Path, payload: bytes) -> None:
    path = _path(path)
    if path.exists():
        _require(_read(path, max(len(payload), MAX_RESPONSE_BYTES)) == payload,
                 "artifact_changed")
        return
    with path.open("xb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())


def _atomic(path: Path, payload: bytes) -> None:
    path = _path(path)
    with tempfile.NamedTemporaryFile(mode="wb", prefix=".write-", dir=path.parent,
                                     delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _locked(queue: Path | str):
    root = _path(queue)
    until = time.monotonic() + 2.0
    while True:
        try:
            claim = claim_outdir_writer(root)
            break
        except OutdirBusyError:
            _require(time.monotonic() < until, "queue_busy")
            time.sleep(0.005)
    with claim:
        yield root


def _load(root: Path) -> dict[str, Any]:
    state = _json(root / "state.json")
    _require(state.get("contract") == CONTRACT)
    _require((state.get("capability") or {}).get("adapter_id") != "claude-native-observed-v1",
             "unsupported_adapter")
    _require(state.get("session_sha256") == context.digest(state["binding"]), "binding_changed")
    _require(type(state["jobs"]) is list and len(state["jobs"]) <= MAX_JOBS)
    _require(type(state["events"]) is list and len(state["events"]) <= MAX_EVENTS)
    _require(_sha(_read(root / "prompt.xml", 1024 * 1024)) == state["binding"]["prompt_sha256"]
             and _sha(_read(root / "response.schema.json", 1024 * 1024)) == state["binding"]["schema_sha256"],
             "contract_changed")
    return state


def _event(state, kind: str, *, at: float | None = None, **fields) -> None:
    _require(len(state["events"]) < MAX_EVENTS, "event_limit")
    state["events"].append(dict(sequence=len(state["events"]) + 1, kind=kind,
                                at_unix=time.time() if at is None else at, **fields))


def _save(root, state) -> None:
    payload = _bytes(state)
    _require(len(payload) <= MAX_STATE_BYTES, "state_limit")
    _atomic(root / "state.json", payload)


def _invalidate(state, reason: str) -> None:
    _require(reason in _INVALID_REASONS)
    if state["status"] == "invalid":
        return
    state["status"] = "invalid"
    state["invalid_reason"] = reason
    for job in state["jobs"]:
        # An invalid queue bars new work; it does not stop an admitted host turn.
        if _pending_worker(job):
            job["cancellation_pending"] = True
        if job["status"] not in {"superseded", "invalid"}:
            job["status"] = "invalid"
    _event(state, "invalidated", reason=reason)


def global_expired(binding) -> bool:
    """A null global deadline never changes the finite per-worker lease."""
    return deadline_expired(binding["deadline_unix"])


def _pending_worker(job) -> bool:
    if job.get("cancellation_pending"):
        return True
    return any(attempt.get("stop_confirmed_unix") is None and attempt["host_turn_end_unix"] is None
               for attempt in job["attempts"])


def _alive(state, root, *, collecting=False, allow_assembled=False) -> None:
    _authenticate_replay_binding(state["binding"])
    if global_expired(state["binding"]):
        _invalidate(state, "expired")
        _save(root, state)
    _require(state["status"] not in TERMINAL or (allow_assembled and state["status"] == "assembled"),
             "queue_" + state["status"])
    if collecting:
        _require(state["status"] == "collecting", "collection_already_frozen")


def _number(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _timestamp(state, value: float | None) -> float:
    now = time.time()
    result = now if value is None else value
    _require(_number(result) and state["binding"]["started_unix"] <= result <= now + 5,
             "invalid_timestamp")
    return result


def _replay_binding(binding):
    return any(isinstance(key, str) and str.startswith(key, ("replay_", "historical_")) for key in binding)


def _authenticate_replay_binding(binding):
    """Reserved metadata cannot opt out of authentication by losing a selector."""
    if _replay_binding(binding):
        from linkscope.pipeline import _vendor_classification_replay as replay

        try:
            replay._checked_binding(binding)
        except replay._ReplayCompatibilityError:
            raise JobProtocolError("carried_incompatible") from None
        except Exception:
            raise JobProtocolError("invalid_replay_source") from None


def create(queue: Path | str, binding: Mapping[str, Any], *, requested_workers: int = 10,
           max_attempts: int = 2, lease_seconds: int = 120,
           prompt_path: Path | str | None = None, schema_path: Path | str | None = None):
    """Create once, or resume exactly the same invocation without changing time."""
    binding = deepcopy(dict(binding))
    required = {"invocation_id", "collection_run_id", "profile_id", "profile_sha256",
                "manifest_fingerprint", "run_start_sha256", "started_unix", "deadline_unix",
                "country", "taxonomy", "prompt_sha256", "schema_sha256"}
    _require(required <= set(binding), "incomplete_binding")
    _require(all(type(binding[key]) is str and bool(_HASH.fullmatch(binding[key]))
                 for key in required if key.endswith("sha256")), "invalid_binding")
    _require(all(type(binding[key]) is str and bool(binding[key]) for key in
                 ("invocation_id", "collection_run_id", "profile_id", "manifest_fingerprint", "country", "taxonomy")))
    end = binding["deadline_unix"]
    _require(_number(binding["started_unix"]) and binding["started_unix"] <= time.time()
             and (end is None or (_number(end) and binding["started_unix"] < end
                                  and time.time() < end)), "expired")
    _require(type(requested_workers) is int and 1 <= requested_workers <= 64)
    _require(type(max_attempts) is int and 1 <= max_attempts <= 3)
    _require(type(lease_seconds) is int and 1 <= lease_seconds <= 600)
    prompt = _read(_path(prompt_path or _ROOT / "docs/contracts/vendor-classification-prompt-v1.xml"), 1024 * 1024)
    schema = _read(_path(schema_path or _ROOT / "design/schemas/vendor-classification-response.schema.json"), 1024 * 1024)
    _require(_sha(prompt) == binding["prompt_sha256"] and _sha(schema) == binding["schema_sha256"],
             "contract_changed")
    _authenticate_replay_binding(binding)
    root = _path(queue)
    root.mkdir(parents=True, exist_ok=True)
    with _locked(root):
        if (root / "state.json").exists():
            state = _load(root)
            _require(state["binding"] == binding and state["requested_workers"] == requested_workers
                     and state["max_attempts"] == max_attempts and state["lease_seconds"] == lease_seconds,
                     "binding_changed")
            _require(_read(root / "prompt.xml", 1024 * 1024) == prompt
                     and _read(root / "response.schema.json", 1024 * 1024) == schema, "contract_changed")
            return _public(state, root)
        for name in ("packets", "workers"):
            (root / name).mkdir(exist_ok=True)
        _new(root / "prompt.xml", prompt)
        _new(root / "response.schema.json", schema)
        state = dict(contract=CONTRACT, binding=binding, session_sha256=context.digest(binding),
                     status="collecting", requested_workers=requested_workers,
                     max_attempts=max_attempts, lease_seconds=lease_seconds, capability=None,
                     sources={}, jobs=[], events=[], final=None,
                     metrics=dict(peak_concurrency=0, peak_recorded_concurrency=0,
                                  concurrency_basis="observed_host_turn_event_intervals",
                                  model_workers=[], tokens=None, cost=None,
                                  model_duration_seconds=None, inference_accuracy=None))
        _event(state, "created")
        _save(root, state)
        return _public(state, root)


def subset_packet(packet: Mapping[str, Any], donor_ids) -> dict[str, Any]:
    wanted = set(donor_ids)
    donors = [deepcopy(row) for row in packet["donors"] if row["donor_id"] in wanted]
    _require(len(donors) == len(wanted), "foreign_donor")
    result = {key: deepcopy(value) for key, value in packet.items()
              if key not in {"donors", "network_families", "subjects", "unique_donors", "received_rows"}}
    result.update(donors=donors, unique_donors=len(donors),
                  received_rows=sum(len(row["rows"]) for row in donors))
    # This marker is coordinator-owned and authenticated by each immutable
    # job packet hash. Workers cannot add it to a canonical full packet.
    result["shard_scope"] = {"id": "vendor-classification-shard-context", "version": 1}
    counts = {item["subject_domain"]: 0 for item in packet["subjects"]}
    for donor in donors:
        counts[donor["subject_domain"]] += len(donor["rows"])
    result["subjects"] = [dict(subject_domain=name, received_rows=count)
                          for name, count in counts.items() if count]
    if "network_families" in packet:
        result["network_families"] = [deepcopy(family) for family in packet["network_families"]
                                       if wanted.intersection(family["member_donor_ids"])]
    return result


def partition(packet: Mapping[str, Any], requested_workers: int = 10,
              *, max_job_bytes: int = MAX_JOB_BYTES) -> list[dict[str, Any]]:
    """Balance useful workers, with donor-atomic physical-row and byte bounds."""
    donors = packet["donors"]
    _require(type(donors) is list and len(donors) <= MAX_DONORS)
    _require(type(requested_workers) is int and 1 <= requested_workers <= 64)
    _require(type(max_job_bytes) is int and 0 < max_job_bytes <= MAX_JOB_BYTES)
    ids = [row["donor_id"] for row in donors]
    _require(len(ids) == len(set(ids)), "duplicate_donor")
    if not donors:
        return []
    row_counts = [len(donor["rows"]) for donor in donors]
    _require(all(1 <= count <= MAX_DONOR_ROWS for count in row_counts), "donor_group_row_limit")
    weights = [len(_bytes(subset_packet(packet, [donor_id]))) for donor_id in ids]
    _require(all(weight <= max_job_bytes for weight in weights), "donor_group_too_large")
    bins = [[] for _ in range(min(requested_workers, len(donors)))]
    sizes, rows = [0] * len(bins), [0] * len(bins)
    for index in sorted(range(len(donors)), key=lambda i: (-row_counts[i], -weights[i], i)):
        slot = None
        for candidate in sorted(range(len(bins)), key=lambda i: (rows[i], sizes[i], i)):
            # A donor above the focus target travels alone, within the existing
            # 100-row source bound. Never divide its rows between workers.
            if bins[candidate] and rows[candidate] + row_counts[index] > TARGET_JOB_ROWS:
                continue
            indexes = sorted(bins[candidate] + [index])
            encoded = len(_bytes(subset_packet(packet, [ids[i] for i in indexes])))
            if encoded <= max_job_bytes:
                slot = candidate
                break
        if slot is None:
            slot = len(bins)
            bins.append([])
            sizes.append(0)
            rows.append(0)
        bins[slot].append(index)
        rows[slot] += row_counts[index]
        sizes[slot] += weights[index]
    return [subset_packet(packet, [ids[i] for i in sorted(indexes)])
            for indexes in sorted((item for item in bins if item), key=lambda item: min(item))]


def _checked_sources(packet, receipts, binding):
    """Recheck existing capture receipts, including their privacy guard, offline."""
    from linkscope.modules.classify import resolve_donor_domain
    from linkscope.sources.base import CLASSIFICATION_FIELDS
    from linkscope.sources.vendor_link_context import _validate_row

    _require(len(_bytes(packet)) <= MAX_PACKET_BYTES, "packet_limit")
    if _replay_binding(binding):
        from linkscope.pipeline import _vendor_classification_replay as replay

        try:
            return replay.checked_sources(packet, receipts, binding)
        except Exception:
            raise JobProtocolError("invalid_replay_source") from None

    _require(type(receipts) is list and len(receipts) <= 7, "invalid_receipts")
    _require(packet["country"] == binding["country"] and packet["taxonomy"] == binding["taxonomy"]
             and packet["profile_id"] == binding["profile_id"], "binding_changed")
    by_subject = {}
    for receipt in receipts:
        subject = receipt.get("subject") if type(receipt) is dict else None
        _require(type(subject) is str and subject not in by_subject, "duplicate_subject")
        try:
            context._receipt(receipt, subject=subject, run_id=binding["collection_run_id"],
                             profile_id=binding["profile_id"], profile_sha256=binding["profile_sha256"])
            for row in receipt["rows"]:
                context._row(row, receipt, CLASSIFICATION_FIELDS, _validate_row)
        except Exception:
            raise JobProtocolError("invalid_source_receipt") from None
        by_subject[subject] = receipt
    rebuilt = context.packet({"settings": {"country_code": binding["country"]}},
                             {"profile_id": binding["profile_id"], "receipts": receipts},
                             taxonomy=binding["taxonomy"], resolve=resolve_donor_domain)
    _require(rebuilt["donors"] == packet["donors"]
             and rebuilt["subjects"] == packet["subjects"]
             and rebuilt["received_rows"] == packet["received_rows"]
             and rebuilt["unique_donors"] == packet["unique_donors"], "packet_source_mismatch")
    for key in ("contract", "evidence_policy", "network_families"):
        _require(packet.get(key) == rebuilt.get(key), "packet_policy_mismatch")
    return {subject: context.digest(receipt) for subject, receipt in by_subject.items()}


def _add_jobs(root, state, packet, source_ready_unix):
    created = []
    for shard in partition(packet, state["requested_workers"]):
        _require(len(state["jobs"]) < MAX_JOBS, "job_limit")
        job_id = "job-%04d" % (len(state["jobs"]) + 1)
        payload = _bytes(shard)
        _new(root / "packets" / (job_id + ".json"), payload)
        job = dict(job_id=job_id, packet_sha256=_sha(payload), status="queued", attempt=0,
                   donor_ids=[donor["donor_id"] for donor in shard["donors"]],
                   donor_count=len(shard["donors"]), source_ready_unix=source_ready_unix,
                   received_rows=shard["received_rows"], row_target=TARGET_JOB_ROWS,
                   row_target_exception=("indivisible_donor" if shard["received_rows"] > TARGET_JOB_ROWS else None),
                   enqueue_unix=time.time(), attempts=[], lease=None)
        state["jobs"].append(job)
        _event(state, "enqueued", job_id=job_id, donor_count=job["donor_count"],
               source_ready_unix=source_ready_unix)
        created.append(job_id)
    return created


def enqueue(queue: Path | str, packet, receipts, *, source_ready_unix=None):
    with _locked(queue) as root:
        state = _load(root)
        _alive(state, root, collecting=True)
        ready = _timestamp(state, source_ready_unix)
        try:
            sources = _checked_sources(packet, receipts, state["binding"])
            for subject, receipt_sha in sources.items():
                _require(subject not in state["sources"] or state["sources"][subject] == receipt_sha,
                         "source_changed")
        except Exception:
            _invalidate(state, "source_changed")
            _save(root, state)
            raise
        if sources and set(sources) <= set(state["sources"]):
            return {"enqueued": [], "status": state["status"]}
        _require(not set(sources).intersection(state["sources"]), "overlapping_source_batch")
        owned = {donor_id for job in state["jobs"] for donor_id in job["donor_ids"]}
        _require(not owned.intersection(donor["donor_id"] for donor in packet["donors"]), "duplicate_donor")
        state["sources"].update(sources)
        _event(state, "source_ready", at=ready, subjects=list(sources))
        created = _add_jobs(root, state, packet, ready)
        _save(root, state)
        return {"enqueued": created, "status": state["status"]}


def capability(queue: Path | str, *, adapter_id: str, model_subagents: bool,
               capacity: int, available_workers: int, observed_unix=None):
    with _locked(queue) as root:
        state = _load(root)
        _alive(state, root)
        _require(type(adapter_id) is str and bool(_SAFE_ID.fullmatch(adapter_id))
                 and adapter_id != "claude-native-observed-v1", "unsupported_adapter")
        _require(model_subagents is True and type(capacity) is int and 1 <= capacity <= 64
                 and type(available_workers) is int and 1 <= available_workers <= capacity,
                 "unsupported_adapter")
        descriptor = dict(adapter_id=adapter_id, model_subagents=True, capacity=capacity,
                          available_workers=available_workers,
                          observed_unix=_timestamp(state, observed_unix))
        if state["capability"] is not None:
            _require(state["capability"]["adapter_id"] == adapter_id, "adapter_changed")
        os_route = adapter_id.startswith(process.ADAPTER_PREFIX)
        if os_route:
            process.declare(adapter_id, _require)
            process.record_topology(state["metrics"])
        state["capability"] = descriptor
        _event(state, "capability", adapter_id=adapter_id, capacity=capacity,
               available_workers=available_workers)
        _save(root, state)
        return _public(state, root)


def _capacity(state):
    cap = state["capability"]
    return 0 if cap is None else min(state["requested_workers"], cap["capacity"], cap["available_workers"])


def _peak_intervals(state):
    events = []
    observed_until = time.time()
    any_started = False
    for job in state["jobs"]:
        for attempt in job["attempts"]:
            start = attempt["host_turn_start_unix"]
            if start is not None:
                any_started = True
                end = attempt["host_turn_end_unix"]
                end = observed_until if end is None else end
                # Same-tick observations prove that one worker ran, but cannot
                # resolve overlap between zero-duration observed intervals.
                if end > start:
                    events.extend([(start, 1), (end, -1)])
    active, peak = 0, int(any_started)
    for _, change in sorted(events):
        active += change
        peak = max(peak, active)
    state["metrics"]["peak_concurrency"] = peak


def _expire_leases(state):
    now = time.time()
    changed = False
    for job in state["jobs"]:
        if job["status"] in ACTIVE and now >= job["lease"]["deadline_unix"]:
            _event(state, "lease_expired", job_id=job["job_id"], lease_id=job["lease"]["lease_id"])
            job["attempts"][-1]["outcome"] = "expired"
            # An elapsed lease does not prove that a remote model stopped.
            # Keep its capacity reserved until the host confirms cancellation.
            job["status"] = "cancelling"
            job["cancellation_pending"] = True
            changed = True
    return changed


def _public(state, root, *, compact=False, event_cursor=0):
    result = deepcopy(state)
    result["worker_limit"] = _capacity(state)
    result["effective_workers"] = min(_capacity(state), len(state["metrics"]["model_workers"]))
    result["distinct_jobs"] = len(state["jobs"])
    result["actual_model_workers"] = len(state["metrics"]["model_workers"])
    result["queue"] = str(root)
    result["event_cursor"] = len(state["events"])
    if REPLAY_CARRY_KEY in state["binding"]:
        # Only a retained-run replay queue carries earlier results; new work counts stay separate.
        carried = [job for job in state["jobs"] if "carried" in job]
        result["distinct_jobs"] = len(state["jobs"]) - len(carried)
        result["carried_jobs"] = len(carried)
        result["carried_donors"] = sum(job["donor_count"] for job in carried)
        result["carried"] = _carried_summary(state["binding"], carried)
    if compact:
        result["events"] = result["events"][event_cursor:]
        result["sources"] = list(state["sources"])
        result["jobs"] = [{key: value for key, value in job.items()
                           if key not in {"donor_ids", "attempts"}} for job in result["jobs"]]
    return result


def snapshot(queue: Path | str, *, compact=False, event_cursor=0):
    _require(type(compact) is bool and type(event_cursor) is int and event_cursor >= 0)
    with _locked(queue) as root:
        state = _load(root)
        _authenticate_replay_binding(state["binding"])
        changed = False
        if state["status"] not in TERMINAL:
            if global_expired(state["binding"]):
                _invalidate(state, "expired")
                changed = True
            else:
                changed = _expire_leases(state)
        if changed:
            _save(root, state)
        return _public(state, root, compact=compact, event_cursor=event_cursor)


def _worker_contract_paths(root, job):
    directory = root / "workers" / job["job_id"] / job["lease"]["lease_id"]
    return directory / "prompt.xml", directory / "response.schema.json"


def _prepare_worker_contract(root, state, job, packet_bytes):
    """Materialize the exact accepted native envelope before advertising a claim."""
    packet = decode(packet_bytes)
    identity = dict(session_sha256=state["session_sha256"], job_id=job["job_id"],
                    lease_id=job["lease"]["lease_id"], attempt=job["attempt"],
                    packet_sha256=job["packet_sha256"])
    prompt_path, schema_path = _worker_contract_paths(root, job)
    schema_bytes = _bytes(worker_contract.schema(_json(root / "response.schema.json"), packet, identity))
    prompt_bytes = worker_contract.prompt(_read(root / "prompt.xml", 1024 * 1024),
                                          response_path=str(prompt_path.parent / "response.json"),
                                          packet_version=packet["contract"]["version"],
                                          check_available=state["capability"]["adapter_id"] == "native-host")
    _require(max(len(prompt_bytes), len(schema_bytes)) <= 1024 * 1024, "worker_contract_limit")
    _new(prompt_path, prompt_bytes)
    _new(schema_path, schema_bytes)
    job["attempts"][-1]["worker_contract"] = dict(prompt_sha256=_sha(prompt_bytes),
                                                schema_sha256=_sha(schema_bytes))
    return prompt_path, schema_path


def _check_worker_contract(root, job):
    # Historical claims retain their original contract; never silently migrate them.
    recorded = job["attempts"][-1].get("worker_contract")
    if recorded is not None:
        prompt_path, schema_path = _worker_contract_paths(root, job)
        _require(_sha(_read(prompt_path, 1024 * 1024)) == recorded["prompt_sha256"]
                 and _sha(_read(schema_path, 1024 * 1024)) == recorded["schema_sha256"],
                 "worker_contract_changed")
        if "feedback_sha256" in recorded:
            _require(_sha(_read(_feedback_path(root, job), MAX_FEEDBACK_BYTES)) == recorded["feedback_sha256"],
                     "worker_contract_changed")
        if "previous_response_sha256" in recorded:
            _require(_sha(_read(_previous_response_path(root, job), MAX_RESPONSE_BYTES))
                     == recorded["previous_response_sha256"], "worker_contract_changed")


def _feedback_path(root, job):
    return root / "workers" / job["job_id"] / job["lease"]["lease_id"] / "retry-feedback.txt"


PREVIOUS_RESPONSE_NAME = "previous-response.json"
_LEASE_ID = re.compile(r"[0-9a-f]{32}\Z")


def _previous_response_path(root, job):
    """This attempt's claim-local copy of the refused previous response."""
    return root / "workers" / job["job_id"] / job["lease"]["lease_id"] / PREVIOUS_RESPONSE_NAME


_FEEDBACK_ID = re.compile(r"[dfr]:[0-9a-f]{64}\Z")
_FEEDBACK_FIELDS = frozenset({"url_from", "snippet_left", "snippet_right", "root_name_source",
                              "page_type_source", "page_category_source"})
_FEEDBACK_RULE = (
    "Citation rule: for a new PBN result, the url_from reference on the family-qualified row must contain "
    "that row's complete raw parsed path, from its leading \"/\" through the end of the path, copied exactly "
    "including any percent escapes: quote exactly that path, or give value = the whole url_from string. "
    "A fragment of the path is insufficient. The route evidence and, for the two weaker routes, the "
    "page_type_source and page_category_source citations must come from that same row, as prompt.xml states.")
_ROW_RULE = (
    "Row rule: each evidence_refs row_id must be copied exactly from one of the listed row_id values of that "
    "same donor in packet.json, and its field and quote or value must come from that row. No identifier is "
    "suggested or corrected for you: do not guess or edit one.")
_QUOTE_RULE = (
    "Snippet quote rule: locate the named evidence_refs entry in previous-response.json and re-copy a "
    "nonempty substring of at most 200 code points from that donor's named row and snippet field in "
    "packet.json. Only a one-for-one U+202F/U+0020 space substitution is allowed in snippet quotes; "
    "every other character must match. Typed values, URL and metadata citations and all PBN network "
    "requirements retain their existing checks. No source text or suggested quote is supplied here.")
_FEEDBACK_CHOICE = (
    "PBN is never required. Re-examine each listed donor from the supplied evidence: you may instead choose "
    "another supported category or Other. Every other rule in prompt.xml still applies; the check may stop "
    "at the first error it meets, so this list need not be complete.")
_ROW_ENTRY_KEYS = frozenset({"code", "donor_id", "unknown_refs", "foreign_refs", "valid_row_ids"})
_UNKNOWN_REF_KEYS = frozenset({"ref_index", "row_id"})
_FOREIGN_REF_KEYS = frozenset({"ref_index", "row_id", "owner_donor_id"})


def _feedback_id(value, kind) -> bool:
    return type(value) is str and bool(_FEEDBACK_ID.fullmatch(value)) and value[0] == kind


def _pbn_feedback_line(entry):
    _require(type(entry) is dict and set(entry) == {"code", "donor_id", "family_id", "row_id",
                                                    "missing_fields", "required_path_chars"}
             and entry["code"] == response.FEEDBACK_CODES[0]
             and all(type(entry[key]) is str and _FEEDBACK_ID.fullmatch(entry[key]) and entry[key][0] == key[0]
                     for key in ("donor_id", "family_id", "row_id"))
             and type(entry["missing_fields"]) is list and entry["missing_fields"]
             and all(field in _FEEDBACK_FIELDS for field in entry["missing_fields"])
             and type(entry["required_path_chars"]) is int and 0 < entry["required_path_chars"] <= 1024,
             "invalid_retry_feedback")
    return ("- [%s] donor_id %s: a new PBN result lacked complete network citations on its "
            "family-qualified row row_id %s (family_id %s). Missing or incomplete evidence_refs "
            "field(s): %s. That row's complete raw parsed path is %d characters long."
            % (entry["code"], entry["donor_id"], entry["row_id"], entry["family_id"],
               ", ".join(entry["missing_fields"]), entry["required_path_chars"]))


def _row_ref_line(ref, donor_id, foreign):
    """(ref_index, cited row id or None, rendered sub-line) for one recorded bad reference."""
    _require(type(ref) is dict and set(ref) == (_FOREIGN_REF_KEYS if foreign else _UNKNOWN_REF_KEYS)
             and type(ref["ref_index"]) is int and 0 <= ref["ref_index"] < response.MAX_ROW_FEEDBACK_REFS,
             "invalid_retry_feedback")
    index, row_id = ref["ref_index"], ref["row_id"]
    if foreign:
        owner = ref["owner_donor_id"]
        _require(_feedback_id(row_id, "r") and _feedback_id(owner, "d") and owner != donor_id,
                 "invalid_retry_feedback")
        return index, row_id, ("  - evidence_refs[%d] row_id %s is a row of donor_id %s, not of this donor."
                               % (index, row_id, owner))
    if row_id is None:
        return index, None, "  - evidence_refs[%d] row_id is not a packet row identifier." % index
    _require(_feedback_id(row_id, "r"), "invalid_retry_feedback")
    return index, row_id, "  - evidence_refs[%d] row_id %s is not a row of this packet." % (index, row_id)


def _row_feedback_lines(entry):
    """Strictly re-validate one recorded evidence_row_invalid entry; never suggest an identifier."""
    _require(type(entry) is dict and set(entry) == _ROW_ENTRY_KEYS and _feedback_id(entry["donor_id"], "d")
             and all(type(entry[key]) is list for key in ("unknown_refs", "foreign_refs", "valid_row_ids")),
             "invalid_retry_feedback")
    donor_id, valid = entry["donor_id"], entry["valid_row_ids"]
    refs = ([_row_ref_line(ref, donor_id, False) for ref in entry["unknown_refs"]]
            + [_row_ref_line(ref, donor_id, True) for ref in entry["foreign_refs"]])
    indexes = {index for index, _, _ in refs}
    cited = {row_id for _, row_id, _ in refs if row_id is not None}
    _require(0 < len(refs) <= response.MAX_ROW_FEEDBACK_REFS and len(indexes) == len(refs)
             and 0 < len(valid) <= MAX_DONOR_ROWS and all(_feedback_id(row_id, "r") for row_id in valid)
             and len(set(valid)) == len(valid) and not cited & set(valid), "invalid_retry_feedback")
    return ["- [%s] donor_id %s: evidence_refs must cite this donor's own rows." % (entry["code"], donor_id),
            *[line for _, _, line in sorted(refs)],
            "  This donor's own row_id values in packet.json (%d): %s" % (len(valid), ", ".join(valid))]


def _feedback_entry_lines(entry):
    """(rule kind or None, rendered lines) for one recorded entry."""
    if entry == {"code": response.FEEDBACK_CODES[1]}:
        return None, ["- [%s] No specific citation gap could be described without source text. Re-check the "
                      "response against every rule in prompt.xml and the schema." % response.FEEDBACK_CODES[1]]
    if type(entry) is dict and entry.get("code") == response.ROW_FEEDBACK_CODE:
        return "row", _row_feedback_lines(entry)
    if type(entry) is dict and entry.get("code") == response.QUOTE_FEEDBACK_CODE:
        return "quote", [_quote_feedback_line(entry)]
    return "pbn", [_pbn_feedback_line(entry)]


def _quote_feedback_line(entry):
    """Revalidate the finite location record before rendering any stored value."""
    _require(set(entry) == {"code", "donor_id", "row_id", "ref_index", "field"}
             and _feedback_id(entry["donor_id"], "d") and _feedback_id(entry["row_id"], "r")
             and type(entry["ref_index"]) is int and 0 <= entry["ref_index"] < response.MAX_ROW_FEEDBACK_REFS
             and type(entry["field"]) is str and entry["field"] in response.SNIPPET_FIELDS,
             "invalid_retry_feedback")
    return ("- [%s] donor_id %s: evidence_refs[%d] quote does not match supplied field %s on own row_id %s."
            % (entry["code"], entry["donor_id"], entry["ref_index"], entry["field"], entry["row_id"]))


def _feedback_text(previous, record):
    """Render a recorded feedback record; it holds identifiers, field names and counts only."""
    entries = record.get("entries") if type(record) is dict and record.get("contract") == RETRY_FEEDBACK else None
    _require(type(entries) is list and 0 < len(entries) <= response.MAX_FEEDBACK_ENTRIES
             and type(previous) is int, "invalid_retry_feedback")
    lines = ["The official check rejected the previous attempt (attempt %d) of this job. This note holds only "
             "identifiers, field names and counts derived by that check; it contains no source text." % previous, ""]
    kinds = set()
    for entry in entries:
        kind, entry_lines = _feedback_entry_lines(entry)
        kinds.add(kind)
        lines += entry_lines
    lines += ["", *([_FEEDBACK_RULE] if "pbn" in kinds else []), *([_ROW_RULE] if "row" in kinds else []),
              *([_QUOTE_RULE] if "quote" in kinds else []),
              _FEEDBACK_CHOICE]
    return "\n".join(lines) + "\n"


def _bounded_feedback(attempt, entries):
    """The longest renderable prefix of detailed entries within the claim bound, else the coarse record.

The bound is enforced when the record is written, so a later claim never meets
worker_contract_limit for a record this queue produced.
"""
    coarse = dict(contract=dict(RETRY_FEEDBACK), entries=[{"code": response.FEEDBACK_CODES[1]}])
    detailed = [entry for entry in entries if entry != {"code": response.FEEDBACK_CODES[1]}]
    for count in range(min(len(detailed), response.MAX_FEEDBACK_ENTRIES), 0, -1):
        record = dict(coarse, entries=detailed[:count])
        try:
            if len(_feedback_text(attempt, record).encode("utf-8")) <= MAX_FEEDBACK_BYTES:
                return record
        except JobProtocolError:
            continue
    return coarse


# Default for the payload keywords below: read the current lease's response.json at that point.
_LEASE_FILE = object()


def _lease_response(root, job, payload=_LEASE_FILE):
    """The given bytes already read under this lock, a read of the lease's response.json, or a refusal.

None stands for a read that already failed: every caller sees it as that same failure.
"""
    if payload is _LEASE_FILE:
        path = root / "workers" / job["job_id"] / job["lease"]["lease_id"] / "response.json"
        return _read(path, MAX_RESPONSE_BYTES)
    _require(payload is not None, "invalid_artifact")
    return payload


def _read_lease_response(root, job):
    """Read the current lease's response.json once; None when it cannot be read."""
    try:
        return _lease_response(root, job)
    except (OSError, ValueError):
        return None


def _response_echo(envelope, state, job, lease_id, attempt) -> bool:
    """Whether a shard envelope's identity echo is exactly this job's given lease and attempt."""
    return (type(envelope) is dict and set(envelope) == _SHARD_KEYS and envelope["contract"] == SHARD_CONTRACT
            and type(envelope["contract"]["version"]) is int
            and envelope["session_sha256"] == state["session_sha256"] and envelope["job_id"] == job["job_id"]
            and envelope["lease_id"] == lease_id and type(envelope["attempt"]) is int
            and envelope["attempt"] == attempt and envelope["packet_sha256"] == job["packet_sha256"])


def _refused_response(root, state, job, *, payload=_LEASE_FILE):
    """Size and hash of the current lease's refused response, or None when it is not a bound shard envelope."""
    lease_id = job["lease"]["lease_id"]
    try:
        payload = _lease_response(root, job, payload)
        _require(_response_echo(decode(payload), state, job, lease_id, job["attempt"]))
    except (OSError, ValueError):
        return None
    return {"sha256": _sha(payload), "bytes": len(payload)}


def _previous_response(root, state, job, previous):
    """The exact refused bytes the previous attempt recorded, rechecked against its own assignment."""
    binding, lease_id = previous["refused_response"], previous.get("lease_id")
    _require(type(binding) is dict and set(binding) == {"sha256", "bytes"}
             and type(binding["sha256"]) is str and bool(_HASH.fullmatch(binding["sha256"]))
             and type(binding["bytes"]) is int and 0 < binding["bytes"] <= MAX_RESPONSE_BYTES
             and type(lease_id) is str and bool(_LEASE_ID.fullmatch(lease_id))
             and type(previous.get("attempt")) is int, "invalid_retry_feedback")
    try:
        payload = _read(root / "workers" / job["job_id"] / lease_id / "response.json", MAX_RESPONSE_BYTES)
        _require(len(payload) == binding["bytes"] and _sha(payload) == binding["sha256"]
                 and _response_echo(decode(payload), state, job, lease_id, previous["attempt"]))
    except (OSError, ValueError):
        raise JobProtocolError("previous_response_changed") from None
    return payload


def _prepare_retry_feedback(root, state, job, process_epoch):
    """Bind the preceding model attempt's recorded feedback into this attempt's contract.

Only the os-process route records retry feedback (retire_os_process_result); the
returned claim fields are empty for every other route and for a first attempt.
When that attempt also bound its refused response, the exact bytes are rechecked
and copied beside the feedback before anything is written; any difference refuses
the claim (fail closed). A record without that binding retries with feedback only.
"""
    previous = next((attempt for attempt in reversed(job["attempts"][:-1])
                     if attempt.get("outcome") not in {process.PROVIDER_CAUSE, "worker_unavailable"}), None)
    if process_epoch is None or previous is None or previous.get("retry_feedback") is None:
        return {}
    payload = _feedback_text(previous["attempt"], previous["retry_feedback"]).encode("utf-8")
    _require(len(payload) <= MAX_FEEDBACK_BYTES, "worker_contract_limit")
    prior = None if previous.get("refused_response") is None else _previous_response(root, state, job, previous)
    path = _feedback_path(root, job)
    _new(path, payload)
    contract = job["attempts"][-1]["worker_contract"]
    contract["feedback_sha256"] = _sha(payload)
    result = {"feedback_path": str(path)}
    if prior is not None:
        copy = _previous_response_path(root, job)
        _new(copy, prior)
        contract["previous_response_sha256"] = _sha(prior)
        result.update(previous_response_path=str(copy), previous_response_sha256=_sha(prior))
    return result


def claim(queue: Path | str, *, worker_id: str):
    with _locked(queue) as root:
        state = _load(root)
        _alive(state, root)
        _require(type(worker_id) is str and bool(_SAFE_ID.fullmatch(worker_id)), "invalid_worker")
        _require(state["capability"] is not None, "unsupported_adapter")
        _expire_leases(state)
        _alive(state, root)
        active = [job for job in state["jobs"] if job["status"] in ACTIVE or _pending_worker(job)]
        _require(not any(job["lease"]["worker_id"] == worker_id for job in active), "worker_busy")
        native_host = state["capability"]["adapter_id"] == "native-host"
        _require(not native_host or not any(attempt["worker_id"] == worker_id
                 for job in state["jobs"] for attempt in job["attempts"]), "native_alias_reused")
        native_epoch = native.epoch(state, _require) if native.enabled(state) else None
        _require(native_epoch is None or not native.alias_used(state, worker_id), "native_alias_reused")
        process_epoch = process.epoch(state, _require) if process.enabled(state) else None
        _require(process_epoch is None or not process.alias_used(state, worker_id), "process_alias_reused")
        queued = next((job for job in state["jobs"] if job["status"] == "queued"
                       and process.claimable(state, job)), None)
        if queued is None or len(active) >= _capacity(state):
            _save(root, state)
            return None
        job = queued
        payload = _read(root / "packets" / (job["job_id"] + ".json"), MAX_JOB_BYTES)
        _require(_sha(payload) == job["packet_sha256"], "packet_changed")
        lease_id = uuid.uuid4().hex
        response_dir = root / "workers" / job["job_id"] / lease_id
        response_dir.mkdir(parents=True, exist_ok=False)
        job["attempt"] += 1
        job["status"] = "leased"
        lease_end = time.time() + state["lease_seconds"]
        if state["binding"]["deadline_unix"] is not None:
            lease_end = min(state["binding"]["deadline_unix"], lease_end)
        job["lease"] = dict(lease_id=lease_id, worker_id=worker_id, deadline_unix=lease_end)
        job["attempts"].append(dict(attempt=job["attempt"], **job["lease"],
                                    claim_unix=time.time(), host_turn_start_unix=None, host_turn_end_unix=None,
                                    model_start_unix=None, model_end_unix=None,
                                    model_duration_seconds=None, tokens=None, cost=None, outcome=None))
        if native_epoch is not None:
            job["attempts"][-1]["native_coordinator_epoch"] = native_epoch
        if process_epoch is not None:
            job["attempts"][-1]["process_coordinator_epoch"] = process_epoch
        prompt_path, schema_path = root / "prompt.xml", root / "response.schema.json"
        if native_epoch is not None or native_host or process_epoch is not None:
            prompt_path, schema_path = _prepare_worker_contract(root, state, job, payload)
        feedback = _prepare_retry_feedback(root, state, job, process_epoch)
        _event(state, "claimed", job_id=job["job_id"], lease_id=lease_id, worker_id=worker_id,
               attempt=job["attempt"])
        _save(root, state)
        result = dict(job_id=job["job_id"], lease_id=lease_id, attempt=job["attempt"],
                      packet_sha256=job["packet_sha256"], session_sha256=state["session_sha256"],
                      packet_path=str(root / "packets" / (job["job_id"] + ".json")),
                      response_dir=str(response_dir), response_path=str(response_dir / "response.json"),
                      prompt_path=str(prompt_path), schema_path=str(schema_path),
                      donor_count=job["donor_count"], deadline_unix=job["lease"]["deadline_unix"], **feedback)
        if native_host:
            result["protocol_cwd"] = str(_ROOT)
            for command in ("check", "started", "ended", "complete"):
                request = dict(job_id=job["job_id"], lease_id=lease_id, worker_id=worker_id)
                if command in {"started", "ended"}:
                    request["observation_kind"] = "host_turn_" + command
                result[command + "_argv"] = [
                    sys.executable, "-m", "linkscope.pipeline._vendor_classification_job_cli",
                    command, "--queue", str(root), "--json",
                    json.dumps(request, sort_keys=True, allow_nan=False),
                ]
        if process_epoch is not None:
            result.update(_process_claim_actions(root, job, worker_id))
        return result


def _process_claim_actions(root, job, worker_id):
    """Read-only check and canonical complete only; process receipts replace started/ended."""
    request = json.dumps(dict(job_id=job["job_id"], lease_id=job["lease"]["lease_id"], worker_id=worker_id),
                         sort_keys=True, allow_nan=False)
    result = {"protocol_cwd": str(_ROOT)}
    for command in ("check", "complete"):
        result[command + "_argv"] = [sys.executable, "-m", "linkscope.pipeline._vendor_classification_job_cli",
                                     command, "--queue", str(root), "--json", request]
    return result


def _lease(state, job_id, lease_id, worker_id, *, allow_expired=False):
    job = next((item for item in state["jobs"] if item["job_id"] == job_id), None)
    _require(job is not None and job["lease"] is not None, "unknown_job")
    _require(job["lease"]["lease_id"] == lease_id and job["lease"]["worker_id"] == worker_id,
             "stale_lease")
    _require(allow_expired or time.time() < job["lease"]["deadline_unix"], "expired_lease")
    return job


def _live_lease(state, root, job_id, lease_id, worker_id):
    """Recheck the original clock and worker expiry after potentially slow validation."""
    _alive(state, root)
    return _lease(state, job_id, lease_id, worker_id)


def _bound_attempt(attempt) -> bool:
    return "native_task" in attempt or "os_process" in attempt


def _legacy_guard(attempt, *, stop_reason=None) -> None:
    """Bound workers use correlated receipts; legacy calls cannot invent their timing or stop."""
    if "process_coordinator_epoch" in attempt:
        # Only a gated child that was never bound (never released to exec) may be
        # released by assertion; once bound, only process receipts may stop it.
        _require(stop_reason == "worker_unavailable" and not _bound_attempt(attempt),
                 "process_protocol_required")
    _require(not _bound_attempt(attempt), "native_protocol_required")


def started(queue: Path | str, *, job_id, lease_id, worker_id, at_unix=None,
            observation_kind="model_started"):
    _require(observation_kind in {"model_started", "host_turn_started"}, "invalid_metric")
    with _locked(queue) as root:
        state = _load(root)
        _alive(state, root)
        job = _lease(state, job_id, lease_id, worker_id)
        _require(job["status"] == "leased", "invalid_transition")
        _legacy_guard(job["attempts"][-1])
        at = _timestamp(state, at_unix)
        _require(at >= job["attempts"][-1]["claim_unix"], "invalid_timestamp")
        _live_lease(state, root, job_id, lease_id, worker_id)
        job["status"] = "running"
        job["attempts"][-1]["host_turn_start_unix"] = at
        if observation_kind == "model_started":
            job["attempts"][-1]["model_start_unix"] = at
        if worker_id not in state["metrics"]["model_workers"]:
            state["metrics"]["model_workers"].append(worker_id)
        observed = sum(item["status"] == "running" or (
            bool(item.get("cancellation_pending")) and item["attempts"][-1]["host_turn_start_unix"] is not None
            and item["attempts"][-1]["host_turn_end_unix"] is None) for item in state["jobs"])
        state["metrics"]["peak_recorded_concurrency"] = max(state["metrics"]["peak_recorded_concurrency"], observed)
        _peak_intervals(state)
        _event(state, observation_kind, at=at, job_id=job_id, lease_id=lease_id, worker_id=worker_id)
        _save(root, state)
        return {"status": job["status"]}


def ended(queue: Path | str, *, job_id, lease_id, worker_id, at_unix=None,
          model_duration_seconds=None, tokens=None, cost=None, model=None,
          observation_kind="model_ended"):
    _require(observation_kind in {"model_ended", "host_turn_ended"}, "invalid_metric")
    with _locked(queue) as root:
        state = _load(root)
        _alive(state, root)
        job = _lease(state, job_id, lease_id, worker_id)
        _require(job["status"] == "running", "invalid_transition")
        attempt = job["attempts"][-1]
        _legacy_guard(attempt)
        at = _timestamp(state, at_unix)
        _require(at >= attempt["host_turn_start_unix"], "invalid_timestamp")
        for value in (model_duration_seconds, cost):
            _require(value is None or (_number(value) and value >= 0), "invalid_metric")
        _require(tokens is None or (type(tokens) is int and tokens >= 0), "invalid_metric")
        _require(model is None or (type(model) is str and len(model) <= 128), "invalid_metric")
        _live_lease(state, root, job_id, lease_id, worker_id)
        attempt.update(host_turn_end_unix=at,
                       model_end_unix=at if observation_kind == "model_ended" else None,
                       model_duration_seconds=model_duration_seconds,
                       tokens=tokens, cost=cost, model=model)
        job["status"] = "returned"
        _peak_intervals(state)
        _event(state, observation_kind, at=at, job_id=job_id, lease_id=lease_id, worker_id=worker_id)
        _save(root, state)
        return {"status": job["status"]}


def _canonical(results, packet, identity):
    return {"contract": packet["contract"], "results": results,
            **{key: identity[key] for key in response.ECHO_FIELDS}}


def _empty_baseline(packet):
    return {"donors": [dict(subject_domain=row["subject_domain"], donor_domain=row["donor_domain"],
                            all_categories=[]) for row in packet["donors"]]}


def _validate_results(results, packet, identity, baseline=None):
    from linkscope.modules.classify_rules import CATEGORIES

    if baseline is None:
        baseline = _empty_baseline(packet)
    try:
        response.validate(_canonical(results, packet, identity), packet, identity, baseline, CATEGORIES)
    except Exception:
        raise JobProtocolError("invalid_shard_response") from None


def _envelope_inputs(root, state, job, *, payload=_LEASE_FILE):
    """Every contract, packet, envelope and identity check that precedes result validation."""
    _check_worker_contract(root, job)
    packet_bytes = _read(root / "packets" / (job["job_id"] + ".json"), MAX_JOB_BYTES)
    _require(_sha(packet_bytes) == job["packet_sha256"], "packet_changed")
    packet = decode(packet_bytes)
    payload = _lease_response(root, job, payload)
    envelope = decode(payload)
    _require(type(envelope) is dict and set(envelope) == {
        "contract", "session_sha256", "job_id", "lease_id", "attempt", "packet_sha256", "results"},
        "invalid_shard_envelope")
    _require(envelope["contract"] == SHARD_CONTRACT and type(envelope["contract"]["version"]) is int)
    _require(envelope["session_sha256"] == state["session_sha256"] and envelope["job_id"] == job["job_id"]
             and envelope["lease_id"] == job["lease"]["lease_id"] and type(envelope["attempt"]) is int
             and envelope["attempt"] == job["attempt"] and envelope["packet_sha256"] == job["packet_sha256"],
             "stale_shard_response")
    ids = [row.get("donor_id") for row in envelope["results"] if type(row) is dict] if type(envelope["results"]) is list else []
    _require(len(ids) == len(job["donor_ids"]) and len(ids) == len(set(ids))
             and set(ids) == set(job["donor_ids"]), "shard_membership_mismatch")
    identity = state["final"]["identity"] if state["final"] else {key: state["binding"].get(key, "0" * 64)
                                                                  for key in response.ECHO_FIELDS}
    baseline = _json(root / "baseline.json") if state["final"] else None
    return envelope, payload, packet, identity, baseline


def _envelope(root, state, job, *, payload=_LEASE_FILE):
    envelope, payload, packet, identity, baseline = _envelope_inputs(root, state, job, payload=payload)
    _validate_results(envelope["results"], packet, identity, baseline)
    return envelope, _sha(payload)


def _retry_feedback(root, state, job, *, payload=_LEASE_FILE):
    """Finite, source-free reasons the canonical check refused this retired contribution."""
    from linkscope.modules.classify_rules import CATEGORIES

    try:
        envelope, _, packet, identity, baseline = _envelope_inputs(root, state, job, payload=payload)
        canonical = _canonical(envelope["results"], packet, identity)
        entries = response.citation_feedback(canonical, packet, identity, baseline or _empty_baseline(packet),
                                             CATEGORIES)
        entries = entries + response.row_feedback(canonical, packet)
        entries = entries + response.quote_feedback(canonical, packet)
    except Exception:
        entries = []
    # Never record what a later claim could not render or bind within its bound.
    return _bounded_feedback(job["attempt"], entries)


def check(queue: Path | str, *, job_id, lease_id, worker_id):
    """Validate one current contribution without accepting it or changing the queue."""
    with _locked(queue) as root:
        state = _load(root)

        def current_job():
            _authenticate_replay_binding(state["binding"])
            job = _lease(state, job_id, lease_id, worker_id, allow_expired=True)
            now = time.time()
            _require(state["status"] != "invalid", "queue_invalid")
            _require(state["status"] in {"collecting", "frozen"}, "invalid_transition")
            _require(not deadline_expired(state["binding"]["deadline_unix"], now=now), "queue_expired")
            _require(now < job["lease"]["deadline_unix"], "expired_lease")
            _require(job["status"] in ACTIVE | {"completed"}
                     and not job.get("cancellation_pending"), "invalid_transition")
            return job

        job = current_job()
        envelope, sha = _envelope(root, state, job)
        state = _load(root)
        job = current_job()
        _require(envelope["session_sha256"] == state["session_sha256"]
                 and envelope["attempt"] == job["attempt"]
                 and envelope["packet_sha256"] == job["packet_sha256"], "stale_shard_response")
        if job["status"] == "completed":
            _require(job["response_sha256"] == sha, "response_changed")
        return dict(status="VALID_RESPONSE", accepted=False, job_id=job_id,
                    donors=len(envelope["results"]), response_sha256=sha)


def complete(queue: Path | str, *, job_id, lease_id, worker_id):
    with _locked(queue) as root:
        state = _load(root)
        _alive(state, root)
        job = _lease(state, job_id, lease_id, worker_id)
        _require(job["status"] in {"returned", "completed"}, "invalid_transition")
        start = time.monotonic()
        _, sha = _envelope(root, state, job)
        _live_lease(state, root, job_id, lease_id, worker_id)
        if job["status"] == "completed":
            _require(job["response_sha256"] == sha, "response_changed")
            return {"status": "completed", "provisional": state["status"] != "frozen"}
        job.update(status="completed", response_sha256=sha, validation_unix=time.time())
        job["attempts"][-1]["outcome"] = "completed"
        _event(state, "validated", job_id=job_id, lease_id=lease_id, worker_id=worker_id,
               validation_seconds=time.monotonic() - start, provisional=state["status"] != "frozen")
        _save(root, state)
        return {"status": "completed", "provisional": state["status"] != "frozen"}


def _record_failure(state, job, reason, ended_at=None):
    """Keep terminal stop disposition shared by legacy and correlated native receipts."""
    job["attempts"][-1]["outcome"] = reason
    if ended_at is not None:
        attempt = job["attempts"][-1]
        attempt["stop_confirmed_unix"] = ended_at
        if attempt["host_turn_start_unix"] is not None and attempt["host_turn_end_unix"] is None:
            attempt["host_turn_end_unix"] = ended_at
    job["cancellation_pending"] = False
    if job["status"] not in {"superseded", "invalid"}:
        # Attempts suspended because the provider refused service do not count (os-process route
        # only; the key is absent for every other adapter, so their disposition is unchanged).
        counted = job["attempt"] - job.get("provider_suspensions", 0)
        job["status"] = "queued" if counted < state["max_attempts"] else "failed"
    _event(state, "worker_failed", job_id=job["job_id"], lease_id=job["lease"]["lease_id"],
           worker_id=job["lease"]["worker_id"], reason=reason)
    if job["status"] == "failed":
        _invalidate(state, "worker_failed")
    _peak_intervals(state)


def fail(queue: Path | str, *, job_id, lease_id, worker_id, reason="worker_failed", stopped=False, at_unix=None):
    _require(reason in {"worker_failed", "worker_cancelled", "malformed_response", "worker_unavailable"})
    with _locked(queue) as root:
        state = _load(root)
        _require(type(stopped) is bool)
        if not stopped:
            _alive(state, root)
        job = _lease(state, job_id, lease_id, worker_id, allow_expired=stopped)
        _legacy_guard(job["attempts"][-1], stop_reason=reason if stopped else None)
        _require(job["status"] in ACTIVE or (stopped and job["status"] in
                  {"cancelling", "superseded", "invalid"}), "invalid_transition")
        _require(stopped or job["status"] == "returned", "worker_stop_unconfirmed")
        ended_at = None
        if stopped:
            ended_at = _timestamp(state, at_unix)
            attempt = job["attempts"][-1]
            _require(ended_at >= max(attempt["claim_unix"], attempt["host_turn_start_unix"] or attempt["claim_unix"]),
                     "invalid_timestamp")
        else:
            _live_lease(state, root, job_id, lease_id, worker_id)
        _record_failure(state, job, reason, ended_at)
        _save(root, state)
        return {"status": job["status"]}


def _native_job(root, state, supplied, *, allow_expired=False):
    job = _lease(state, supplied["job_id"], supplied["lease_id"], supplied["worker_id"],
                 allow_expired=allow_expired)
    native.epoch(state, _require)
    native.identity(state, job, supplied, _require)
    payload = _read(root / "packets" / (job["job_id"] + ".json"), MAX_JOB_BYTES)
    _require(_sha(payload) == supplied["packet_sha256"], "packet_changed")
    _check_worker_contract(root, job)
    return job


def _native_live(root, state, supplied):
    return _live_lease(state, root, supplied["job_id"], supplied["lease_id"], supplied["worker_id"])


def _native_ongoing(job):
    attempt = job["attempts"][-1]
    _require(job["status"] in {"leased", "running"} and not job.get("cancellation_pending")
             and attempt["host_turn_end_unix"] is None and attempt.get("stop_confirmed_unix") is None
             and attempt["outcome"] is None, "native_inactive")


def _native_decision(root, state, job, parsed, since, *, accept_result=True):
    """Use one post-validation processing snapshot for expiry and receipt freshness."""
    now = time.time()
    if accept_result:
        if deadline_expired(state["binding"]["deadline_unix"], now=now):
            _invalidate(state, "expired")
            _save(root, state)
        _require(state["status"] not in TERMINAL, "queue_" + state["status"])
        _require(now < job["lease"]["deadline_unix"], "expired_lease")
    # These are bounded scalar predicates, not another receipt validator/read.
    _require(native.finite_number(now) and since <= parsed["query_started_unix"]
             <= parsed["observed_unix"] <= now
             and now - parsed["observed_unix"] <= native.MAX_OBSERVATION_AGE_SECONDS,
             "stale_native_observation")
    return now


def bind_native_task(queue: Path | str, *, job_id, lease_id, worker_id, session_sha256,
                     attempt, packet_sha256, receipt):
    """Bind one actual creation receipt; it need not contain a running observation."""
    supplied = dict(job_id=job_id, lease_id=lease_id, worker_id=worker_id,
                    session_sha256=session_sha256, attempt=attempt, packet_sha256=packet_sha256)
    with _locked(queue) as root:
        state = _load(root)
        _alive(state, root)
        job = _native_job(root, state, supplied)
        _native_ongoing(job)
        parsed = native.parse_receipt(receipt, "creation", _require)
        _require(parsed["coordinator_epoch"] == native.epoch(state, _require), "native_binding_changed")
        metadata = job["attempts"][-1].get("native_task")
        if metadata is not None:
            metadata = native.binding(state, job, supplied, parsed, _require)
            ack = native.replay(metadata, parsed, "bind_native_task", None, _require)
            _require(ack is not None, "native_already_bound")
            _require(parsed["observed_unix"] <= time.time(), "future_native_observation")
            _native_live(root, state, supplied)
            return ack
        _require(job["status"] == "leased" and job["attempts"][-1]["host_turn_start_unix"] is None,
                 "native_orphan_unconfirmed")
        _require(parsed["sequence"] == 1, "invalid_native_sequence")
        _require(not native.name_used(state, parsed["agent_name"]), "native_name_reused")
        native.fresh(parsed, now=time.time(), since=job["attempts"][-1]["claim_unix"], require=_require)
        _native_live(root, state, supplied)
        native.fresh(parsed, now=time.time(), since=job["attempts"][-1]["claim_unix"], require=_require)
        _native_decision(root, state, job, parsed, job["attempts"][-1]["claim_unix"])
        metadata = native.new_binding(supplied, parsed, job["lease"]["deadline_unix"])
        ack = native.ack(job, parsed)
        native.record(metadata, parsed, "bind_native_task", None, ack)
        job["attempts"][-1]["native_task"] = metadata
        state["metrics"]["model_workers"].append(parsed["agent_name"])
        _event(state, "native_task_bound", at=parsed["observed_unix"], job_id=job_id,
               lease_id=lease_id, worker_id=worker_id, agent_name=parsed["agent_name"],
               proof_kind=native.PROOF_KIND)
        _save(root, state)
        return ack


def _native_running(state, job, parsed):
    if job["status"] == "leased":
        job["status"] = "running"
        job["attempts"][-1]["host_turn_start_unix"] = parsed["observed_unix"]
        _event(state, "native_task_running_observed", at=parsed["observed_unix"],
               job_id=job["job_id"], agent_name=parsed["agent_name"])
    observed = sum(item["status"] == "running" or (
        bool(item.get("cancellation_pending")) and item["attempts"][-1]["host_turn_start_unix"] is not None
        and item["attempts"][-1]["host_turn_end_unix"] is None) for item in state["jobs"])
    state["metrics"]["peak_recorded_concurrency"] = max(state["metrics"]["peak_recorded_concurrency"], observed)
    _peak_intervals(state)


def _native_deadline(state, job, parsed):
    period = state["lease_seconds"]
    _require(type(period) is int and 1 <= period <= 600, "invalid_native_period")
    result = max(job["lease"]["deadline_unix"], parsed["observed_unix"] + period)
    if state["binding"]["deadline_unix"] is not None:
        result = min(result, state["binding"]["deadline_unix"])
    return result


def renew_native_task(queue: Path | str, *, job_id, lease_id, worker_id, session_sha256,
                      attempt, packet_sha256, receipt, expected_deadline_unix):
    """Renew finite ownership from one fresh actual running observation, not a timer tick."""
    _require(native.finite_number(expected_deadline_unix), "invalid_native_deadline")
    supplied = dict(job_id=job_id, lease_id=lease_id, worker_id=worker_id,
                    session_sha256=session_sha256, attempt=attempt, packet_sha256=packet_sha256)
    with _locked(queue) as root:
        state = _load(root)
        _alive(state, root)
        job = _native_job(root, state, supplied)
        _native_ongoing(job)
        parsed = native.parse_receipt(receipt, "running", _require)
        metadata = native.binding(state, job, supplied, parsed, _require)
        ack = native.replay(metadata, parsed, "renew_native_task", expected_deadline_unix, _require)
        if ack is not None:
            _require(parsed["observed_unix"] <= time.time(), "future_native_observation")
            _native_live(root, state, supplied)
            return ack
        _require(expected_deadline_unix == job["lease"]["deadline_unix"], "stale_native_deadline")
        native.fresh(parsed, now=time.time(), since=metadata["last_observed_unix"], require=_require)
        deadline = _native_deadline(state, job, parsed)
        _native_live(root, state, supplied)
        native.fresh(parsed, now=time.time(), since=metadata["last_observed_unix"], require=_require)
        _native_decision(root, state, job, parsed, metadata["last_observed_unix"])
        job["lease"]["deadline_unix"] = deadline
        _native_running(state, job, parsed)
        metadata["renewal_count"] += 1
        ack = native.ack(job, parsed)
        native.record(metadata, parsed, "renew_native_task", expected_deadline_unix, ack)
        _save(root, state)
        return ack


def _native_terminal_record(state, job, metadata, parsed, accept_result, decision_unix):
    if job["attempts"][-1]["host_turn_end_unix"] is None:
        job["attempts"][-1]["host_turn_end_unix"] = parsed["observed_unix"]
    metadata["terminal"] = "completed"
    if accept_result:
        job["status"] = "returned"
        _peak_intervals(state)
        _event(state, "native_task_terminal", at=parsed["observed_unix"], job_id=job["job_id"],
               agent_name=parsed["agent_name"], result_admitted=True)
    else:
        if deadline_expired(state["binding"]["deadline_unix"], now=decision_unix):
            _invalidate(state, "expired")
        _record_failure(state, job, "worker_cancelled", parsed["observed_unix"])


def _native_terminal_allowed(job, metadata, accept_result):
    if metadata["terminal"] is None:
        return job["status"] in ACTIVE | {"cancelling", "superseded", "invalid"}
    # A genuine completed host task may still have an invalid/missing shard.
    # A new terminal receipt can retire that returned contribution, not upgrade it.
    return (not accept_result and metadata["terminal"] == "completed"
            and job["status"] in {"returned", "cancelling", "superseded", "invalid"}
            and job["attempts"][-1]["outcome"] != "completed")


def native_task_terminal(queue: Path | str, *, job_id, lease_id, worker_id, session_sha256,
                         attempt, packet_sha256, receipt, accept_result=True):
    """Record a correlated host completed branch, including completion before any active read.

    ``accept_result=False`` is stop bookkeeping only and may retire a late,
    cancelled or superseded owned task. It never admits that task's response.
    """
    _require(type(accept_result) is bool, "invalid_native_terminal_mode")
    supplied = dict(job_id=job_id, lease_id=lease_id, worker_id=worker_id,
                    session_sha256=session_sha256, attempt=attempt, packet_sha256=packet_sha256)
    with _locked(queue) as root:
        state = _load(root)
        if accept_result:
            _alive(state, root)
        job = _native_job(root, state, supplied, allow_expired=not accept_result)
        parsed = native.parse_receipt(receipt, "completed", _require)
        metadata = native.binding(state, job, supplied, parsed, _require)
        if accept_result and metadata["terminal"] is None:
            _native_ongoing(job)
        ack = native.replay(metadata, parsed, "native_task_terminal", accept_result, _require)
        if ack is not None:
            _require(parsed["observed_unix"] <= time.time(), "future_native_observation")
            if accept_result:
                _native_live(root, state, supplied)
                _require(not job.get("cancellation_pending") and job["status"] in {"returned", "completed"},
                         "native_inactive")
            return ack
        _require(_native_terminal_allowed(job, metadata, accept_result), "native_inactive")
        native.fresh(parsed, now=time.time(), since=metadata["last_observed_unix"], require=_require)
        if accept_result:
            _native_live(root, state, supplied)
            _native_ongoing(job)
        native.fresh(parsed, now=time.time(), since=metadata["last_observed_unix"], require=_require)
        decision_unix = _native_decision(root, state, job, parsed, metadata["last_observed_unix"],
                                         accept_result=accept_result)
        _native_terminal_record(state, job, metadata, parsed, accept_result, decision_unix)
        ack = native.ack(job, parsed, result_admitted=accept_result)
        native.record(metadata, parsed, "native_task_terminal", accept_result, ack)
        _save(root, state)
        return ack


def _process_job(root, state, supplied, *, allow_expired=False):
    job = _lease(state, supplied["job_id"], supplied["lease_id"], supplied["worker_id"],
                 allow_expired=allow_expired)
    process.epoch(state, _require)
    process.identity(state, job, supplied, _require)
    payload = _read(root / "packets" / (job["job_id"] + ".json"), MAX_JOB_BYTES)
    _require(_sha(payload) == supplied["packet_sha256"], "packet_changed")
    _check_worker_contract(root, job)
    return job


def _process_live(root, state, supplied):
    return _live_lease(state, root, supplied["job_id"], supplied["lease_id"], supplied["worker_id"])


def _process_ongoing(job):
    attempt = job["attempts"][-1]
    _require(job["status"] in {"leased", "running"} and not job.get("cancellation_pending")
             and attempt["host_turn_end_unix"] is None and attempt.get("stop_confirmed_unix") is None
             and attempt["outcome"] is None, "process_inactive")


def _process_decision(root, state, job, parsed, since, *, admitting=True):
    """Use one post-validation processing snapshot for expiry and receipt freshness."""
    now = time.time()
    if admitting:
        if deadline_expired(state["binding"]["deadline_unix"], now=now):
            _invalidate(state, "expired")
            _save(root, state)
        _require(state["status"] not in TERMINAL, "queue_" + state["status"])
        _require(now < job["lease"]["deadline_unix"], "expired_lease")
    process.fresh(parsed, now=now, since=since, require=_require)
    return now


def _process_bind_replay(root, state, job, supplied, parsed, attempt_cap_seconds):
    metadata = process.binding(state, job, supplied, parsed, _require)
    ack = process.replay(metadata, parsed, "bind_os_process", attempt_cap_seconds, _require)
    _require(ack is not None, "process_already_bound")
    _require(parsed["observed_unix"] <= time.time(), "future_process_observation")
    _process_live(root, state, supplied)
    return ack


def bind_os_process(queue: Path | str, *, job_id, lease_id, worker_id, session_sha256,
                    attempt, packet_sha256, receipt, attempt_cap_seconds):
    """Bind one gated worker process before it is released to exec the model.

    The fixed per-attempt cap is persisted here and bounds every later renewal.
    """
    supplied = dict(job_id=job_id, lease_id=lease_id, worker_id=worker_id,
                    session_sha256=session_sha256, attempt=attempt, packet_sha256=packet_sha256)
    with _locked(queue) as root:
        state = _load(root)
        _alive(state, root)
        job = _process_job(root, state, supplied)
        _process_ongoing(job)
        parsed = process.parse_receipt(receipt, "created", _require)
        _require(parsed["coordinator_epoch"] == process.epoch(state, _require), "process_binding_changed")
        _require(process.valid_cap(attempt_cap_seconds, state["lease_seconds"]), "invalid_process_cap")
        current = job["attempts"][-1]
        if "os_process" in current:
            return _process_bind_replay(root, state, job, supplied, parsed, attempt_cap_seconds)
        _require(job["status"] == "leased" and current["host_turn_start_unix"] is None,
                 "process_orphan_unconfirmed")
        _require(parsed["sequence"] == 1, "invalid_process_sequence")
        _require(not process.used(state, parsed["process"]), "process_reused")
        process.check_boot(parsed, None, _require)
        process.fresh(parsed, now=time.time(), since=current["claim_unix"], require=_require)
        _process_live(root, state, supplied)
        _process_decision(root, state, job, parsed, current["claim_unix"])
        metadata = process.new_binding(supplied, parsed, claim_unix=current["claim_unix"],
                                       cap_seconds=attempt_cap_seconds)
        ack = process.ack(job, metadata, parsed["sequence"])
        process.record(metadata, parsed, "bind_os_process", attempt_cap_seconds, ack)
        current["os_process"] = metadata
        label = process.label(parsed["process"])
        state["metrics"]["model_workers"].append(label)
        _event(state, "os_process_bound", at=parsed["observed_unix"], job_id=job_id, lease_id=lease_id,
               worker_id=worker_id, process=label, proof_kind=process.PROOF_KIND,
               attempt_cap_seconds=attempt_cap_seconds)
        _save(root, state)
        return ack


def _process_running(state, job, parsed):
    if job["status"] == "leased":
        job["status"] = "running"
        job["attempts"][-1]["host_turn_start_unix"] = parsed["observed_unix"]
        _event(state, "os_process_alive_observed", at=parsed["observed_unix"],
               job_id=job["job_id"], lease_id=job["lease"]["lease_id"])
    observed = sum(item["status"] == "running" or (
        bool(item.get("cancellation_pending")) and item["attempts"][-1]["host_turn_start_unix"] is not None
        and item["attempts"][-1]["host_turn_end_unix"] is None) for item in state["jobs"])
    state["metrics"]["peak_recorded_concurrency"] = max(state["metrics"]["peak_recorded_concurrency"], observed)
    _peak_intervals(state)


def renew_os_process(queue: Path | str, *, job_id, lease_id, worker_id, session_sha256,
                     attempt, packet_sha256, receipt, expected_deadline_unix):
    """Renew finite ownership from one fresh alive observation, never past the attempt cap."""
    _require(native.finite_number(expected_deadline_unix), "invalid_process_deadline")
    supplied = dict(job_id=job_id, lease_id=lease_id, worker_id=worker_id,
                    session_sha256=session_sha256, attempt=attempt, packet_sha256=packet_sha256)
    with _locked(queue) as root:
        state = _load(root)
        _alive(state, root)
        job = _process_job(root, state, supplied)
        _process_ongoing(job)
        parsed = process.parse_receipt(receipt, "alive", _require)
        metadata = process.binding(state, job, supplied, parsed, _require)
        ack = process.replay(metadata, parsed, "renew_os_process", expected_deadline_unix, _require)
        if ack is not None:
            _require(parsed["observed_unix"] <= time.time(), "future_process_observation")
            _process_live(root, state, supplied)
            return ack
        _require(expected_deadline_unix == job["lease"]["deadline_unix"], "stale_process_deadline")
        process.check_boot(parsed, metadata["process"], _require)
        process.fresh(parsed, now=time.time(), since=metadata["last_observed_unix"], require=_require)
        _process_live(root, state, supplied)
        now = _process_decision(root, state, job, parsed, metadata["last_observed_unix"])
        _require(now < metadata["cap_unix"], "process_cap_reached")
        job["lease"]["deadline_unix"] = process.next_deadline(
            job["lease"]["deadline_unix"], parsed["observed_unix"], state["lease_seconds"],
            metadata["cap_unix"], state["binding"]["deadline_unix"])
        _process_running(state, job, parsed)
        metadata["renewal_count"] += 1
        ack = process.ack(job, metadata, parsed["sequence"])
        process.record(metadata, parsed, "renew_os_process", expected_deadline_unix, ack)
        _save(root, state)
        return ack


def _process_admits(state, job, parsed, accept_result, now):
    """Admission needs a clean exit and a live, uncancelled, unsuperseded assignment."""
    return (process.admissible(parsed["observation"], accept_result)
            and state["status"] not in TERMINAL
            and not deadline_expired(state["binding"]["deadline_unix"], now=now)
            and now < job["lease"]["deadline_unix"]
            and job["status"] in {"leased", "running"} and not job.get("cancellation_pending")
            and job["attempts"][-1]["outcome"] is None)


def _process_terminal_record(state, job, metadata, parsed, accept_result, now):
    observation = parsed["observation"]
    admitted = _process_admits(state, job, parsed, accept_result, now)
    metadata["terminal"] = dict(observation=deepcopy(observation), observed_unix=parsed["observed_unix"],
                                accept_result=accept_result, result_admitted=admitted)
    details = ({"exit_code": observation["exit_code"], "signal": observation["signal"]}
               if observation["kind"] == "exited" else {"reason": observation["reason"]})
    _event(state, "os_process_" + observation["kind"], at=parsed["observed_unix"], job_id=job["job_id"],
           lease_id=job["lease"]["lease_id"], result_admitted=admitted, **details)
    if admitted:
        job["attempts"][-1]["host_turn_end_unix"] = parsed["observed_unix"]
        job["status"] = "returned"
        _peak_intervals(state)
        return admitted
    if deadline_expired(state["binding"]["deadline_unix"], now=now):
        _invalidate(state, "expired")
    if process.provider_suspension(observation, accept_result, job, now):
        _record_provider_suspension(state, job, parsed["observed_unix"])
        return admitted
    _record_failure(state, job, process.failure_reason(observation, accept_result), parsed["observed_unix"])
    return admitted


def _record_provider_suspension(state, job, ended_at):
    """Stop bookkeeping that keeps the attempt record and requeues without spending an attempt."""
    attempt = job["attempts"][-1]
    attempt["outcome"] = process.PROVIDER_CAUSE
    attempt["stop_confirmed_unix"] = ended_at
    if attempt["host_turn_start_unix"] is not None and attempt["host_turn_end_unix"] is None:
        attempt["host_turn_end_unix"] = ended_at
    job["provider_suspensions"] = job.get("provider_suspensions", 0) + 1
    job["cancellation_pending"] = False
    job["status"] = "queued"
    _event(state, "worker_provider_unavailable", job_id=job["job_id"], lease_id=job["lease"]["lease_id"],
           worker_id=job["lease"]["worker_id"], suspensions=job["provider_suspensions"])
    _peak_intervals(state)


def extend_provider_allowance(queue: Path | str, *, job_id, session_sha256, packet_sha256, adapter_id,
                              expected_attempt, expected_suspensions, expected_grants, grant_id):
    """Administrator-authorized extension of ONE held job's provider-refusal allowance.

    Bound to the exact queue/session/packet/adapter identity and the expected durable state
    (attempt, provider_suspensions, grant count). It appends an audited grant record and
    never resets suspensions, attempts, counted failures or clocks, never touches sources
    and never admits anything. The exact same grant replays its recorded ACK; any other
    request against a changed state refuses without mutation.
    """
    request = process.grant_request(expected_attempt, expected_suspensions, expected_grants, grant_id, _require)
    with _locked(queue) as root:
        state = _load(root)
        _require(process.enabled(state), "process_adapter_required")
        _require(state["capability"]["adapter_id"] == adapter_id, "adapter_changed")
        job = next((item for item in state["jobs"] if item["job_id"] == job_id), None)
        _require(job is not None, "unknown_job")
        _require(session_sha256 == state["session_sha256"] and packet_sha256 == job["packet_sha256"],
                 "stale_provider_grant")
        grants = job.get("provider_grants", [])
        recorded = next((grant for grant in grants if grant["grant_id"] == grant_id), None)
        if recorded is not None:
            _require(recorded["request"] == request, "provider_grant_changed")
            return process.grant_ack(job, recorded, replayed=True)
        _alive(state, root)
        payload = _read(root / "packets" / (job["job_id"] + ".json"), MAX_JOB_BYTES)
        _require(_sha(payload) == job["packet_sha256"], "packet_changed")
        _require(job["attempt"] == expected_attempt and job.get("provider_suspensions", 0) == expected_suspensions
                 and len(grants) == expected_grants, "stale_provider_grant")
        _require(job["status"] == "queued" and not job.get("cancellation_pending") and not _pending_worker(job)
                 and process.held(state, job), "provider_grant_not_held")
        _require(job["attempt"] - job.get("provider_suspensions", 0) < state["max_attempts"],
                 "provider_grant_not_held")
        _require(len(grants) < process.MAX_PROVIDER_GRANTS, "provider_grants_exhausted")
        before = process.allowance(job)
        record = dict(grant_id=grant_id, granted_unix=time.time(), request=request,
                      allowance_before=before, allowance_after=before + process.MAX_PROVIDER_SUSPENSIONS)
        job["provider_grants"] = [*grants, record]
        _event(state, "provider_allowance_extended", job_id=job["job_id"], grant_id=grant_id,
               suspensions=expected_suspensions, allowance=record["allowance_after"])
        _save(root, state)
        return process.grant_ack(job, record, replayed=False)


def _process_stoppable(job):
    return (job["status"] in ACTIVE | {"cancelling", "superseded", "invalid"}
            and job["attempts"][-1].get("stop_confirmed_unix") is None)


def _process_exit_replayed(root, state, job, supplied, parsed, ack):
    _require(parsed["observed_unix"] <= time.time(), "future_process_observation")
    if ack["result_admitted"]:
        _process_live(root, state, supplied)
        _require(not job.get("cancellation_pending") and job["status"] in {"returned", "completed"},
                 "process_inactive")
    return ack


def _process_exit_again(root, state, job, metadata, parsed, accept_result):
    """A lost terminal ACK: a new fresh observation of the same exit, never a new decision."""
    terminal = metadata["terminal"]
    _require(metadata["last_operation"] == "os_process_exit", "process_inactive")
    _require(parsed["observation"] == terminal["observation"]
             and accept_result == terminal["accept_result"], "process_terminal_recorded")
    process.check_boot(parsed, metadata["process"], _require)
    process.fresh(parsed, now=time.time(), since=metadata["last_observed_unix"], require=_require)
    _process_decision(root, state, job, parsed, metadata["last_observed_unix"], admitting=False)
    ack = process.ack(job, metadata, parsed["sequence"], result_admitted=terminal["result_admitted"])
    process.record(metadata, parsed, "os_process_exit", accept_result, ack)
    _save(root, state)
    return ack


def os_process_exit(queue: Path | str, *, job_id, lease_id, worker_id, session_sha256,
                    attempt, packet_sha256, receipt, accept_result=True):
    """Record an observed exit (or a successor's proof of absence) for the bound process.

    Only a clean exit with an empty group under a live, uncancelled, unsuperseded
    assignment and ``accept_result=True`` admits the result. Every other case is
    non-admitting stop bookkeeping through the shared failure disposition.
    """
    _require(type(accept_result) is bool, "invalid_process_terminal_mode")
    supplied = dict(job_id=job_id, lease_id=lease_id, worker_id=worker_id,
                    session_sha256=session_sha256, attempt=attempt, packet_sha256=packet_sha256)
    with _locked(queue) as root:
        state = _load(root)
        if accept_result:
            _authenticate_replay_binding(state["binding"])
        job = _process_job(root, state, supplied, allow_expired=True)
        parsed = process.parse_receipt(receipt, "terminal", _require)
        _require(parsed["observation"]["kind"] == "exited" or not accept_result,
                 "process_absence_not_admissible")
        _require("cause" not in parsed["observation"] or not accept_result, "process_cause_not_admissible")
        # A nonempty group has not stopped; it can neither admit nor release capacity.
        _require(parsed["observation"]["group_empty"] is True, "process_group_not_empty")
        metadata = process.binding(state, job, supplied, parsed, _require)
        ack = process.replay(metadata, parsed, "os_process_exit", accept_result, _require)
        if ack is not None:
            return _process_exit_replayed(root, state, job, supplied, parsed, ack)
        if metadata["terminal"] is not None:
            return _process_exit_again(root, state, job, metadata, parsed, accept_result)
        _require(_process_stoppable(job), "process_inactive")
        process.check_boot(parsed, metadata["process"], _require)
        process.fresh(parsed, now=time.time(), since=metadata["last_observed_unix"], require=_require)
        now = _process_decision(root, state, job, parsed, metadata["last_observed_unix"], admitting=False)
        admitted = _process_terminal_record(state, job, metadata, parsed, accept_result, now)
        ack = process.ack(job, metadata, parsed["sequence"], result_admitted=admitted)
        process.record(metadata, parsed, "os_process_exit", accept_result, ack)
        _save(root, state)
        return ack


def _process_completable(root, state, job, now, *, payload=_LEASE_FILE):
    """Whether canonical complete would currently accept this returned contribution."""
    if (job["status"] != "returned" or job.get("cancellation_pending") or state["status"] in TERMINAL
            or deadline_expired(state["binding"]["deadline_unix"], now=now)
            or now >= job["lease"]["deadline_unix"]):
        return False
    try:
        _envelope(root, state, job, payload=payload)
    except Exception:
        return False
    return True


def retire_os_process_result(queue: Path | str, *, job_id, lease_id, worker_id, session_sha256,
                             attempt, packet_sha256):
    """Fail an admitted exit whose complete refused; the admitted exit already proves the stop."""
    supplied = dict(job_id=job_id, lease_id=lease_id, worker_id=worker_id,
                    session_sha256=session_sha256, attempt=attempt, packet_sha256=packet_sha256)
    with _locked(queue) as root:
        state = _load(root)
        job = _process_job(root, state, supplied, allow_expired=True)
        metadata = process.bound(state, job, supplied, _require)
        if metadata["last_operation"] == "retire_os_process_result":
            return deepcopy(metadata["last_ack"])
        terminal = metadata["terminal"]
        _require(terminal is not None and terminal["result_admitted"] is True, "process_result_not_admitted")
        _require(job["status"] != "completed" and job["attempts"][-1]["outcome"] != "completed",
                 "process_result_completed")
        _require(_process_stoppable(job) and job["status"] != "leased" and job["status"] != "running",
                 "process_inactive")
        try:
            _authenticate_replay_binding(state["binding"])
            authenticated = True
        except JobProtocolError:
            authenticated = False
        now = time.time()
        if authenticated:
            # One read under the lock: the refusal, its feedback and its binding derive from these bytes.
            payload = _read_lease_response(root, job)
            _require(not _process_completable(root, state, job, now, payload=payload), "process_result_valid")
        # Missing authorization permits the owned stop, without deriving a retry or repair record.
        live = authenticated and job["status"] == "returned" and not job.get("cancellation_pending")
        if deadline_expired(state["binding"]["deadline_unix"], now=now):
            _invalidate(state, "expired")
        reason = "malformed_response" if live and now < job["lease"]["deadline_unix"] else "worker_cancelled"
        if reason == "malformed_response":
            # Delivered to the next attempt only through its hash-bound worker contract.
            job["attempts"][-1]["retry_feedback"] = _retry_feedback(root, state, job, payload=payload)
            refused = _refused_response(root, state, job, payload=payload)
            if refused is not None:  # the next claim rechecks these exact bytes before attaching them
                job["attempts"][-1]["refused_response"] = refused
        _record_failure(state, job, reason, terminal["observed_unix"])
        ack = process.ack(job, metadata, metadata["last_sequence"], result_admitted=False)
        ack["retired"] = True
        metadata.update(last_operation="retire_os_process_result", last_expected=None, last_ack=deepcopy(ack))
        _save(root, state)
        return ack


def invalidate(queue: Path | str, reason: str):
    with _locked(queue) as root:
        state = _load(root)
        _invalidate(state, reason)
        _save(root, state)
        return {"status": state["status"]}


def accept_manual_response(queue: Path | str, *, response_sha256: str):
    """Close an unused or terminal queue before accepting the manual route."""
    _require(type(response_sha256) is str and bool(_HASH.fullmatch(response_sha256)), "invalid_response_hash")
    with _locked(queue) as root:
        state = _load(root)
        _authenticate_replay_binding(state["binding"])
        if state.get("manual_response_sha256") is not None:
            # Recover publication of the already admitted exact response. This
            # never admits a new response or restarts a cancelled worker queue.
            _require(state["status"] == "invalid" and state["invalid_reason"] == "cancelled"
                     and state["manual_response_sha256"] == response_sha256
                     and not global_expired(state["binding"])
                     and not any(_pending_worker(job) for job in state["jobs"]), "manual_response_changed")
            return {"status": "manual_response_accepted"}
        _alive(state, root)
        if _expire_leases(state):
            _save(root, state)
        _require(not any(_pending_worker(job) for job in state["jobs"]),
                 "pending_worker_cancellation")
        _invalidate(state, "cancelled")
        state["manual_response_sha256"] = response_sha256
        _event(state, "manual_response_accepted", response_sha256=response_sha256)
        _save(root, state)
        return {"status": "manual_response_accepted"}


def _refresh_jobs_for_final_packet(root, state, packet, donors):
    """Authenticate early shards and supersede changed final family context."""
    owned = set()
    refresh = set()
    for job in state["jobs"]:
        if job["status"] == "superseded":
            continue
        old_bytes = _read(root / "packets" / (job["job_id"] + ".json"), MAX_JOB_BYTES)
        _require(_sha(old_bytes) == job["packet_sha256"], "packet_changed")
        old = decode(old_bytes)
        _require(not owned.intersection(job["donor_ids"]), "duplicate_donor")
        owned.update(job["donor_ids"])
        _require(all(donor["donor_id"] in donors and donor == donors[donor["donor_id"]]
                     for donor in old["donors"]), "source_changed")
        updated = subset_packet(packet, job["donor_ids"])
        if old != updated:
            refresh.update(job["donor_ids"])
            job["cancellation_pending"] = job["status"] in {"leased", "running", "cancelling"}
            job["status"] = "superseded"
            _event(state, "superseded", job_id=job["job_id"], reason="final_family_context")
    return owned, refresh


def _carried_entry(job):
    """The admission's canonical entry for one carried shard, rebuilt from its job record."""
    return dict({key: job["carried"][key] for key in _CARRIED_FIELDS}, donor_ids=job["donor_ids"],
                packet_sha256=job["packet_sha256"], response_sha256=job["response_sha256"])


def _carried_summary(binding, carried):
    """Origin provenance comes from the admitted binding, so it survives a replay that carried nothing."""
    return dict(origin_job_ids=[job["carried"]["origin_job_id"] for job in carried],
                origin_session_sha256=binding["replay_origin_session_sha256"],
                origin_job_label=binding["replay_origin_job_label"],
                prompt_sha256=binding["replay_origin_prompt_sha256"],
                code_sha256=binding["replay_origin_code_sha256"],
                compatibility=binding["replay_compatibility"])


def _carry_compatible(binding, entries):
    """Each carried shard names the admitted origin contract, and that contract is reusable here.

    The label is re-decided against the audited table: an entry keyed by the origin prompt AND origin
    code fingerprint, audited against exactly the prompt this queue itself binds.
    """
    from linkscope.pipeline import _vendor_classification_replay as admission

    label, origin_prompt = binding.get("replay_compatibility"), binding.get("replay_origin_prompt_sha256")
    origin_code = binding.get("replay_origin_code_sha256")
    if label is None:
        return not entries
    return (binding.get("replay_origin_schema_sha256") == binding["schema_sha256"]
            and admission.compatibility_admits(label, origin_prompt, origin_code, binding["prompt_sha256"])
            and all(type(entry) is dict and entry.get("compatibility") == label
                    and entry.get("prompt_sha256") == origin_prompt
                    and entry.get("schema_sha256") == binding["schema_sha256"]
                    and entry.get("code_sha256") == origin_code
                    and entry.get("origin_session_sha256") == binding.get("replay_origin_session_sha256")
                    for entry in entries))


def _carried_gate(state, carried):
    """Carried results enter only a replay-v2 queue, exactly as its admission listed them."""
    replay = REPLAY_CARRY_KEY in state["binding"]
    _require((carried is not None) == replay, "carried_not_admitted")
    if not replay:
        return
    _require(type(carried) is list and len(carried) <= MAX_JOBS and all(
        type(shard) is dict and type(shard.get("response_path")) is str for shard in carried), "carried_changed")
    entries = [{key: value for key, value in shard.items() if key != "response_path"} for shard in carried]
    _require(context.digest(entries) == state["binding"][REPLAY_CARRY_KEY], "carried_changed")
    _require(_carry_compatible(state["binding"], entries), "carried_incompatible")
    if state["final"] is not None:
        _require([_carried_entry(job) for job in state["jobs"] if "carried" in job] == entries, "carried_changed")


def _require_carried_set(state):
    """The queue's carried jobs are exactly its admitted set; a queue without the key carries none."""
    if REPLAY_CARRY_KEY not in state["binding"]:
        _require(not any("carried" in job for job in state["jobs"]), "carried_not_admitted")
        return
    try:
        entries = [_carried_entry(job) for job in state["jobs"] if "carried" in job]
    except (KeyError, TypeError):
        raise JobProtocolError("carried_changed") from None
    _require(context.digest(entries) == state["binding"][REPLAY_CARRY_KEY], "carried_changed")


def _carried_envelope(payload, shard):
    """The original, unmodified shard envelope of an earlier queue; never a new lease or attempt."""
    envelope = decode(payload)
    _require(type(envelope) is dict and set(envelope) == _SHARD_KEYS
             and envelope["contract"] == SHARD_CONTRACT, "invalid_carried_envelope")
    _require(envelope["session_sha256"] == shard["origin_session_sha256"]
             and envelope["job_id"] == shard["origin_job_id"] and type(envelope["attempt"]) is int
             and envelope["attempt"] == shard["origin_attempt"]
             and envelope["packet_sha256"] == shard["packet_sha256"], "stale_carried_response")
    results = envelope["results"]
    ids = [row.get("donor_id") for row in results if type(row) is dict] if type(results) is list else []
    _require(len(ids) == len(results) == len(shard["donor_ids"]) == len(set(ids))
             and set(ids) == set(shard["donor_ids"]), "shard_membership_mismatch")
    return envelope


def _add_carried(root, state, packet, identity, baseline, carried, owned):
    """Re-derive and re-validate each admitted shard; it never gets a lease, attempt or worker."""
    cohort = {donor["donor_id"] for donor in packet["donors"]}
    taken = set(owned)
    if carried:
        (root / CARRIED_NAME).mkdir(exist_ok=True)
    for shard in carried:
        ids = shard["donor_ids"]
        _require(type(ids) is list and bool(ids) and len(ids) == len(set(ids)) and set(ids) <= cohort
                 and not taken.intersection(ids), "carried_membership")
        taken.update(ids)
        shard_packet = subset_packet(packet, ids)
        packet_bytes = _bytes(shard_packet)
        _require(_sha(packet_bytes) == shard["packet_sha256"], "packet_changed")
        payload = _read(_path(shard["response_path"]), MAX_RESPONSE_BYTES)
        _require(_sha(payload) == shard["response_sha256"], "response_changed")
        _validate_results(_carried_envelope(payload, shard)["results"], shard_packet, identity, baseline)
        _require(len(state["jobs"]) < MAX_JOBS, "job_limit")
        job_id = "job-%04d" % (len(state["jobs"]) + 1)
        _new(root / "packets" / (job_id + ".json"), packet_bytes)
        _new(root / CARRIED_NAME / (job_id + ".json"), payload)
        now = time.time()
        rows = shard_packet["received_rows"]
        state["jobs"].append(dict(
            job_id=job_id, packet_sha256=shard["packet_sha256"], status="completed", attempt=0,
            donor_ids=list(ids), donor_count=len(ids), source_ready_unix=now, received_rows=rows,
            row_target=TARGET_JOB_ROWS, row_target_exception=("indivisible_donor" if rows > TARGET_JOB_ROWS else None),
            enqueue_unix=now, attempts=[], lease=None, response_sha256=shard["response_sha256"], validation_unix=now,
            carried=dict({key: shard[key] for key in _CARRIED_FIELDS}, response_sha256=shard["response_sha256"],
                         model_effort="not_recorded")))
        _event(state, "carried", job_id=job_id, origin_job_id=shard["origin_job_id"], donor_count=len(ids))
    return taken - set(owned)


def _carried(root, state, job, packet, identity, baseline):
    """Assembly's carried branch: the same membership and validation as a lease response."""
    _require(REPLAY_CARRY_KEY in state["binding"], "carried_not_admitted")
    _require(_carry_compatible(state["binding"], [_carried_entry(job)]), "carried_incompatible")
    shard_packet = subset_packet(packet, job["donor_ids"])
    packet_bytes = _read(root / "packets" / (job["job_id"] + ".json"), MAX_JOB_BYTES)
    _require(_sha(packet_bytes) == job["packet_sha256"] and packet_bytes == _bytes(shard_packet), "packet_changed")
    payload = _read(root / CARRIED_NAME / (job["job_id"] + ".json"), MAX_RESPONSE_BYTES)
    sha = _sha(payload)
    _require(sha == job["response_sha256"] == job["carried"]["response_sha256"], "response_changed")
    envelope = _carried_envelope(payload, _carried_entry(job))
    _validate_results(envelope["results"], shard_packet, identity, baseline)
    return envelope, sha


def freeze(queue: Path | str, packet, identity, receipts, baseline, *, carried=None):
    """Bind all early receipts and donor rows to the complete canonical prefix.

    ``carried`` (retained-run replay queues only) lists admitted earlier results;
    the remaining cohort is partitioned exactly as before.
    """
    with _locked(queue) as root:
        state = _load(root)
        _carried_gate(state, carried)
        _alive(state, root, allow_assembled=True)
        final = dict(identity=deepcopy(identity), packet_sha256=_sha(_bytes(packet)),
                     baseline_sha256=_sha(_bytes(baseline)))
        _require(state["status"] != "assembled" or state["final"] is not None, "incomplete_prefix")
        if state["final"] is not None:
            # Recovery after assembly but before canonical handoff publication
            # must be source-free and idempotent, with the complete same basis.
            try:
                sources = _checked_sources(packet, receipts, state["binding"])
                binding = state["binding"]
                _require(state["status"] in {"frozen", "assembled"}
                         and state["final"] == final and sources == state["sources"], "frozen_basis_changed")
                _require(identity["run_id"] == binding["collection_run_id"] and all(
                    identity[key] == value for key, value in binding.items() if key in identity), "binding_changed")
                _require(identity["packet_sha256"] == final["packet_sha256"]
                         and _read(root / "final-packet.json", MAX_PACKET_BYTES) == _bytes(packet)
                         and _read(root / "baseline.json", MAX_STATE_BYTES) == _bytes(baseline)
                         and _read(root / "identity.json", MAX_STATE_BYTES) == _bytes(identity), "frozen_basis_changed")
                if state["status"] == "assembled":
                    _require(_sha(_read(root / "response.json", MAX_RESPONSE_BYTES)) == state["assembled_sha256"],
                             "response_changed")
            except Exception:
                _invalidate(state, "source_changed")
                _save(root, state)
                raise
            return _public(state, root)
        try:
            sources = _checked_sources(packet, receipts, state["binding"])
            binding = state["binding"]
            _require(identity["run_id"] == binding["collection_run_id"] and all(
                identity[key] == value for key, value in binding.items() if key in identity), "binding_changed")
            _require(identity["packet_sha256"] == final["packet_sha256"], "packet_changed")
            _require(all(sources.get(subject) == sha for subject, sha in state["sources"].items()), "source_changed")
            donors = {donor["donor_id"]: donor for donor in packet["donors"]}
            owned, refresh = _refresh_jobs_for_final_packet(root, state, packet, donors)
            state["sources"] = sources
            _new(root / "final-packet.json", _bytes(packet))
            _new(root / "baseline.json", _bytes(baseline))
            _new(root / "identity.json", _bytes(identity))
            state["final"] = final
            owned |= _add_carried(root, state, packet, identity, baseline, carried or [], owned)
            remaining = (set(donors) - owned) | refresh
            _add_jobs(root, state, subset_packet(packet, remaining), time.time())
            state["status"] = "frozen"
            _event(state, "frozen", donors=len(donors), refreshed_donors=len(refresh))
            _save(root, state)
        except Exception:
            _invalidate(state, "source_changed")
            _save(root, state)
            raise
        return _public(state, root)


def assemble(queue: Path | str):
    """Produce one complete canonical response; never mutate pipeline outputs."""
    with _locked(queue) as root:
        state = _load(root)
        _alive(state, root, allow_assembled=True)
        _require_carried_set(state)  # also on the already-assembled path
        _require(not any(job.get("cancellation_pending") or (
            job["status"] == "superseded" and job["attempts"]
            and job["attempts"][-1]["host_turn_start_unix"] is not None
            and job["attempts"][-1]["host_turn_end_unix"] is None)
            for job in state["jobs"]), "pending_worker_cancellation")
        if state["status"] == "assembled":
            payload = _read(root / "response.json", MAX_RESPONSE_BYTES)
            _require(_sha(payload) == state["assembled_sha256"], "response_changed")
            return decode(payload)
        _require(state["status"] == "frozen" and state["final"] is not None, "incomplete_prefix")
        jobs = [job for job in state["jobs"] if job["status"] != "superseded"]
        _require(all(job["status"] == "completed" for job in jobs), "incomplete_shards")
        packet_bytes = _read(root / "final-packet.json", MAX_PACKET_BYTES)
        baseline_bytes = _read(root / "baseline.json", MAX_STATE_BYTES)
        _require(_sha(packet_bytes) == state["final"]["packet_sha256"]
                 and _sha(baseline_bytes) == state["final"]["baseline_sha256"], "frozen_basis_changed")
        packet, baseline = decode(packet_bytes), decode(baseline_bytes)
        identity = _json(root / "identity.json")
        _require(identity == state["final"]["identity"], "binding_changed")
        results = {}
        started_at = time.time()
        for job in jobs:
            envelope, sha = (_carried(root, state, job, packet, identity, baseline) if "carried" in job
                             else _envelope(root, state, job))
            _require(sha == job["response_sha256"], "response_changed")
            for item in envelope["results"]:
                _require(item["donor_id"] not in results, "duplicate_donor")
                results[item["donor_id"]] = item
        _require(set(results) == {row["donor_id"] for row in packet["donors"]}, "incomplete_donors")
        ordered = [results[row["donor_id"]] for row in packet["donors"]]
        _validate_results(ordered, packet, identity, baseline)
        complete_response = _canonical(ordered, packet, identity)
        payload = _bytes(complete_response)
        _require(len(payload) <= MAX_RESPONSE_BYTES, "response_limit")
        _new(root / "response.json", payload)
        state["status"] = "assembled"
        state["assembled_sha256"] = _sha(payload)
        _peak_intervals(state)
        _event(state, "assembled", assembly_started_unix=started_at, donors=len(ordered))
        _save(root, state)
        return complete_response


def metric(queue: Path | str, *, phase: str, at_unix=None):
    _require(phase in {"apply_started", "apply_ended", "narrative_ready", "narrative_started",
                       "narrative_ended", "report_finished"}, "invalid_metric")
    with _locked(queue) as root:
        state = _load(root)
        _authenticate_replay_binding(state["binding"])
        _require(state["status"] == "assembled", "incomplete_classification")
        _event(state, phase, at=_timestamp(state, at_unix))
        _save(root, state)
        return {"status": "recorded"}
