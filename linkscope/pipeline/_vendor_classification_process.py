"""Bounded coordinator-owned OS process receipts; no spawn, signal, wait or model.

The trusted local coordinator is the real parent of every worker process and
supplies these receipts. These validators check shape, process identity,
freshness, order and durable ownership; they cannot prove that the coordinator
actually observed the process.
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
import re

from linkscope.pipeline._vendor_classification_native import finite_number

RECEIPT_CONTRACT = {"id": "vendor-process-receipt", "version": 1}
BINDING_CONTRACT = {"id": "vendor-process-binding", "version": 1}
PROOF_KIND = "os_process_once"
ADAPTER_PREFIX = "os-process-once-v1:"
CONCURRENCY_BASIS = "observed_os_process_alive_to_exit_intervals"
TOPOLOGY = "coordinator_owned_os_processes"
LABEL_PREFIX = "os-process:"
MAX_RECEIPT_BYTES = 64 * 1024
MAX_OBSERVATION_AGE_SECONDS = 10
MAX_SEQUENCE = 2 ** 53 - 1
MAX_CAP_SECONDS = 3600
MAX_PID = 2 ** 31 - 1
MAX_START_TICKS = 2 ** 53 - 1
MAX_EXIT_CODE = 255
MAX_SIGNAL = 255
# A coordinator-attested stop because the model provider refused service (quota, rate limit,
# authentication) before any admitted output. It never admits a result and never spends a
# classification attempt or invalidates the queue. After MAX_PROVIDER_SUSPENSIONS refusals the
# job is held: no longer offered to claims (it stays queued; queue and evidence are retained),
# so provider work stops until an administrator grants one audited allowance extension of
# MAX_PROVIDER_SUSPENSIONS more (at most MAX_PROVIDER_GRANTS per job; nothing is reset).
PROVIDER_CAUSE = "provider_unavailable"
MAX_PROVIDER_SUSPENSIONS = 10
MAX_PROVIDER_GRANTS = 3
BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"
_SAFE = re.compile(r"[A-Za-z0-9_.:-]{1,96}\Z")
_BOOT = re.compile(r"[0-9a-f]{32}\Z")
_GRANT = re.compile(r"[0-9a-f]{32}\Z")
_FIELDS = {"contract", "coordinator_epoch", "sequence", "query_started_unix", "observed_unix",
           "process", "observation"}
_KINDS = {"created": {"created"}, "alive": {"alive"}, "terminal": {"exited", "absent"}}
_ABSENT_REASONS = {"boot_changed", "identity_gone"}


def linux_boot_id(os_name=None, path=BOOT_ID_PATH):
    """Return this boot's 32-hex id on Linux, or None where the route is unsupported."""
    if (os.name if os_name is None else os_name) != "posix":
        return None
    try:
        with open(path, "rb") as handle:
            raw = handle.read(128)
        value = raw.decode("ascii").strip().replace("-", "")
    except (OSError, UnicodeDecodeError):
        return None
    return value if _BOOT.fullmatch(value) else None


# Injectable platform seam; callers resolve it at call time so tests can replace it.
boot_probe = linux_boot_id


def epoch(state, require):
    adapter = (state.get("capability") or {}).get("adapter_id")
    require(type(adapter) is str and adapter.startswith(ADAPTER_PREFIX), "process_adapter_required")
    value = adapter[len(ADAPTER_PREFIX):]
    require(bool(_SAFE.fullmatch(value)), "invalid_process_epoch")
    return value


def enabled(state):
    adapter = (state.get("capability") or {}).get("adapter_id")
    return type(adapter) is str and adapter.startswith(ADAPTER_PREFIX)


def declare(adapter_id, require):
    """Capability gate for this prefix only: a safe epoch on a Linux host with a boot id."""
    require(bool(_SAFE.fullmatch(adapter_id[len(ADAPTER_PREFIX):])), "invalid_process_epoch")
    require(boot_probe() is not None, "unsupported_platform")


def record_topology(metrics):
    metrics["concurrency_basis"] = CONCURRENCY_BASIS
    metrics["topology"] = TOPOLOGY


def alias_used(state, alias):
    return any("process_coordinator_epoch" in attempt and attempt["worker_id"] == alias
               for job in state["jobs"] for attempt in job["attempts"])


def identity(state, job, supplied, require):
    require(type(supplied["attempt"]) is int and supplied["attempt"] == job["attempt"],
            "stale_process_assignment")
    require(supplied["session_sha256"] == state["session_sha256"]
            and supplied["packet_sha256"] == job["packet_sha256"], "stale_process_assignment")
    require(job["attempts"][-1].get("process_coordinator_epoch") == epoch(state, require),
            "process_orphan_unconfirmed")


