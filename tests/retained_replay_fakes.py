"""Synthetic failed HOST service runs for retained-replay tests.

Every value is synthetic and nonsecret. A run is collected once through the real
offline pipeline with fake transports (tests.test_vendor_context_collection),
frozen by the canonical prepare_handoff, then driven through the legacy queue
protocol (native-host adapter, so every attempt records its derived worker
contract) to the failure shape this feature replays: some shards completed and
validated after freeze, one shard refused twice (queue invalid, worker_failed),
some cancelled without a response and the rest never claimed.

By default the origin queue is bound as the audited original: the 1de3ff6
canonical prompt (read from git history) and that commit's classification code
fingerprint, so the committed compatibility table applies unchanged. ``origin=
"current"`` binds the current prompt and runtime code instead (not audited).
"""

from __future__ import annotations

import functools
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any

import pytest

from linkscope.launch.spec import fingerprint
from linkscope.pipeline import donor_reads as _donor_reads  # noqa: F401  (imports ssl before sockets are blocked)
from linkscope.pipeline import _vendor_classification_jobs as jobs
from linkscope.pipeline import _vendor_classification_policy as policy
from linkscope.pipeline import _vendor_classification_replay as replay
from linkscope.pipeline import vendor_classification as vendor
from tests import test_vendor_context_collection as collection
from tests.offline_ahrefs import block_sockets

QUEUE = Path("pipeline") / jobs.QUEUE_NAME
FREE_PLATFORM_HOST = "alpha-synthetic.blogspot.com"
HISTORICAL_POLICY_SHA256 = "694badb0f381a1729b7793ec9542b01a206c3fa8cb5de8857978ca654d8309c1"
ADAPTER = "native-host"
_REPO = Path(__file__).resolve().parents[1]


def historical_policy(patch) -> None:
    """Pin a synthetic historical policy for offline replay tests."""
    descriptor = dict(policy.descriptor(), sha256=HISTORICAL_POLICY_SHA256)
    context_types, sha256 = policy._retained_policy_parameters(descriptor)
    snapshot = dict(deepcopy(policy.POLICY), context_types=list(context_types))
    assert policy._digest(snapshot) == sha256
    patch.setattr(policy, "POLICY", snapshot)
    patch.setattr(policy, "POLICY_SHA256", sha256)
    patch.setattr(policy, "_CONTEXT_TYPES", context_types)


