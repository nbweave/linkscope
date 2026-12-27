"""Bounded native host receipt projections; no tools, models or transport.

The trusted coordinator supplies actual host tool receipts. These validators
authenticate their protocol correlation, not the invocation of the host tool.
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import math
import re


RECEIPT_CONTRACT = {"id": "vendor-native-task-receipt", "version": 1}
BINDING_CONTRACT = {"id": "vendor-native-task-binding", "version": 1}
PROOF_KIND = "native_task_once"
ADAPTER_PREFIX = "native-task-once-v1:"
MAX_RECEIPT_BYTES = 64 * 1024
MAX_OBSERVATION_AGE_SECONDS = 10
MAX_SEQUENCE = 2 ** 53 - 1
_SAFE = re.compile(r"[A-Za-z0-9_.:-]{1,96}\Z")
_NAME = re.compile(r"/root/(?:[a-z0-9_]+/)*[a-z0-9_]+\Z")
_FIELDS = {"contract", "coordinator_epoch", "sequence", "query_started_unix", "observed_unix", "tool", "result"}
IDENTITY_FIELDS = {"job_id", "lease_id", "worker_id", "session_sha256", "attempt", "packet_sha256"}


def finite_number(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def epoch(state, require):
    adapter = (state.get("capability") or {}).get("adapter_id")
    require(type(adapter) is str and adapter.startswith(ADAPTER_PREFIX), "native_adapter_required")
    value = adapter[len(ADAPTER_PREFIX):]
    require(bool(_SAFE.fullmatch(value)), "invalid_native_epoch")
    return value


def enabled(state):
    adapter = (state.get("capability") or {}).get("adapter_id")
    return type(adapter) is str and adapter.startswith(ADAPTER_PREFIX)


def alias_used(state, alias):
    return any("native_coordinator_epoch" in attempt and attempt["worker_id"] == alias
               for job in state["jobs"] for attempt in job["attempts"])


def identity(state, job, supplied, require):
    require(type(supplied["attempt"]) is int and supplied["attempt"] == job["attempt"], "stale_native_assignment")
    require(supplied["session_sha256"] == state["session_sha256"]
            and supplied["packet_sha256"] == job["packet_sha256"], "stale_native_assignment")
    require(job["attempts"][-1].get("native_coordinator_epoch") == epoch(state, require),
            "native_orphan_unconfirmed")


def _contract(value, expected, require):
    require(type(value) is dict and value == expected and type(value.get("version")) is int,
            "invalid_native_receipt")


def _result(receipt, kind, require):
    result = receipt["result"]
    require(type(result) is dict, "invalid_native_receipt")
    if kind == "creation":
        require(receipt["tool"] == "collaboration.spawn_agent" and set(result) == {"agent_name"},
                "invalid_native_receipt")
        return result["agent_name"]
    require(receipt["tool"] == "collaboration.list_agents" and set(result) == {"agents"}
            and type(result["agents"]) is list and len(result["agents"]) == 1, "invalid_native_receipt")
    row = result["agents"][0]
    require(type(row) is dict and set(row) == {"agent_name", "agent_status"}, "invalid_native_receipt")
    status = row["agent_status"]
    if kind == "running":
        require(type(status) is str and status == "running", "invalid_native_status")
    else:
        # The host-owned branch is proof; the answer body is never interpreted.
        require(type(status) is dict and set(status) == {"completed"}
                and (status["completed"] is None or type(status["completed"]) is str), "invalid_native_status")
    return row["agent_name"]


def parse_receipt(receipt, kind, require):
    require(type(receipt) is dict and set(receipt) == _FIELDS, "invalid_native_receipt")
    _contract(receipt["contract"], RECEIPT_CONTRACT, require)
    require(type(receipt["coordinator_epoch"]) is str
            and bool(_SAFE.fullmatch(receipt["coordinator_epoch"])), "invalid_native_epoch")
    require(type(receipt["sequence"]) is int and 1 <= receipt["sequence"] <= MAX_SEQUENCE,
            "invalid_native_sequence")
    require(finite_number(receipt["query_started_unix"]) and finite_number(receipt["observed_unix"])
            and receipt["query_started_unix"] <= receipt["observed_unix"], "invalid_native_timestamp")
    name = _result(receipt, kind, require)
    require(type(name) is str and len(name) <= 256 and bool(_NAME.fullmatch(name)), "invalid_native_name")
    payload = json.dumps(receipt, sort_keys=True, ensure_ascii=True, separators=(",", ":"),
                         allow_nan=False).encode("utf-8")
    require(len(payload) <= MAX_RECEIPT_BYTES, "native_receipt_limit")
    return dict(agent_name=name, coordinator_epoch=receipt["coordinator_epoch"],
                sequence=receipt["sequence"], query_started_unix=receipt["query_started_unix"],
                observed_unix=receipt["observed_unix"], sha256=hashlib.sha256(payload).hexdigest())


def fresh(parsed, *, now, since, require):
    require(finite_number(now) and since <= parsed["query_started_unix"]
            <= parsed["observed_unix"] <= now
            and now - parsed["observed_unix"] <= MAX_OBSERVATION_AGE_SECONDS, "stale_native_observation")


def binding(state, job, supplied, parsed, require):
    metadata = job["attempts"][-1].get("native_task")
    require(type(metadata) is dict, "native_binding_required")
    _contract(metadata.get("contract"), BINDING_CONTRACT, require)
    require(metadata.get("proof_kind") == PROOF_KIND and metadata.get("identity") == supplied
            and metadata.get("agent_name") == parsed["agent_name"]
            and metadata.get("coordinator_epoch") == parsed["coordinator_epoch"] == epoch(state, require),
            "native_binding_changed")
    return metadata


def replay(metadata, parsed, operation, expected, require):
    if parsed["sequence"] != metadata["last_sequence"]:
        require(parsed["sequence"] == metadata["last_sequence"] + 1, "stale_native_sequence")
        return None
    require(metadata["last_receipt_sha256"] == parsed["sha256"]
            and metadata["last_operation"] == operation and metadata["last_expected"] == expected,
            "native_receipt_changed")
    return deepcopy(metadata["last_ack"])


def record(metadata, parsed, operation, expected, ack):
    metadata.update(last_sequence=parsed["sequence"], last_observed_unix=parsed["observed_unix"],
                    last_receipt_sha256=parsed["sha256"], last_operation=operation,
                    last_expected=expected, last_ack=deepcopy(ack))


def new_binding(supplied, parsed, initial_deadline):
    return dict(contract=deepcopy(BINDING_CONTRACT), proof_kind=PROOF_KIND, identity=deepcopy(supplied),
                agent_name=parsed["agent_name"], coordinator_epoch=parsed["coordinator_epoch"],
                creation_observed_unix=parsed["observed_unix"], initial_deadline_unix=initial_deadline,
                renewal_count=0, terminal=None)


def name_used(state, name):
    return any(attempt.get("native_task", {}).get("agent_name") == name
               for job in state["jobs"] for attempt in job["attempts"])


def ack(job, parsed, *, result_admitted=None):
    result = dict(status=job["status"], job_id=job["job_id"], lease_id=job["lease"]["lease_id"],
                  deadline_unix=job["lease"]["deadline_unix"], sequence=parsed["sequence"],
                  proof_kind=PROOF_KIND, agent_name=parsed["agent_name"])
    if result_admitted is not None:
        result["result_admitted"] = result_admitted
    return result