def valid_cap(value, lease_seconds):
    return type(value) is int and lease_seconds <= value <= MAX_CAP_SECONDS


def _bounded_int(value, low, high):
    return type(value) is int and low <= value <= high


def _process(value, require):
    require(type(value) is dict and set(value) == {"boot_id", "pid", "start_ticks"},
            "invalid_process_receipt")
    require(type(value["boot_id"]) is str and bool(_BOOT.fullmatch(value["boot_id"]))
            and _bounded_int(value["pid"], 1, MAX_PID)
            and _bounded_int(value["start_ticks"], 0, MAX_START_TICKS), "invalid_process_identity")
    return dict(boot_id=value["boot_id"], pid=value["pid"], start_ticks=value["start_ticks"])


def _exited(value):
    code, signal = value["exit_code"], value["signal"]
    keys = {"kind", "exit_code", "signal", "group_empty"}
    if "cause" in value and value["cause"] != PROVIDER_CAUSE:
        return False
    return (set(value) in (keys, keys | {"cause"})
            and (code is None or _bounded_int(code, 0, MAX_EXIT_CODE))
            and (signal is None or _bounded_int(signal, 1, MAX_SIGNAL))
            and (code is None) != (signal is None) and type(value["group_empty"]) is bool)


def _shape_valid(value):
    kind = value["kind"]
    if kind == "created":
        return set(value) == {"kind", "gated"} and value["gated"] is True
    if kind == "alive":
        return set(value) == {"kind"}
    if kind == "exited":
        return set(value) >= {"exit_code", "signal"} and _exited(value)
    return (set(value) == {"kind", "reason", "group_empty"} and type(value["reason"]) is str
            and value["reason"] in _ABSENT_REASONS and value["group_empty"] is True)


def _observation(value, kind, require):
    require(type(value) is dict and type(value.get("kind")) is str
            and value["kind"] in _KINDS[kind], "invalid_process_observation")
    require(_shape_valid(value), "invalid_process_observation")
    return deepcopy(value)


def parse_receipt(receipt, kind, require):
    require(type(receipt) is dict and set(receipt) == _FIELDS, "invalid_process_receipt")
    contract = receipt["contract"]
    require(type(contract) is dict and contract == RECEIPT_CONTRACT
            and type(contract.get("version")) is int, "invalid_process_receipt")
    require(type(receipt["coordinator_epoch"]) is str
            and bool(_SAFE.fullmatch(receipt["coordinator_epoch"])), "invalid_process_epoch")
    require(_bounded_int(receipt["sequence"], 1, MAX_SEQUENCE), "invalid_process_sequence")
    require(finite_number(receipt["query_started_unix"]) and finite_number(receipt["observed_unix"])
            and receipt["query_started_unix"] <= receipt["observed_unix"], "invalid_process_timestamp")
    process = _process(receipt["process"], require)
    observation = _observation(receipt["observation"], kind, require)
    payload = json.dumps(receipt, sort_keys=True, ensure_ascii=True, separators=(",", ":"),
                         allow_nan=False).encode("utf-8")
    require(len(payload) <= MAX_RECEIPT_BYTES, "process_receipt_limit")
    return dict(coordinator_epoch=receipt["coordinator_epoch"], sequence=receipt["sequence"],
                query_started_unix=receipt["query_started_unix"], observed_unix=receipt["observed_unix"],
                process=process, observation=observation, sha256=hashlib.sha256(payload).hexdigest())


def check_boot(parsed, bound, require):
    """Corroborate the receipt's boot with this host; never a substitute for the receipt."""
    current = boot_probe()
    require(current is not None, "unsupported_platform")
    observation = parsed["observation"]
    if observation["kind"] != "absent":
        require(parsed["process"]["boot_id"] == current, "process_boot_mismatch")
    elif observation["reason"] == "boot_changed":
        require(bound["boot_id"] != current, "process_boot_unchanged")
    else:
        require(bound["boot_id"] == current, "process_boot_mismatch")


def fresh(parsed, *, now, since, require):
    require(finite_number(now) and since <= parsed["query_started_unix"]
            <= parsed["observed_unix"] <= now
            and now - parsed["observed_unix"] <= MAX_OBSERVATION_AGE_SECONDS,
            "stale_process_observation")


def bound(state, job, supplied, require):
    metadata = job["attempts"][-1].get("os_process")
    require(type(metadata) is dict, "process_binding_required")
    contract = metadata.get("contract")
    require(type(contract) is dict and contract == BINDING_CONTRACT, "process_binding_changed")
    require(metadata.get("proof_kind") == PROOF_KIND and metadata.get("identity") == supplied
            and metadata.get("epoch") == epoch(state, require), "process_binding_changed")
    return metadata