def read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def sha(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _with_free_platform(original):
    def rows(subject):
        answer = original(subject)
        if subject == collection.CLIENT:
            row = dict(answer[0])
            # A free-platform tenant: the canonical donor is the full subdomain, not the platform root.
            row.update(url_from="https://%s/landing" % FREE_PLATFORM_HOST, root_name_source="blogspot.com")
            answer.append(row)
        return answer
    return rows


def _bind_audited_origin(patch, directory: Path) -> None:
    """Bind the origin to the audited 1de3ff6 prompt, code and policy694."""
    historical_policy(patch)
    prompt = directory / ("prompt-%s.xml" % AUDITED_COMMIT)
    prompt.write_bytes(audited_prompt())
    patch.setattr(vendor, "_PROMPT", prompt)
    patch.setattr(vendor, "_code_sha256", lambda: AUDITED_CODE)
    patch.setattr(jobs, "create", functools.partial(jobs.create, prompt_path=prompt))


def collect_prefix(run: Path, *, reads: bool = True, free_platform: bool = False, origin: str = "audited") -> Path:
    """Run the real offline HOST prefix and the canonical queue freeze in ``run/pipeline``."""
    assert origin in {"audited", "current"}
    pipeline = run / "pipeline"
    run.mkdir(parents=True)
    with pytest.MonkeyPatch.context() as patch, block_sockets():
        if origin == "audited":
            _bind_audited_origin(patch, run.parent)
        if free_platform:
            patch.setattr(collection, "vendor_rows", _with_free_platform(collection.vendor_rows))
        collection.prefix(pipeline, patch, reads=reads)
        handoff = pipeline / vendor.HANDOFF_NAME
        vendor.prepare_handoff(pipeline, handoff)
    write_run_records(run)
    return pipeline


def write_run_records(run: Path) -> None:
    """The run-level records the launcher writes after a fresh classification prefix."""
    pipeline = run / "pipeline"
    state = {"version": 1, "launch_sha256": "0" * 64, "competitors": list(collection.RIVALS),
             "clock_sha256": fingerprint(read(pipeline / "run-start.json")),
             "identity_sha256": fingerprint(read(pipeline / jobs.QUEUE_NAME / "identity.json")),
             "prefix_sha256": sha((pipeline / "classification-prefix.json").read_bytes())}
    write(run / "classification-state.json", state)
    write(run / "classification-prefix-result.json", {
        "status": "AWAITING_CLASSIFICATION_RESPONSE", "classification_state_sha256": fingerprint(state)})


def results_for(shard: dict[str, Any]) -> list[dict[str, Any]]:
    answer = []
    for donor in shard["donors"]:
        row = donor["rows"][0]
        if donor["donor_domain"].startswith("story-"):
            item = dict(category="articles", confidence="medium",
                        evidence_refs=[dict(row_id=row["row_id"], field="url_from", value=row["fields"]["url_from"])])
        else:
            item = dict(category="other", confidence="low", evidence_refs=[])
        answer.append(dict(item, donor_id=donor["donor_id"], network_refs=[],
                           reason="Synthetic retained-data assessment."))
    return answer


def _respond(queue: Path, claim: dict[str, Any], results: list[dict[str, Any]]) -> dict[str, str]:
    write(Path(claim["response_path"]), dict(
        contract=jobs.SHARD_CONTRACT, results=results,
        **{key: claim[key] for key in ("session_sha256", "job_id", "lease_id", "attempt", "packet_sha256")}))
    lease = dict(job_id=claim["job_id"], lease_id=claim["lease_id"], worker_id=claim["worker"])
    jobs.started(queue, **lease, observation_kind="host_turn_started")
    jobs.ended(queue, **lease, observation_kind="host_turn_ended")
    return lease


def _claim(queue: Path, worker: str) -> dict[str, Any]:
    claim = jobs.claim(queue, worker_id=worker)
    assert claim is not None
    return dict(claim, worker=worker)


def drive_failed_queue(pipeline: Path, *, completed: int = 3, cancelled: int = 2) -> dict[str, list[str]]:
    """complete -> one shard refused twice (queue invalid) -> leased shards cancelled -> rest never claimed."""
    queue = pipeline / jobs.QUEUE_NAME
    jobs.capability(queue, adapter_id=ADAPTER, model_subagents=True, capacity=10, available_workers=10)
    plan: dict[str, list[str]] = {"completed": [], "failed": [], "cancelled": [], "unclaimed": []}
    for index in range(completed):
        claim = _claim(queue, "synthetic-c%d" % index)
        jobs.complete(queue, **_respond(queue, claim, results_for(read(Path(claim["packet_path"])))))
        plan["completed"].append(claim["job_id"])
    first = _claim(queue, "synthetic-f1")
    held = [_claim(queue, "synthetic-x%d" % index) for index in range(cancelled)]
    jobs.fail(queue, **_respond(queue, first, []), reason="malformed_response")
    second = _claim(queue, "synthetic-f2")
    assert second["job_id"] == first["job_id"]
    jobs.fail(queue, **_respond(queue, second, []), reason="malformed_response")
    plan["failed"].append(first["job_id"])
    for claim in held:
        jobs.fail(queue, job_id=claim["job_id"], lease_id=claim["lease_id"], worker_id=claim["worker"],
                  reason="worker_cancelled", stopped=True)
        plan["cancelled"].append(claim["job_id"])
    state = read(queue / "state.json")
    assert state["status"] == "invalid" and state["invalid_reason"] == "worker_failed"
    plan["unclaimed"] = [job["job_id"] for job in state["jobs"] if not job["attempts"]]
    return plan


# ---- the service's own completion routes (coordinator receipts, synthetic and offline) ----------

def _route_args(claim: dict[str, Any]) -> dict[str, Any]:
    keys = ("job_id", "lease_id", "session_sha256", "attempt", "packet_sha256")
    return dict({key: claim[key] for key in keys}, worker_id=claim["worker"])


def _legacy(claim: dict[str, Any]) -> dict[str, str]:
    return dict(job_id=claim["job_id"], lease_id=claim["lease_id"], worker_id=claim["worker"])


def _write_response(claim: dict[str, Any], results: list[dict[str, Any]]) -> None:
    jobs._new(Path(claim["response_path"]), jobs._bytes(dict(
        contract=jobs.SHARD_CONTRACT, results=results,
        **{key: claim[key] for key in ("session_sha256", "job_id", "lease_id", "attempt", "packet_sha256")})))


def _now():
    from types import SimpleNamespace
    import time

    return SimpleNamespace(now=time.time())


def _os_receipt(sequence: int, observation: dict[str, Any], pid: int) -> dict[str, Any]:
    from tests import test_os_process_classification_route as route

    return route.os_receipt(_now(), observation, sequence=sequence, process=route.proc(pid=pid, ticks=pid))


def _os_lease_deadline(queue: Path, job_id: str) -> float:
    return next(job for job in read(queue / "state.json")["jobs"] if job["job_id"] == job_id)["lease"]["deadline_unix"]


def _os_process_turn(queue: Path, claim: dict[str, Any], pid: int, results: list[dict[str, Any]] | None) -> dict:
    """bind -> alive renewal -> (response) -> correlated exit, exactly as the coordinator records them."""
    from tests import test_os_process_classification_route as route

    args = _route_args(claim)
    jobs.bind_os_process(queue, **args, receipt=_os_receipt(1, route.CREATED, pid), attempt_cap_seconds=route.CAP)
    jobs.renew_os_process(queue, **args, receipt=_os_receipt(2, route.ALIVE, pid),
                          expected_deadline_unix=_os_lease_deadline(queue, claim["job_id"]))
    if results is not None:
        _write_response(claim, results)
    return jobs.os_process_exit(queue, **args, receipt=_os_receipt(3, route.exited(0 if results is not None else 1),
                                                                    pid), accept_result=True)


def _native_turn(queue: Path, claim: dict[str, Any], name: str, results: list[dict[str, Any]]) -> dict:
    """spawn receipt -> (response) -> correlated completed terminal receipt."""
    from tests import test_native_classification_leases as native

    args = _route_args(claim)
    jobs.bind_native_task(queue, **args, receipt=native.host_receipt(_now(), creation=True, name=name))
    _write_response(claim, results)
    return jobs.native_task_terminal(queue, **args, receipt=native.host_receipt(
        _now(), sequence=2, name=name, status={"completed": None}), accept_result=True)


def route_adapter(route: str) -> str:
    from tests import test_os_process_classification_route as route_tests

    return {"os-process": route_tests.ADAPTER, "native-task": route_tests.NATIVE_ADAPTER}[route]


def drive_route_queue(pipeline: Path, route: str, *, completed: int = 3) -> dict[str, list[str]]:
    """Complete shards through a genuine service route, then fail one shard twice (queue invalid).

    ``route`` is "os-process" (the service's coordinator-owned process: bind, alive, admitted exit)
    or "native-task" (spawn and completed-terminal receipts). Completion goes through the queue's
    own receipt admission and ``complete``; nothing here writes queue state directly. The caller
    injects the os-process boot probe."""
    queue = pipeline / jobs.QUEUE_NAME
    jobs.capability(queue, adapter_id=route_adapter(route), model_subagents=True, capacity=10, available_workers=10)
    plan: dict[str, list[str]] = {"completed": [], "failed": [], "cancelled": [], "unclaimed": []}
    for index in range(completed):
        claim = _claim(queue, "synthetic-%s-c%d" % (route, index))
        results = results_for(read(Path(claim["packet_path"])))
        if route == "os-process":
            ack = _os_process_turn(queue, claim, 5000 + index, results)
        else:
            ack = _native_turn(queue, claim, "/root/synthetic_replay_c%d" % index, results)
        assert ack["result_admitted"] is True
        assert jobs.complete(queue, **_legacy(claim))["status"] == "completed"
        plan["completed"].append(claim["job_id"])
    for attempt in range(2):
        claim = _claim(queue, "synthetic-%s-f%d" % (route, attempt))
        if route == "os-process":
            assert _os_process_turn(queue, claim, 6000 + attempt, None)["result_admitted"] is False
        else:  # an unbound native claim whose worker failed before spawning
            jobs.fail(queue, **_legacy(claim), reason="worker_failed", stopped=True)
        assert not plan["failed"] or plan["failed"] == [claim["job_id"]]
        plan["failed"] = [claim["job_id"]]
    state = read(queue / "state.json")
    assert state["status"] == "invalid" and state["invalid_reason"] == "worker_failed"
    plan["unclaimed"] = [job["job_id"] for job in state["jobs"] if not job["attempts"]]
    return plan


def build_origin(root: Path, *, reads: bool = True, free_platform: bool = False, origin: str = "audited",
                 completed: int = 3, cancelled: int = 2) -> tuple[Path, dict[str, list[str]]]:
    run = root / "run-1"
    pipeline = collect_prefix(run, reads=reads, free_platform=free_platform, origin=origin)
    with pytest.MonkeyPatch.context() as patch:
        if origin == "audited":
            historical_policy(patch)
        return run, drive_failed_queue(pipeline, completed=completed, cancelled=cancelled)


def clone(origin: Path, destination: Path) -> Path:
    shutil.copytree(origin, destination, symlinks=True)
    return destination


def tree(root: Path) -> dict[str, tuple]:
    """Byte, inode and mtime identity of every entry, directories included."""
    answer = {}
    for directory, names, files in os.walk(root, followlinks=False):
        for name in [*names, *files]:
            path = Path(directory) / name
            info = os.lstat(path)
            payload = sha(path.read_bytes()) if path.is_file() and not path.is_symlink() else None
            answer[str(path.relative_to(root))] = (info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, payload)
    info = os.lstat(root)
    answer["."] = (info.st_ino, info.st_mode, info.st_mtime_ns)
    return answer


def state_of(run: Path) -> dict[str, Any]:
    return read(run / QUEUE / "state.json")


def save_state(run: Path, state: dict[str, Any]) -> None:
    write(run / QUEUE / "state.json", state)


def response_path(run: Path, job: dict[str, Any]) -> Path:
    return run / QUEUE / "workers" / job["job_id"] / job["lease"]["lease_id"] / "response.json"


def job_of(run: Path, job_id: str) -> dict[str, Any]:
    return next(job for job in state_of(run)["jobs"] if job["job_id"] == job_id)


def rewrite_response(run: Path, job_id: str, change) -> None:
    """Tamper one completed response and rewrite its recorded hash, so only revalidation can refuse."""
    state = state_of(run)
    job = next(item for item in state["jobs"] if item["job_id"] == job_id)
    path = response_path(run, job)
    envelope = read(path)
    change(envelope)
    write(path, envelope)
    job["response_sha256"] = sha(path.read_bytes())
    save_state(run, state)


def replay_invocation(started_unix: float, invocation_id: str = "f" * 32) -> dict[str, Any]:
    return {"version": "2.0.0", "invocation_id": invocation_id, "started_unix": started_unix, "deadline_unix": None}


def reseal(run: Path) -> None:
    """Forge a self-consistent prefix, queue identity and run records over the current files.

    Lets a test reach a deeper admission check than the first hash comparison.
    """
    from linkscope.pipeline import _vendor_classification_context as context

    pipeline, queue = run / "pipeline", run / QUEUE
    clock_bytes = (pipeline / "run-start.json").read_bytes()
    dom = pipeline / "donor-reads.json"
    prefix = read(pipeline / "classification-prefix.json")
    prefix.update(raw_sha256=sha((pipeline / "raw.json").read_bytes()),
                  context_sha256=sha((pipeline / "vendor-context.json").read_bytes()),
                  baseline_sha256=sha((pipeline / "classification-baseline.json").read_bytes()),
                  dom_sha256=sha(dom.read_bytes()) if dom.exists() else None,
                  clock_sha256=sha(clock_bytes), original_clock=clock_bytes.decode("utf-8"))
    (pipeline / "classification-prefix.json").write_bytes(vendor._bytes(prefix))
    baseline_bytes = jobs._bytes(read(pipeline / "classification-baseline.json"))
    (queue / "baseline.json").write_bytes(baseline_bytes)
    clock = json.loads(clock_bytes)
    state = read(queue / "state.json")
    state["binding"].update(run_start_sha256=sha(clock_bytes), started_unix=clock["started_unix"],
                            invocation_id=clock["invocation_id"])
    state["session_sha256"] = context.digest(state["binding"])
    identity = state["final"]["identity"]
    identity.update({key: prefix[key] for key in ("raw_sha256", "context_sha256", "baseline_sha256", "dom_sha256")},
                    run_start_sha256=prefix["clock_sha256"], started_unix=clock["started_unix"],
                    invocation_id=clock["invocation_id"],
                    prefix_sha256=sha((pipeline / "classification-prefix.json").read_bytes()))
    state["final"]["baseline_sha256"] = sha(baseline_bytes)
    (queue / "identity.json").write_bytes(jobs._bytes(identity))
    save_state(run, state)
    write_run_records(run)