def binding(state, job, supplied, parsed, require):
    metadata = bound(state, job, supplied, require)
    require(metadata.get("process") == parsed["process"]
            and metadata["epoch"] == parsed["coordinator_epoch"], "process_binding_changed")
    return metadata


def replay(metadata, parsed, operation, expected, require):
    if parsed["sequence"] != metadata["last_sequence"]:
        require(parsed["sequence"] == metadata["last_sequence"] + 1, "stale_process_sequence")
        return None
    require(metadata["last_receipt_sha256"] == parsed["sha256"]
            and metadata["last_operation"] == operation and metadata["last_expected"] == expected,
            "process_receipt_changed")
    return deepcopy(metadata["last_ack"])


def record(metadata, parsed, operation, expected, ack):
    metadata.update(last_sequence=parsed["sequence"], last_observed_unix=parsed["observed_unix"],
                    last_receipt_sha256=parsed["sha256"], last_operation=operation,
                    last_expected=expected, last_ack=deepcopy(ack))


def new_binding(supplied, parsed, *, claim_unix, cap_seconds):
    return dict(contract=deepcopy(BINDING_CONTRACT), proof_kind=PROOF_KIND, identity=deepcopy(supplied),
                epoch=parsed["coordinator_epoch"], process=deepcopy(parsed["process"]),
                creation_observed_unix=parsed["observed_unix"], attempt_cap_seconds=cap_seconds,
                cap_unix=claim_unix + cap_seconds, renewal_count=0, terminal=None)


def used(state, process):
    return any(attempt.get("os_process", {}).get("process") == process
               for job in state["jobs"] for attempt in job["attempts"])


def label(process):
    return "%s%s:%d:%d" % (LABEL_PREFIX, process["boot_id"][:8], process["pid"], process["start_ticks"])


def next_deadline(current, observed, period, cap_unix, global_deadline):
    """Dnext = min(max(D, observed + L), cap, global): never cumulative, never past the cap."""
    result = min(max(current, observed + period), cap_unix)
    return result if global_deadline is None else min(result, global_deadline)


def admissible(observation, accept_result):
    return (accept_result is True and observation["kind"] == "exited" and observation["exit_code"] == 0
            and observation["signal"] is None and observation["group_empty"] is True)


def provider_suspension(observation, accept_result, job, now):
    """Whether this non-admitting exit suspends the attempt instead of counting it.

    Cancellation, lease or global expiry, supersession and invalidation keep priority:
    only a stop from an active, uncancelled assignment inside its lease can be one.
    """
    return (observation.get("cause") == PROVIDER_CAUSE and accept_result is False
            and job["status"] in {"leased", "running"} and not job.get("cancellation_pending")
            and now < job["lease"]["deadline_unix"])


def allowance(job):
    """Provider suspensions a job may take before it is held: the bound plus audited grants."""
    return MAX_PROVIDER_SUSPENSIONS * (1 + len(job.get("provider_grants", ())))


def held(state, job):
    return enabled(state) and job.get("provider_suspensions", 0) >= allowance(job)


def claimable(state, job):
    """A queued job that may be offered; provider-suspended jobs at their allowance are held."""
    return not held(state, job)


def grant_request(expected_attempt, expected_suspensions, expected_grants, grant_id, require):
    """The exact expected durable state an allowance extension is bound to."""
    require(type(grant_id) is str and bool(_GRANT.fullmatch(grant_id)), "invalid_provider_grant")
    require(all(type(value) is int and 0 <= value <= MAX_SEQUENCE
                for value in (expected_attempt, expected_suspensions, expected_grants)), "invalid_provider_grant")
    return dict(attempt=expected_attempt, suspensions=expected_suspensions, grants=expected_grants)


def grant_ack(job, record, *, replayed):
    return dict(job_id=job["job_id"], grant_id=record["grant_id"], status=job["status"],
                provider_suspensions=job.get("provider_suspensions", 0),
                allowance_after=record["allowance_after"], grants=len(job.get("provider_grants", ())),
                replayed=replayed)


def failure_reason(observation, accept_result):
    if accept_result and observation["kind"] == "exited" and observation["exit_code"] != 0:
        return "worker_failed"
    return "worker_cancelled"


def ack(job, metadata, sequence, *, result_admitted=None):
    result = dict(status=job["status"], job_id=job["job_id"], lease_id=job["lease"]["lease_id"],
                  deadline_unix=job["lease"]["deadline_unix"], cap_unix=metadata["cap_unix"],
                  sequence=sequence, proof_kind=PROOF_KIND, process=deepcopy(metadata["process"]))
    if result_admitted is not None:
        result["result_admitted"] = result_admitted
    return result
