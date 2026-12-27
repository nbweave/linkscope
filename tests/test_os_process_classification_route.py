"""Synthetic coordinator-owned OS process receipts for the queue side, offline.

No process is spawned, signalled or reaped here and no model runs: receipts
are synthetic coordinator observations, and the boot probe is injected.
"""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from hashlib import sha256
import importlib
import io
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest

from linkscope.pipeline import _vendor_classification_job_cli as cli
from linkscope.pipeline import _vendor_classification_jobs as jobs
from linkscope.pipeline import _vendor_classification_policy as policy
from linkscope.pipeline.outdir_lock import WRITER_CLAIM_NAME
from tests.test_host_url_network_policy import SEO, promotion_path
from tests.test_native_classification_leases import clock as _clock, host_receipt, write_response
from tests.test_native_classification_worker_handoff import freeze
from tests.test_vendor_classification_jobs import packet, receipt


PROCESS_MODULE = "linkscope.pipeline._vendor_classification_process"
BOOT = "0123456789abcdef0123456789abcdef"
OTHER_BOOT = "fedcba9876543210fedcba9876543210"
EPOCH = "svc-synthetic-job-0001"
ADAPTER = "os-process-once-v1:" + EPOCH
NATIVE_ADAPTER = "native-task-once-v1:synthetic-coordinator-epoch"
RECEIPT = {"id": "vendor-process-receipt", "version": 1}
CAP = 600
CREATED = {"kind": "created", "gated": True}
ALIVE = {"kind": "alive"}
BASE_CLAIM_FIELDS = {
    "job_id", "lease_id", "attempt", "packet_sha256", "session_sha256", "packet_path",
    "response_dir", "response_path", "prompt_path", "schema_path", "donor_count", "deadline_unix",
}


@pytest.fixture
def clock(monkeypatch):
    return _clock.__wrapped__(monkeypatch)


@pytest.fixture
def boot(monkeypatch):
    value = SimpleNamespace(current=BOOT)
    monkeypatch.setattr(PROCESS_MODULE + ".boot_probe", lambda: value.current)
    return value


def binding_for(clock, global_seconds=None):
    prompt = jobs._ROOT / "docs/contracts/vendor-classification-prompt-v1.xml"
    schema = jobs._ROOT / "design/schemas/vendor-classification-response.schema.json"
    return dict(invocation_id="synthetic-os-process", collection_run_id="synthetic-jobs",
                profile_id="vendor-context-v1", profile_sha256="a" * 64,
                manifest_fingerprint="synthetic-manifest", run_start_sha256="b" * 64,
                started_unix=clock.now - 1,
                deadline_unix=None if global_seconds is None else clock.now + global_seconds,
                country="US", taxonomy="b501", prompt_sha256=sha256(prompt.read_bytes()).hexdigest(),
                schema_sha256=sha256(schema.read_bytes()).hexdigest())


def retarget(queue, worker_id):
    queue.claim = jobs.claim(queue.root, worker_id=worker_id)
    if queue.claim is not None:
        queue.args = {key: queue.claim[key] for key in
                      ("job_id", "lease_id", "session_sha256", "attempt", "packet_sha256")}
        queue.args["worker_id"] = worker_id
    return queue.claim


@pytest.fixture
def queue_factory(tmp_path, clock, boot):
    sequence = 0

    def build(*, count=1, lease_seconds=120, global_seconds=None, adapter_id=ADAPTER, capacity=1,
              root=None, worker_id="os-alias-1", records=None):
        nonlocal sequence
        sequence += 1
        root = root or tmp_path / ("queue-%s" % sequence)
        binding = binding_for(clock, global_seconds)
        jobs.create(root, binding, requested_workers=2, lease_seconds=lease_seconds)
        records = records or [receipt(count=count)]
        document = packet(records)
        freeze(root, binding, document, records)
        jobs.capability(root, adapter_id=adapter_id, model_subagents=True, capacity=capacity,
                        available_workers=capacity)
        queue = SimpleNamespace(root=root, binding=binding, document=document, claim=None, args=None)
        if worker_id is not None:
            retarget(queue, worker_id)
        return queue

    return build


def proc(*, pid=4242, ticks=777, boot_id=BOOT):
    return dict(boot_id=boot_id, pid=pid, start_ticks=ticks)


def exited(code=0, signal=None, group_empty=True):
    return {"kind": "exited", "exit_code": code, "signal": signal, "group_empty": group_empty}


def absent(reason):
    return {"kind": "absent", "reason": reason, "group_empty": True}


def os_receipt(clock, observation, *, sequence=1, process=None, epoch=EPOCH):
    return dict(contract=deepcopy(RECEIPT), coordinator_epoch=epoch, sequence=sequence,
                query_started_unix=clock.now, observed_unix=clock.now,
                process=deepcopy(process or proc()), observation=deepcopy(observation))


def bind(queue, clock, *, process=None, cap=CAP):
    supplied = os_receipt(clock, CREATED, process=process)
    return jobs.bind_os_process(queue.root, **queue.args, receipt=supplied, attempt_cap_seconds=cap), supplied


def renew(queue, clock, *, sequence=2, expected=None, process=None):
    if expected is None:
        expected = stored(queue)["jobs"][0]["lease"]["deadline_unix"]
    supplied = os_receipt(clock, ALIVE, sequence=sequence, process=process)
    return jobs.renew_os_process(queue.root, **queue.args, receipt=supplied,
                                 expected_deadline_unix=expected), supplied


def stop(queue, clock, *, sequence=2, observation=None, accept_result=True, process=None):
    supplied = os_receipt(clock, observation or exited(), sequence=sequence, process=process)
    return jobs.os_process_exit(queue.root, **queue.args, receipt=supplied,
                                accept_result=accept_result), supplied


def retire(queue):
    return jobs.retire_os_process_result(queue.root, **queue.args)


def legacy_args(queue):
    return {key: queue.args[key] for key in ("job_id", "lease_id", "worker_id")}


def stored(queue):
    """Read durable state without the snapshot's lease-expiry side effect."""
    return jobs._json(queue.root / "state.json")


def state_bytes(queue):
    return (queue.root / "state.json").read_bytes()


def job_of(queue):
    return next(job for job in stored(queue)["jobs"] if job["job_id"] == queue.args["job_id"])


def assert_refused_unchanged(queue, error, call, /, *args, **kwargs):
    before = state_bytes(queue)
    with pytest.raises(jobs.JobProtocolError, match=error):
        call(*args, **kwargs)
    assert state_bytes(queue) == before


# ---- capability, platform scope and claim shape ----

def test_capability_records_os_topology_only_for_this_prefix(queue_factory):
    queue = queue_factory()
    state = stored(queue)
    assert state["metrics"]["concurrency_basis"] == "observed_os_process_alive_to_exit_intervals"
    assert state["metrics"]["topology"] == "coordinator_owned_os_processes"
    assert state["capability"]["adapter_id"] == ADAPTER
    # A restarted coordinator of the same job re-declares its durable epoch.
    jobs.capability(queue.root, adapter_id=ADAPTER, model_subagents=True, capacity=1, available_workers=1)
    assert_refused_unchanged(queue, "adapter_changed", jobs.capability, queue.root,
                             adapter_id="os-process-once-v1:svc-other-job", model_subagents=True,
                             capacity=1, available_workers=1)
    assert_refused_unchanged(queue, "adapter_changed", jobs.capability, queue.root,
                             adapter_id=NATIVE_ADAPTER, model_subagents=True, capacity=1, available_workers=1)
    for adapter in (NATIVE_ADAPTER, "native-host", "codex-app-server-v1", "synthetic-legacy"):
        other = stored(queue_factory(adapter_id=adapter))
        assert other["metrics"]["concurrency_basis"] == "observed_host_turn_event_intervals"
        assert "topology" not in other["metrics"]


def test_non_linux_or_unreadable_boot_id_refuses_the_prefix(queue_factory, boot, tmp_path):
    process = importlib.import_module(PROCESS_MODULE)
    boot.current = None
    with pytest.raises(jobs.JobProtocolError, match="unsupported_platform"):
        queue_factory()
    assert stored(SimpleNamespace(root=tmp_path / "queue-1"))["capability"] is None
    good = tmp_path / "boot_id"
    good.write_text("01234567-89ab-cdef-0123-456789abcdef\n", "ascii")
    assert process.linux_boot_id(os_name="posix", path=good) == BOOT
    assert process.linux_boot_id(os_name="nt", path=good) is None
    for content in ("not-a-boot-id\n", "01234567-89AB-CDEF-0123-456789ABCDEF\n", ""):
        good.write_text(content, "ascii")
        assert process.linux_boot_id(os_name="posix", path=good) is None
    assert process.linux_boot_id(os_name="posix", path=tmp_path / "missing") is None


def test_unsafe_epoch_is_refused_before_any_claim(queue_factory):
    with pytest.raises(jobs.JobProtocolError, match="invalid_process_epoch"):
        queue_factory(adapter_id="os-process-once-v1:" + "e" * 97)


def test_claim_stamps_epoch_and_offers_only_check_and_complete(queue_factory, clock, capsys):
    queue = queue_factory()
    assert set(queue.claim) == BASE_CLAIM_FIELDS | {"protocol_cwd", "check_argv", "complete_argv"}
    assert queue.claim["protocol_cwd"] == str(jobs._ROOT)
    attempt = stored(queue)["jobs"][0]["attempts"][0]
    assert attempt["process_coordinator_epoch"] == EPOCH and "native_coordinator_epoch" not in attempt
    task = ElementTree.fromstring(Path(queue.claim["prompt_path"]).read_bytes()).find("task").text
    assert "official read-only check command" not in task
    assert Path(queue.claim["prompt_path"]).parent == Path(queue.claim["response_dir"])
    for command in ("check", "complete"):
        argv = queue.claim[command + "_argv"]
        assert argv[1:5] == ["-m", "linkscope.pipeline._vendor_classification_job_cli", command, "--queue"]
        assert json.loads(argv[-1]) == legacy_args(queue)
    write_response(queue)
    before = state_bytes(queue)
    assert cli.main(queue.claim["check_argv"][3:]) == 0
    assert json.loads(capsys.readouterr().out)["accepted"] is False
    assert state_bytes(queue) == before


def test_new_attempt_requires_new_alias(queue_factory, clock):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 1
    stop(queue, clock, accept_result=False)
    assert_refused_unchanged(queue, "process_alias_reused", jobs.claim, queue.root, worker_id="os-alias-1")
    assert retarget(queue, "os-alias-2")["attempt"] == 2


# ---- bind, identity and PID reuse ----

def test_bind_records_identity_cap_label_and_event_without_agent_name(queue_factory, clock):
    queue = queue_factory()
    claim_unix = stored(queue)["jobs"][0]["attempts"][0]["claim_unix"]
    clock.now += 1
    ack, supplied = bind(queue, clock)
    assert ack == dict(status="leased", job_id=queue.args["job_id"], lease_id=queue.args["lease_id"],
                       deadline_unix=queue.claim["deadline_unix"], cap_unix=claim_unix + CAP, sequence=1,
                       proof_kind="os_process_once", process=proc())
    state = stored(queue)
    attempt = state["jobs"][0]["attempts"][0]
    metadata = attempt["os_process"]
    assert {key: metadata[key] for key in (
        "contract", "proof_kind", "identity", "epoch", "process", "creation_observed_unix",
        "attempt_cap_seconds", "cap_unix", "renewal_count", "terminal")} == dict(
        contract={"id": "vendor-process-binding", "version": 1}, proof_kind="os_process_once",
        identity=queue.args, epoch=EPOCH, process=proc(), creation_observed_unix=clock.now,
        attempt_cap_seconds=CAP, cap_unix=claim_unix + CAP, renewal_count=0, terminal=None)
    assert attempt["host_turn_start_unix"] is None and attempt["model_start_unix"] is None
    assert state["jobs"][0]["status"] == "leased"
    assert state["metrics"]["model_workers"] == ["os-process:01234567:4242:777"]
    bound = [event for event in state["events"] if event["kind"] == "os_process_bound"]
    assert len(bound) == 1 and "agent_name" not in bound[0]
    assert bound[0]["process"] == "os-process:01234567:4242:777"
    before = state_bytes(queue)
    clock.now += 20  # An exact ACK retry is not a new observation.
    assert jobs.bind_os_process(queue.root, **queue.args, receipt=supplied, attempt_cap_seconds=CAP) == ack
    assert state_bytes(queue) == before
    assert_refused_unchanged(queue, "process_receipt_changed", jobs.bind_os_process, queue.root,
                             **queue.args, receipt=supplied, attempt_cap_seconds=CAP + 1)


@pytest.mark.parametrize("cap", [119, 3601, True, 600.0, None])
def test_cap_must_be_integer_between_lease_and_one_hour(queue_factory, clock, cap):
    queue = queue_factory()
    assert_refused_unchanged(queue, "invalid_process_cap", bind, queue, clock, cap=cap)


@pytest.mark.parametrize("cap", [120, 3600])
def test_cap_bounds_are_inclusive(queue_factory, clock, cap):
    queue = queue_factory()
    assert bind(queue, clock, cap=cap)[0]["cap_unix"] == stored(queue)["jobs"][0]["attempts"][0]["claim_unix"] + cap


def test_pid_reuse_is_refused_and_distinct_tuples_bind(queue_factory, clock, boot):
    queue = queue_factory(count=2)
    bind(queue, clock, process=proc(ticks=100))
    clock.now += 1
    stop(queue, clock, accept_result=False, process=proc(ticks=100))
    retarget(queue, "os-alias-2")
    assert queue.args["job_id"] == "job-0001" and queue.args["attempt"] == 2
    assert_refused_unchanged(queue, "process_reused", bind, queue, clock, process=proc(ticks=100))
    bind(queue, clock, process=proc(ticks=101))
    clock.now += 1
    stop(queue, clock, process=proc(ticks=101))
    write_response(queue)
    jobs.complete(queue.root, **legacy_args(queue))
    retarget(queue, "os-alias-3")
    assert queue.args["job_id"] == "job-0002"
    for ticks in (100, 101):
        assert_refused_unchanged(queue, "process_reused", bind, queue, clock, process=proc(ticks=ticks))
    boot.current = OTHER_BOOT  # Same pid and ticks on another boot is another process.
    assert bind(queue, clock, process=proc(ticks=100, boot_id=OTHER_BOOT))[0]["status"] == "leased"
    assert stored(queue)["metrics"]["model_workers"] == [
        "os-process:01234567:4242:100", "os-process:01234567:4242:101", "os-process:fedcba98:4242:100"]


def test_receipt_boot_must_match_this_host(queue_factory, clock, boot):
    queue = queue_factory()
    assert_refused_unchanged(queue, "process_boot_mismatch", bind, queue, clock,
                             process=proc(boot_id=OTHER_BOOT))
    bind(queue, clock)
    boot.current = OTHER_BOOT
    clock.now += 1
    assert_refused_unchanged(queue, "process_boot_mismatch", renew, queue, clock)
    assert_refused_unchanged(queue, "process_boot_mismatch", stop, queue, clock)


def test_bind_requires_live_never_started_claim_and_first_sequence(queue_factory, clock):
    queue = queue_factory()
    supplied = os_receipt(clock, CREATED, sequence=2)
    assert_refused_unchanged(queue, "invalid_process_sequence", jobs.bind_os_process, queue.root,
                             **queue.args, receipt=supplied, attempt_cap_seconds=CAP)
    supplied = os_receipt(clock, ALIVE)
    assert_refused_unchanged(queue, "invalid_process_observation", jobs.bind_os_process, queue.root,
                             **queue.args, receipt=supplied, attempt_cap_seconds=CAP)
    supplied = os_receipt(clock, {"kind": "created", "gated": False})
    assert_refused_unchanged(queue, "invalid_process_observation", jobs.bind_os_process, queue.root,
                             **queue.args, receipt=supplied, attempt_cap_seconds=CAP)
    clock.now = queue.claim["deadline_unix"]
    with pytest.raises(jobs.JobProtocolError, match="expired_lease"):
        bind(queue, clock)
    assert "os_process" not in stored(queue)["jobs"][0]["attempts"][0]


# ---- renewal, cap and lost ACK ----

def test_renewal_math_is_not_cumulative_and_first_alive_starts_running(queue_factory, clock):
    queue = queue_factory()
    bind(queue, clock)
    origin = clock.now
    clock.now = origin + 30
    ack, _ = renew(queue, clock, expected=queue.claim["deadline_unix"])
    assert ack["status"] == "running" and ack["deadline_unix"] == clock.now + 120
    state = stored(queue)
    assert state["jobs"][0]["attempts"][0]["host_turn_start_unix"] == clock.now
    assert state["jobs"][0]["attempts"][0]["model_start_unix"] is None
    events = len(state["events"])
    alive = [event for event in state["events"] if event["kind"] == "os_process_alive_observed"]
    assert len(alive) == 1 and "agent_name" not in alive[0]
    for sequence in range(3, 13):  # Rapid reads never grow the deadline or the event log.
        again, _ = renew(queue, clock, sequence=sequence, expected=ack["deadline_unix"])
        assert again["deadline_unix"] == ack["deadline_unix"]
    clock.now += 50
    later, _ = renew(queue, clock, sequence=13, expected=ack["deadline_unix"])
    assert later["deadline_unix"] == clock.now + 120
    state = stored(queue)
    assert len(state["events"]) == events
    assert state["jobs"][0]["attempts"][0]["os_process"]["renewal_count"] == 12
    assert state["metrics"]["peak_recorded_concurrency"] == 1


def test_lost_renewal_ack_replays_without_second_extension(queue_factory, clock):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 90
    ack, supplied = renew(queue, clock, expected=queue.claim["deadline_unix"])
    before = state_bytes(queue)
    clock.now += 20
    duplicate = jobs.renew_os_process(queue.root, **queue.args, receipt=supplied,
                                      expected_deadline_unix=queue.claim["deadline_unix"])
    assert duplicate == ack and state_bytes(queue) == before
    changed = deepcopy(supplied)
    changed["query_started_unix"] -= 0.001
    assert_refused_unchanged(queue, "process_receipt_changed", jobs.renew_os_process, queue.root,
                             **queue.args, receipt=changed, expected_deadline_unix=queue.claim["deadline_unix"])
    assert_refused_unchanged(queue, "stale_process_deadline", renew, queue, clock, sequence=3,
                             expected=queue.claim["deadline_unix"])


@pytest.mark.parametrize("offset", [-0.001, 0, 0.001])
def test_renewal_exact_current_expiry_boundary(queue_factory, clock, offset):
    queue = queue_factory()
    bind(queue, clock)
    clock.now = queue.claim["deadline_unix"] + offset
    if offset < 0:
        assert renew(queue, clock, expected=queue.claim["deadline_unix"])[0]["status"] == "running"
    else:
        with pytest.raises(jobs.JobProtocolError, match="expired_lease"):
            renew(queue, clock, expected=queue.claim["deadline_unix"])
        assert jobs.snapshot(queue.root)["jobs"][0]["cancellation_pending"] is True


def test_cap_bounds_every_renewal_then_expires_and_only_exit_releases(queue_factory, clock):
    queue = queue_factory(count=2)
    claim_unix = stored(queue)["jobs"][0]["attempts"][0]["claim_unix"]
    bind(queue, clock, cap=300)
    cap_unix = claim_unix + 300
    expected, sequence = queue.claim["deadline_unix"], 2
    for step in (60, 120, 180, 240, 290):
        clock.now = claim_unix + step
        ack, _ = renew(queue, clock, sequence=sequence, expected=expected)
        assert ack["deadline_unix"] == min(clock.now + 120, cap_unix) <= cap_unix
        assert ack["cap_unix"] == cap_unix
        expected, sequence = ack["deadline_unix"], sequence + 1
    assert expected == cap_unix
    assert stored(queue)["jobs"][0]["attempts"][0]["os_process"]["cap_unix"] == cap_unix
    clock.now = cap_unix
    with pytest.raises(jobs.JobProtocolError, match="expired_lease"):
        renew(queue, clock, sequence=sequence, expected=expected)
    job = jobs.snapshot(queue.root)["jobs"][0]
    assert job["status"] == "cancelling" and job["cancellation_pending"] is True
    assert jobs.claim(queue.root, worker_id="os-alias-2") is None  # Capacity stays reserved.
    assert_refused_unchanged(queue, "process_protocol_required", jobs.fail, queue.root,
                             **legacy_args(queue), stopped=True, reason="worker_unavailable")
    assert_refused_unchanged(queue, "expired_lease", renew, queue, clock, sequence=sequence,
                             expected=expected)
    clock.now += 1
    ack, _ = stop(queue, clock, sequence=sequence, observation=exited(None, 9), accept_result=False)
    assert ack["result_admitted"] is False and ack["status"] == "queued"
    assert stored(queue)["jobs"][0]["attempts"][0]["outcome"] == "worker_cancelled"
    assert retarget(queue, "os-alias-2") is not None


def test_cap_guard_holds_even_if_a_deadline_exceeds_it(queue_factory, clock):
    queue = queue_factory()
    bind(queue, clock, cap=120)
    state = stored(queue)
    cap_unix = state["jobs"][0]["attempts"][0]["os_process"]["cap_unix"]
    state["jobs"][0]["lease"]["deadline_unix"] = cap_unix + 60  # Defensive: never extend past the cap.
    jobs._save(queue.root, state)
    clock.now = cap_unix
    assert_refused_unchanged(queue, "process_cap_reached", renew, queue, clock, expected=cap_unix + 60)


def test_finite_global_deadline_still_wins_over_cap(queue_factory, clock):
    queue = queue_factory(global_seconds=150)
    bind(queue, clock, cap=3600)
    clock.now += 90
    ack, _ = renew(queue, clock, expected=queue.claim["deadline_unix"])
    assert ack["deadline_unix"] == queue.binding["deadline_unix"]


# ---- exit admission matrix ----

@pytest.mark.parametrize("observation,accept_result,admitted,status,outcome", [
    (exited(0), True, True, "returned", None),
    (exited(0), False, False, "queued", "worker_cancelled"),
    (exited(1), True, False, "queued", "worker_failed"),
    (exited(None, 9), True, False, "queued", "worker_failed"),
    (exited(None, 15), False, False, "queued", "worker_cancelled"),
    (absent("identity_gone"), False, False, "queued", "worker_cancelled"),
])
def test_exit_admission_matrix(queue_factory, clock, observation, accept_result, admitted, status, outcome):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 1
    renew(queue, clock)
    write_response(queue)  # A valid-looking response never decides admission.
    clock.now += 1
    ack, _ = stop(queue, clock, sequence=3, observation=observation, accept_result=accept_result)
    assert ack["result_admitted"] is admitted and ack["status"] == status
    job = stored(queue)["jobs"][0]
    attempt = job["attempts"][0]
    assert attempt["outcome"] == outcome
    assert attempt["host_turn_end_unix"] == clock.now
    assert attempt["os_process"]["terminal"]["observation"] == observation
    assert not jobs._pending_worker(job)
    if admitted:
        assert jobs.complete(queue.root, **legacy_args(queue))["status"] == "completed"
        assert len(jobs.assemble(queue.root)["results"]) == 1
    else:
        assert attempt["stop_confirmed_unix"] == clock.now
        with pytest.raises(jobs.JobProtocolError, match="invalid_transition"):
            jobs.complete(queue.root, **legacy_args(queue))
        assert retarget(queue, "os-alias-2")["attempt"] == 2


@pytest.mark.parametrize("observation,accept_result,reason", [
    (exited(0, group_empty=False), True, "process_group_not_empty"),
    (exited(1, group_empty=False), False, "process_group_not_empty"),
    (absent("identity_gone"), True, "process_absence_not_admissible"),
    (absent("boot_changed"), True, "process_absence_not_admissible"),
    (dict(exited(0), signal=9), True, "invalid_process_observation"),
    (exited(None, None), False, "invalid_process_observation"),
    (exited(True), True, "invalid_process_observation"),
    (exited(256), True, "invalid_process_observation"),
    (exited(None, 0), False, "invalid_process_observation"),
    (dict(exited(0), extra=1), True, "invalid_process_observation"),
    ({"kind": "absent", "reason": "identity_gone", "group_empty": False}, False, "invalid_process_observation"),
    ({"kind": "absent", "reason": "unknown", "group_empty": True}, False, "invalid_process_observation"),
    ({"kind": "completed"}, True, "invalid_process_observation"),
    (ALIVE, False, "invalid_process_observation"),
])
def test_unproven_or_malformed_exits_refuse_without_mutation(queue_factory, clock, observation,
                                                             accept_result, reason):
    queue = queue_factory(count=2)
    bind(queue, clock)
    clock.now += 1
    write_response(queue)
    assert_refused_unchanged(queue, reason, stop, queue, clock, observation=observation,
                             accept_result=accept_result)
    assert jobs.claim(queue.root, worker_id="os-alias-2") is None


def test_exit_mode_must_be_boolean(queue_factory, clock):
    queue = queue_factory()
    bind(queue, clock)
    assert_refused_unchanged(queue, "invalid_process_terminal_mode", stop, queue, clock, accept_result=1)


def test_exit_before_any_alive_observation_admits_without_inventing_start(queue_factory, clock):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 1
    ack, _ = stop(queue, clock)
    assert ack["result_admitted"] is True
    attempt = stored(queue)["jobs"][0]["attempts"][0]
    assert attempt["host_turn_start_unix"] is None and attempt["host_turn_end_unix"] == clock.now
    assert stored(queue)["metrics"]["peak_concurrency"] == 0


# ---- retiring an admitted but unusable result ----

@pytest.mark.parametrize("response_kind", ["missing", "invalid"])
def test_admitted_exit_with_bad_shard_retires_without_new_receipt(queue_factory, clock, response_kind):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 1
    renew(queue, clock)
    clock.now += 1
    stop(queue, clock, sequence=3)
    exit_unix = clock.now
    if response_kind == "invalid":
        jobs._new(Path(queue.claim["response_path"]), b"{}\n")
    with pytest.raises((jobs.JobProtocolError, FileNotFoundError)):
        jobs.complete(queue.root, **legacy_args(queue))
    clock.now += 30
    ack = retire(queue)
    assert ack["retired"] is True and ack["result_admitted"] is False and ack["status"] == "queued"
    assert ack["sequence"] == 3
    attempt = stored(queue)["jobs"][0]["attempts"][0]
    assert attempt["outcome"] == "malformed_response" and attempt["stop_confirmed_unix"] == exit_unix
    before = state_bytes(queue)
    assert retire(queue) == ack and state_bytes(queue) == before
    assert retarget(queue, "os-alias-2")["attempt"] == 2


def test_retire_refuses_valid_completed_unadmitted_or_unbound_results(queue_factory, clock):
    queue = queue_factory(count=2, capacity=2)
    assert_refused_unchanged(queue, "process_binding_required", retire, queue)
    bind(queue, clock)
    assert_refused_unchanged(queue, "process_result_not_admitted", retire, queue)
    clock.now += 1
    stop(queue, clock)
    write_response(queue)
    assert_refused_unchanged(queue, "process_result_valid", retire, queue)
    jobs.complete(queue.root, **legacy_args(queue))
    assert_refused_unchanged(queue, "process_result_completed", retire, queue)
    retarget(queue, "os-alias-2")
    bind(queue, clock, process=proc(pid=4343))
    clock.now += 1
    stop(queue, clock, observation=exited(3), process=proc(pid=4343))
    assert_refused_unchanged(queue, "process_result_not_admitted", retire, queue)


def test_admitted_result_after_expiry_retires_as_cancelled(queue_factory, clock):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 1
    stop(queue, clock)
    write_response(queue)
    clock.now = queue.claim["deadline_unix"]
    with pytest.raises(jobs.JobProtocolError, match="expired_lease"):
        jobs.complete(queue.root, **legacy_args(queue))
    assert jobs.snapshot(queue.root)["jobs"][0]["status"] == "cancelling"
    with pytest.raises(jobs.JobProtocolError, match="pending_worker_cancellation"):
        jobs.assemble(queue.root)
    ack = retire(queue)
    assert ack["status"] == "queued"
    assert stored(queue)["jobs"][0]["attempts"][0]["outcome"] == "worker_cancelled"
    # Only a live malformed_response retirement records retry feedback.
    assert "retry_feedback" not in stored(queue)["jobs"][0]["attempts"][0]
    assert "feedback_path" not in retarget(queue, "os-alias-2")


# ---- lost writes, lost ACKs and late exits ----

def test_lost_terminal_write_recovers_with_new_fresh_observation(queue_factory, clock, monkeypatch):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 1
    supplied = os_receipt(clock, exited(), sequence=2)
    before = state_bytes(queue)

    def denied(*_args):
        raise OSError("synthetic atomic write refusal")

    with monkeypatch.context() as failed:
        failed.setattr(jobs, "_atomic", denied)
        with pytest.raises(OSError):
            jobs.os_process_exit(queue.root, **queue.args, receipt=supplied)
    assert state_bytes(queue) == before
    clock.now += 10.5  # The only old proof is stale; WNOWAIT allows a new observation.
    assert_refused_unchanged(queue, "stale_process_observation", jobs.os_process_exit, queue.root,
                             **queue.args, receipt=supplied)
    ack, again = stop(queue, clock, sequence=2)
    assert ack["result_admitted"] is True and ack["status"] == "returned"
    # Lost ACK: the exact last receipt replays, even after the freshness window.
    clock.now += 30
    before = state_bytes(queue)
    assert jobs.os_process_exit(queue.root, **queue.args, receipt=again) == ack
    assert state_bytes(queue) == before
    # Or a new fresh observation of the same exit returns the recorded decision.
    renewed, _ = stop(queue, clock, sequence=3)
    assert renewed == dict(ack, sequence=3)
    assert stored(queue)["jobs"][0]["attempts"][0]["os_process"]["last_sequence"] == 3
    assert_refused_unchanged(queue, "process_terminal_recorded", stop, queue, clock, sequence=4,
                             observation=exited(1))
    assert_refused_unchanged(queue, "process_terminal_recorded", stop, queue, clock, sequence=4,
                             accept_result=False)
    assert_refused_unchanged(queue, "process_inactive", renew, queue, clock, sequence=4)
    write_response(queue)
    assert jobs.complete(queue.root, **legacy_args(queue))["status"] == "completed"


def test_late_exit_after_expiry_never_admits_and_frees_the_slot(queue_factory, clock):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 1
    renew(queue, clock)
    write_response(queue)
    clock.now = stored(queue)["jobs"][0]["lease"]["deadline_unix"] + 5
    assert jobs.snapshot(queue.root)["jobs"][0]["status"] == "cancelling"
    ack, _ = stop(queue, clock, sequence=3)
    assert ack["result_admitted"] is False and ack["status"] == "queued"
    job = stored(queue)["jobs"][0]
    assert job["attempts"][0]["outcome"] == "worker_cancelled" and job["cancellation_pending"] is False
    with pytest.raises(jobs.JobProtocolError):
        jobs.complete(queue.root, **legacy_args(queue))
    assert retarget(queue, "os-alias-2")["attempt"] == 2


def test_stop_ack_replay_and_new_observation_never_decide_again(queue_factory, clock):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 1
    ack, supplied = stop(queue, clock, observation=exited(2))
    assert ack["result_admitted"] is False
    clock.now += 30
    before = state_bytes(queue)
    assert jobs.os_process_exit(queue.root, **queue.args, receipt=supplied) == ack
    assert state_bytes(queue) == before
    assert_refused_unchanged(queue, "process_receipt_changed", jobs.os_process_exit, queue.root,
                             **queue.args, receipt=supplied, accept_result=False)
    assert stop(queue, clock, sequence=3, observation=exited(2))[0] == dict(ack, sequence=3)
    assert_refused_unchanged(queue, "stale_process_sequence", jobs.os_process_exit, queue.root,
                             **queue.args, receipt=supplied)


# ---- cancellation, supersession and clock steps ----

@pytest.mark.parametrize("disposition", ["cancelled", "superseded", "expired"])
def test_disposition_wins_and_only_correlated_exit_releases(queue_factory, clock, disposition):
    queue = queue_factory(count=2)
    bind(queue, clock)
    clock.now += 1
    ack, supplied = renew(queue, clock)
    write_response(queue)
    if disposition == "cancelled":
        jobs.invalidate(queue.root, "cancelled")
    elif disposition == "superseded":
        state = stored(queue)
        state["jobs"][0].update(status="superseded", cancellation_pending=True)
        jobs._save(queue.root, state)
    else:
        clock.now = ack["deadline_unix"]
        jobs.snapshot(queue.root)
    with pytest.raises(jobs.JobProtocolError):
        jobs.renew_os_process(queue.root, **queue.args, receipt=supplied,
                              expected_deadline_unix=queue.claim["deadline_unix"])
    with pytest.raises(jobs.JobProtocolError):
        renew(queue, clock, sequence=3, expected=ack["deadline_unix"])
    with pytest.raises(jobs.JobProtocolError):
        jobs.fail(queue.root, **legacy_args(queue), stopped=True, reason="worker_unavailable")
    assert stored(queue)["jobs"][0]["cancellation_pending"] is True
    clock.now += 0.001
    stopped, _ = stop(queue, clock, sequence=3)
    assert stopped["result_admitted"] is False
    job = stored(queue)["jobs"][0]
    assert job["cancellation_pending"] is False and not jobs._pending_worker(job)
    assert job["status"] == {"cancelled": "invalid", "superseded": "superseded", "expired": "queued"}[disposition]


def test_serialized_cancellation_wins_over_late_successful_renewal_ack(queue_factory, clock, monkeypatch):
    process = importlib.import_module(PROCESS_MODULE)
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 30
    entered, release, cancelling = Event(), Event(), Event()
    original = process.parse_receipt

    def blocked_validation(value, kind, require):
        result = original(value, kind, require)
        entered.set()
        assert release.wait(1)
        return result

    def cancel():
        cancelling.set()
        return jobs.invalidate(queue.root, "cancelled")

    supplied = os_receipt(clock, ALIVE, sequence=2)
    monkeypatch.setattr(process, "parse_receipt", blocked_validation)
    with ThreadPoolExecutor(max_workers=2) as workers:
        renewal = workers.submit(jobs.renew_os_process, queue.root, **queue.args, receipt=supplied,
                                 expected_deadline_unix=queue.claim["deadline_unix"])
        assert entered.wait(1)
        cancellation = workers.submit(cancel)
        assert cancelling.wait(1)
        release.set()
        assert renewal.result(timeout=2)["status"] == "running"
        assert cancellation.result(timeout=2)["status"] == "invalid"
    with pytest.raises(jobs.JobProtocolError, match="queue_invalid"):
        jobs.renew_os_process(queue.root, **queue.args, receipt=supplied,
                              expected_deadline_unix=queue.claim["deadline_unix"])
    assert stored(queue)["jobs"][0]["cancellation_pending"] is True


@pytest.mark.parametrize("operation", ["bind", "renew", "exit"])
def test_validation_crossing_expiry_never_admits(queue_factory, clock, monkeypatch, operation):
    process = importlib.import_module(PROCESS_MODULE)
    queue = queue_factory()
    if operation != "bind":
        bind(queue, clock)
    clock.now = queue.claim["deadline_unix"] - 0.001
    original = process.parse_receipt

    def crosses_deadline(value, kind, require):
        result = original(value, kind, require)
        clock.now = queue.claim["deadline_unix"]
        return result

    monkeypatch.setattr(process, "parse_receipt", crosses_deadline)
    before = state_bytes(queue)
    if operation == "exit":
        ack, _ = stop(queue, clock)
        assert ack["result_admitted"] is False
        return
    with pytest.raises(jobs.JobProtocolError, match="expired_lease"):
        if operation == "bind":
            bind(queue, clock)
        else:
            renew(queue, clock, expected=queue.claim["deadline_unix"])
    assert state_bytes(queue) == before


@pytest.mark.parametrize("field,value", [
    ("observed_unix", "future"), ("observed_unix", "old"),
    ("query_started_unix", "before_last"), ("query_started_unix", "after_observed"),
    ("observed_unix", True), ("observed_unix", float("inf")), ("observed_unix", 10 ** 500),
    ("sequence", True), ("sequence", 4), ("sequence", 0), ("sequence", 1),
    ("coordinator_epoch", "other-epoch"), ("coordinator_epoch", "unsafe epoch"),
    ("contract", {"id": "vendor-process-receipt", "version": 2}),
    ("contract", {"id": "vendor-native-task-receipt", "version": 1}),
    ("process", proc(pid=4343)), ("process", proc(ticks=778)), ("process", dict(proc(), pid=True)),
    ("process", dict(proc(), boot_id=BOOT.upper())), ("process", dict(proc(), pid=0)),
    ("process", dict(proc(), extra=1)), ("observation", {"kind": "alive", "extra": 1}),
    ("tool", "collaboration.list_agents"),
])
def test_stale_future_out_of_order_or_foreign_receipts_never_mutate(queue_factory, clock, field, value):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 30
    supplied = os_receipt(clock, ALIVE, sequence=2)
    replacements = {"future": clock.now + 0.001, "old": clock.now - 10.001,
                    "before_last": clock.now - 30.001, "after_observed": clock.now + 0.001}
    supplied[field] = replacements.get(value, value) if type(value) is str else value
    before = state_bytes(queue)
    with pytest.raises(jobs.JobProtocolError):
        jobs.renew_os_process(queue.root, **queue.args, receipt=supplied,
                              expected_deadline_unix=queue.claim["deadline_unix"])
    assert state_bytes(queue) == before


@pytest.mark.parametrize("field,value,error", [
    ("job_id", "missing-job", "unknown_job"), ("lease_id", "other-lease", "stale_lease"),
    ("worker_id", "other-worker", "stale_lease"), ("session_sha256", "c" * 64, "stale_process_assignment"),
    ("attempt", 2, "stale_process_assignment"), ("attempt", True, "stale_process_assignment"),
    ("packet_sha256", "f" * 64, "stale_process_assignment"),
])
def test_all_claim_identity_fields_remain_correlated(queue_factory, clock, field, value, error):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 1
    changed = dict(queue.args, **{field: value})
    for call in (lambda: jobs.renew_os_process(queue.root, **changed, receipt=os_receipt(clock, ALIVE, sequence=2),
                                               expected_deadline_unix=queue.claim["deadline_unix"]),
                 lambda: jobs.os_process_exit(queue.root, **changed, receipt=os_receipt(clock, exited(), sequence=2)),
                 lambda: jobs.retire_os_process_result(queue.root, **changed)):
        assert_refused_unchanged(queue, error, call)


def test_clock_steps_only_refuse_or_cancel_never_admit(queue_factory, clock):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 30
    ack, _ = renew(queue, clock, expected=queue.claim["deadline_unix"])
    clock.now -= 5  # Backward step: a new observation predates the last admitted one.
    assert_refused_unchanged(queue, "stale_process_observation", renew, queue, clock, sequence=3,
                             expected=ack["deadline_unix"])
    clock.now = ack["deadline_unix"] + 3600  # Forward step past the deadline.
    assert jobs.snapshot(queue.root)["jobs"][0]["status"] == "cancelling"
    with pytest.raises(jobs.JobProtocolError):
        renew(queue, clock, sequence=3, expected=ack["deadline_unix"])
    write_response(queue)
    stopped, _ = stop(queue, clock, sequence=3)
    assert stopped["result_admitted"] is False and stopped["process"] == proc()
    assert stored(queue)["jobs"][0]["attempts"][0]["os_process"]["process"] == proc()


# ---- concurrency, restart and orphan policy ----

def test_concurrent_claims_respect_alias_and_capacity(queue_factory, clock):
    queue = queue_factory(count=2)
    assert_refused_unchanged(queue, "worker_busy", jobs.claim, queue.root, worker_id="os-alias-1")
    assert jobs.claim(queue.root, worker_id="os-alias-2") is None
    bind(queue, clock)
    assert jobs.claim(queue.root, worker_id="os-alias-2") is None
    clock.now = queue.claim["deadline_unix"]
    assert jobs.snapshot(queue.root)["jobs"][0]["status"] == "cancelling"
    assert jobs.claim(queue.root, worker_id="os-alias-2") is None
    with pytest.raises(jobs.JobProtocolError, match="worker_busy"):
        jobs.claim(queue.root, worker_id="os-alias-1")


def test_concurrent_binds_of_one_claim_make_exactly_one_binding(queue_factory, clock):
    queue = queue_factory()
    same = os_receipt(clock, CREATED)
    other = os_receipt(clock, CREATED, process=proc(pid=4343))

    def call(supplied):
        try:
            return jobs.bind_os_process(queue.root, **queue.args, receipt=supplied, attempt_cap_seconds=CAP)
        except jobs.JobProtocolError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=4) as workers:
        results = list(workers.map(call, [same, same, other, same]))
    state = stored(queue)
    assert len(state["metrics"]["model_workers"]) == 1
    assert sum(event["kind"] == "os_process_bound" for event in state["events"]) == 1
    winner = state["jobs"][0]["attempts"][0]["os_process"]["process"]
    acks = [result for result in results if type(result) is dict]
    assert acks and all(ack["process"] == winner for ack in acks)
    assert all(result in {"process_binding_changed", "process_receipt_changed"}
               for result in results if type(result) is str)


@pytest.mark.parametrize("reason", ["boot_changed", "identity_gone"])
def test_restart_with_same_epoch_retires_orphans_by_absence_only(queue_factory, clock, boot, reason):
    queue = queue_factory(count=2)
    bind(queue, clock)
    clock.now += 1
    renew(queue, clock)
    write_response(queue)
    # Successor: same durable epoch, same queue, no admission.
    jobs.capability(queue.root, adapter_id=ADAPTER, model_subagents=True, capacity=1, available_workers=1)
    clock.now = stored(queue)["jobs"][0]["lease"]["deadline_unix"] + 60
    snapshot = jobs.snapshot(queue.root)
    assert snapshot["jobs"][0]["status"] == "cancelling"
    with pytest.raises(jobs.JobProtocolError, match="pending_worker_cancellation"):
        jobs.assemble(queue.root)
    with pytest.raises(jobs.JobProtocolError, match="pending_worker_cancellation"):
        jobs.accept_manual_response(queue.root, response_sha256="f" * 64)
    last = snapshot["jobs"][0]["attempts"][0]["os_process"]["last_sequence"]
    if reason == "boot_changed":
        boot.current = OTHER_BOOT
        assert_refused_unchanged(queue, "process_boot_mismatch", stop, queue, clock, sequence=last + 1,
                                 observation=absent("identity_gone"), accept_result=False)
    else:
        assert_refused_unchanged(queue, "process_boot_unchanged", stop, queue, clock, sequence=last + 1,
                                 observation=absent("boot_changed"), accept_result=False)
    assert_refused_unchanged(queue, "process_absence_not_admissible", stop, queue, clock,
                             sequence=last + 1, observation=absent(reason), accept_result=True)
    ack, _ = stop(queue, clock, sequence=last + 1, observation=absent(reason), accept_result=False)
    assert ack["result_admitted"] is False and ack["status"] == "queued"
    state = stored(queue)
    assert not any(jobs._pending_worker(job) for job in state["jobs"])
    assert any(event["kind"] == "os_process_absent" and event["reason"] == reason for event in state["events"])
    assert jobs.accept_manual_response(queue.root, response_sha256="f" * 64)["status"] == "manual_response_accepted"


def test_new_epoch_cannot_adopt_old_attempts(queue_factory, clock):
    queue = queue_factory()
    bind(queue, clock)
    assert_refused_unchanged(queue, "adapter_changed", jobs.capability, queue.root,
                             adapter_id="os-process-once-v1:svc-new-instance", model_subagents=True,
                             capacity=1, available_workers=1)
    clock.now += 1
    receipt_value = os_receipt(clock, ALIVE, sequence=2, epoch="svc-new-instance")
    assert_refused_unchanged(queue, "process_binding_changed", jobs.renew_os_process, queue.root,
                             **queue.args, receipt=receipt_value,
                             expected_deadline_unix=queue.claim["deadline_unix"])
    receipt_value = os_receipt(clock, exited(), sequence=2, epoch="svc-new-instance")
    assert_refused_unchanged(queue, "process_binding_changed", jobs.os_process_exit, queue.root,
                             **queue.args, receipt=receipt_value, accept_result=False)
    another = queue_factory()
    receipt_value = os_receipt(clock, CREATED, epoch="svc-new-instance")
    assert_refused_unchanged(another, "process_binding_changed", jobs.bind_os_process, another.root,
                             **another.args, receipt=receipt_value, attempt_cap_seconds=CAP)


# ---- unbound window and legacy bypass ----

def test_unbound_gated_claim_is_released_only_as_worker_unavailable(queue_factory, clock):
    queue = queue_factory(count=2)
    for kwargs in (dict(stopped=True), dict(stopped=True, reason="worker_cancelled"), dict(stopped=False)):
        assert_refused_unchanged(queue, "process_protocol_required", jobs.fail, queue.root,
                                 **legacy_args(queue), **kwargs)
    assert_refused_unchanged(queue, "process_protocol_required", jobs.started, queue.root,
                             **legacy_args(queue), observation_kind="host_turn_started")
    assert jobs.fail(queue.root, **legacy_args(queue), stopped=True,
                     reason="worker_unavailable")["status"] == "queued"
    job = stored(queue)["jobs"][0]
    assert job["attempts"][0]["outcome"] == "worker_unavailable" and not jobs._pending_worker(job)
    retarget(queue, "os-alias-2")
    bind(queue, clock)
    assert_refused_unchanged(queue, "process_protocol_required", jobs.fail, queue.root,
                             **legacy_args(queue), stopped=True, reason="worker_unavailable")


def test_bound_process_cannot_bypass_receipts_via_legacy_or_native_operations(queue_factory, clock):
    queue = queue_factory()
    bind(queue, clock)
    assert_refused_unchanged(queue, "process_protocol_required", jobs.started, queue.root,
                             **legacy_args(queue), observation_kind="host_turn_started")
    clock.now += 1
    renew(queue, clock)
    assert_refused_unchanged(queue, "process_protocol_required", jobs.ended, queue.root,
                             **legacy_args(queue), observation_kind="host_turn_ended")
    for reason in ("worker_failed", "worker_cancelled", "worker_unavailable"):
        assert_refused_unchanged(queue, "process_protocol_required", jobs.fail, queue.root,
                                 **legacy_args(queue), stopped=True, reason=reason)
    assert_refused_unchanged(queue, "native_adapter_required", jobs.bind_native_task, queue.root,
                             **queue.args, receipt=host_receipt(clock, creation=True))
    assert_refused_unchanged(queue, "native_adapter_required", jobs.native_task_terminal, queue.root,
                             **queue.args, receipt=host_receipt(clock, sequence=3, status={"completed": None}),
                             accept_result=False)


@pytest.mark.parametrize("adapter", [NATIVE_ADAPTER, "native-host", "codex-app-server-v1", "synthetic-legacy"])
def test_process_operations_refuse_other_routes(queue_factory, clock, adapter):
    queue = queue_factory(adapter_id=adapter)
    attempt = stored(queue)["jobs"][0]["attempts"][0]
    assert "process_coordinator_epoch" not in attempt
    assert_refused_unchanged(queue, "process_adapter_required", bind, queue, clock)
    assert_refused_unchanged(queue, "process_adapter_required", renew, queue, clock)
    assert_refused_unchanged(queue, "process_adapter_required", stop, queue, clock, accept_result=False)
    assert_refused_unchanged(queue, "process_adapter_required", retire, queue)


# ---- topology wording and transport ----

def test_topology_reaches_applied_audit_without_native_wording(queue_factory, clock, tmp_path):
    from linkscope.pipeline import vendor_classification

    outdir = tmp_path / "outdir"
    outdir.mkdir()
    queue = queue_factory(count=2, capacity=2, root=outdir / jobs.QUEUE_NAME)
    first = dict(claim=queue.claim, args=queue.args)
    retarget(queue, "os-alias-2")
    second = dict(claim=queue.claim, args=queue.args)
    for index, worker in enumerate((first, second)):
        queue.claim, queue.args = worker["claim"], worker["args"]
        bind(queue, clock, process=proc(pid=5000 + index))
    clock.now += 1
    for index, worker in enumerate((first, second)):
        queue.claim, queue.args = worker["claim"], worker["args"]
        renew(queue, clock, expected=job_of(queue)["lease"]["deadline_unix"], process=proc(pid=5000 + index))
    clock.now += 1
    for index, worker in enumerate((first, second)):
        queue.claim, queue.args = worker["claim"], worker["args"]
        stop(queue, clock, sequence=3, process=proc(pid=5000 + index))
        write_response(queue)
        jobs.complete(queue.root, **legacy_args(queue))
    jobs.assemble(queue.root)
    state = stored(queue)
    assert state["metrics"]["peak_concurrency"] == 2 and state["metrics"]["peak_recorded_concurrency"] == 2
    assert all(label.startswith("os-process:") for label in state["metrics"]["model_workers"])
    assert len(state["metrics"]["model_workers"]) == 2
    assert not any("agent_name" in event for event in state["events"])
    assert b"native" not in state_bytes(queue)
    response_sha = sha256((queue.root / "response.json").read_bytes()).hexdigest()
    host_jobs = vendor_classification._job_apply_basis(outdir, {"response_sha256": response_sha})
    assert host_jobs["route"] == "host_jobs" and host_jobs["actual_model_workers"] == 2
    assert host_jobs["host_capability"]["adapter_id"].startswith("os-process-once-v1:")
    assert host_jobs["metrics"]["topology"] == "coordinator_owned_os_processes"
    assert host_jobs["metrics"]["concurrency_basis"] == "observed_os_process_alive_to_exit_intervals"
    assert "native" not in json.dumps(host_jobs)


def test_cli_exposes_process_operations_single_and_serve(queue_factory, clock, monkeypatch, capsys):
    for command in ("bind_os_process", "renew_os_process", "os_process_exit", "retire_os_process_result",
                    "extend_provider_allowance"):
        assert cli.COMMANDS[command] is getattr(jobs, command)
    queue = queue_factory()
    request = dict(queue.args, receipt=os_receipt(clock, CREATED), attempt_cap_seconds=CAP)
    assert cli.main(["bind_os_process", "--queue", str(queue.root), "--json", json.dumps(request)]) == 0
    bound = json.loads(capsys.readouterr().out)
    assert bound["status"] == "leased" and bound["proof_kind"] == "os_process_once"
    clock.now += 1
    requests = [
        dict(id="alive", command="renew_os_process",
             request=dict(queue.args, receipt=os_receipt(clock, ALIVE, sequence=2),
                          expected_deadline_unix=queue.claim["deadline_unix"])),
        dict(id="exit", command="os_process_exit",
             request=dict(queue.args, receipt=os_receipt(clock, exited(), sequence=3))),
        dict(id="retire", command="retire_os_process_result", request=dict(queue.args)),
    ]
    stdin = SimpleNamespace(buffer=io.BytesIO(b"".join(jobs._bytes(item).replace(b"\n", b"") + b"\n"
                                                       for item in requests)))
    stdout = io.StringIO()
    monkeypatch.setattr(cli.sys, "stdin", stdin)
    monkeypatch.setattr(cli.sys, "stdout", stdout)
    assert cli.serve(queue.root) == 0
    outputs = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert outputs[0]["id"] == "alive" and outputs[0]["result"]["status"] == "running"
    assert outputs[1]["result"]["result_admitted"] is True and outputs[1]["result"]["status"] == "returned"
    assert outputs[2]["id"] == "retire" and outputs[2]["result"]["retired"] is True


# ---- byte compatibility of the existing routes ----

GOLDEN_ADAPTERS = (NATIVE_ADAPTER, "native-host", "codex-app-server-v1", "synthetic-legacy")
# Digests of normalized queue artifacts produced by the base revision (0eb67ba) for the
# same deterministic sequences; any persisted-byte change on an existing route fails here.
# Re-pinned for editorial_revision 20261030.1: replay with the old canonical prompt
# reproduces every previous digest exactly. Only canonical/claim prompt bytes and their
# authenticated prompt, session, schema and response hashes change; all result fields,
# source artifacts and remaining protocol-state leaves stay identical.
GOLDEN_DIGESTS = {
    NATIVE_ADAPTER: "e0d46836c3cb6a5cf5ba6f3e66915be35b6fdd8053f07b78eee5101a29dbf9b7",
    "native-host": "9cde3f48637579c4ed0b293043a7305152bd406338c844cdcb9ab4bba6fc134f",
    "codex-app-server-v1": "098a7b169bd3120cf5150074020f80f0eefa9eb3882f3a9366c3042cae53b486",
    "synthetic-legacy": "f5f4c1a5917be3c99b556f46ee9340f72eca653eaf994c283f4651ee888cbdf1",
}


def _golden_claim(root, worker_id):
    claim = jobs.claim(root, worker_id=worker_id)
    args = {key: claim[key] for key in ("job_id", "lease_id", "session_sha256", "attempt", "packet_sha256")}
    return SimpleNamespace(root=root, claim=claim, args=dict(args, worker_id=worker_id),
                           legacy=dict(job_id=claim["job_id"], lease_id=claim["lease_id"], worker_id=worker_id))


def _golden_refused(call, *args, **kwargs):
    try:
        call(*args, **kwargs)
    except jobs.JobProtocolError:
        return
    raise AssertionError("expected a refusal")


def _golden_legacy(root, clock):
    first, second, third = (_golden_claim(root, "golden-%d" % index) for index in (1, 2, 3))
    clock.now += 1
    jobs.started(root, **first.legacy, observation_kind="host_turn_started")
    clock.now += 1
    write_response(first)
    jobs.ended(root, **first.legacy, observation_kind="host_turn_ended")
    jobs.check(root, **first.legacy)
    jobs.complete(root, **first.legacy)
    clock.now += 1
    jobs.started(root, **second.legacy)
    clock.now += 1
    jobs.fail(root, **second.legacy, stopped=True, reason="worker_cancelled")
    clock.now += 1
    jobs.fail(root, **third.legacy, stopped=True, reason="worker_unavailable")
    _golden_refused(jobs.started, root, **third.legacy)
    retry = _golden_claim(root, "golden-4")
    clock.now += 1
    jobs.started(root, **retry.legacy)
    clock.now += 1
    write_response(retry)
    jobs.ended(root, **retry.legacy, tokens=10, cost=0.5, model="synthetic-model")
    jobs.complete(root, **retry.legacy)
    last = _golden_claim(root, "golden-5")
    clock.now = last.claim["deadline_unix"]
    jobs.snapshot(root)
    jobs.fail(root, **last.legacy, stopped=True)


def _golden_native(root, clock):
    def created(name):
        return host_receipt(clock, creation=True, name=name)

    first, second, third = (_golden_claim(root, "golden-%d" % index) for index in (1, 2, 3))
    jobs.bind_native_task(root, **first.args, receipt=created("/root/golden_one"))
    _golden_refused(jobs.started, root, **first.legacy)
    clock.now += 1
    jobs.renew_native_task(root, **first.args, receipt=host_receipt(clock, sequence=2, name="/root/golden_one"),
                           expected_deadline_unix=first.claim["deadline_unix"])
    clock.now += 1
    jobs.native_task_terminal(root, **first.args, receipt=host_receipt(
        clock, sequence=3, name="/root/golden_one", status={"completed": None}))
    write_response(first)
    jobs.complete(root, **first.legacy)
    jobs.bind_native_task(root, **second.args, receipt=created("/root/golden_two"))
    clock.now += 1
    jobs.native_task_terminal(root, **second.args, accept_result=False, receipt=host_receipt(
        clock, sequence=2, name="/root/golden_two", status={"completed": None}))
    clock.now += 1
    jobs.fail(root, **third.legacy, stopped=True, reason="worker_unavailable")
    retry = _golden_claim(root, "golden-4")
    jobs.bind_native_task(root, **retry.args, receipt=created("/root/golden_four"))
    clock.now += 1
    jobs.native_task_terminal(root, **retry.args, receipt=host_receipt(
        clock, sequence=2, name="/root/golden_four", status={"completed": None}))
    write_response(retry)
    jobs.complete(root, **retry.legacy)
    last = _golden_claim(root, "golden-5")
    jobs.bind_native_task(root, **last.args, receipt=created("/root/golden_five"))
    clock.now = last.claim["deadline_unix"]
    jobs.snapshot(root)
    jobs.native_task_terminal(root, **last.args, accept_result=False, receipt=host_receipt(
        clock, sequence=2, name="/root/golden_five", status={"completed": None}))


def _golden_artifacts(root):
    marker = str(root).encode("utf-8")
    files = {str(path.relative_to(root)): path.read_bytes().replace(marker, b"<ROOT>")
             for path in sorted(root.rglob("*")) if path.is_file() and path.name != WRITER_CLAIM_NAME}
    state = json.loads(files["state.json"])
    for event in state["events"]:
        if "validation_seconds" in event:
            event["validation_seconds"] = 0
    for job in state["jobs"]:
        for attempt in job["attempts"]:
            if attempt.get("worker_contract") is not None:
                name = "workers/%s/%s/prompt.xml" % (job["job_id"], attempt["lease_id"])
                attempt["worker_contract"]["prompt_sha256"] = sha256(files[name]).hexdigest()
    files["state.json"] = jobs._bytes(state)
    return {name: sha256(payload).hexdigest() for name, payload in files.items()}


@pytest.mark.parametrize("adapter", GOLDEN_ADAPTERS)
def test_existing_routes_keep_persisted_bytes(tmp_path, clock, monkeypatch, adapter):
    lease_ids = iter(range(1, 100))
    monkeypatch.setattr(jobs.uuid, "uuid4", lambda: SimpleNamespace(hex="%032x" % next(lease_ids)))
    root = tmp_path / "golden"
    binding = binding_for(clock)
    jobs.create(root, binding, requested_workers=3, lease_seconds=120)
    records = [receipt(count=3)]
    document = packet(records)
    freeze(root, binding, document, records)
    jobs.capability(root, adapter_id=adapter, model_subagents=True, capacity=3, available_workers=3)
    (_golden_native if adapter == NATIVE_ADAPTER else _golden_legacy)(root, clock)
    state = jobs._json(root / "state.json")
    assert state["status"] == "invalid" and state["invalid_reason"] == "worker_failed"
    assert [job["response_sha256"] is not None for job in state["jobs"][:2]] == [True, True]
    assert [len(job["attempts"]) for job in state["jobs"]] == [1, 2, 2]
    artifacts = _golden_artifacts(root)
    digest = sha256(json.dumps(artifacts, sort_keys=True).encode("utf-8")).hexdigest()
    assert digest == GOLDEN_DIGESTS[adapter], (adapter, digest)


# ---- provider-unavailable suspensions (this route only) ----

def refused(code=1, signal=None, group_empty=True):
    return dict(exited(code, signal, group_empty), cause="provider_unavailable")


def identity(index):
    return proc(pid=6000 + index, ticks=900 + index)


def suspend(queue, clock, index, *, renewed=False):
    """One assignment the provider refused: bind, optional alive, attested exit, no admission."""
    bind(queue, clock, process=identity(index))
    clock.now += 1
    sequence = 2
    if renewed:
        renew(queue, clock, process=identity(index))
        sequence = 3
    clock.now += 1
    ack, _ = stop(queue, clock, sequence=sequence, observation=refused(), accept_result=False,
                  process=identity(index))
    return ack


def events_of(queue, kind):
    return [event for event in stored(queue)["events"] if event["kind"] == kind]


def test_provider_refusal_requeues_without_spending_an_attempt(queue_factory, clock):
    queue = queue_factory()
    ack = suspend(queue, clock, 0, renewed=True)
    assert ack["result_admitted"] is False and ack["status"] == "queued"
    job = job_of(queue)
    attempt = job["attempts"][0]
    assert job["provider_suspensions"] == 1 and job["attempt"] == 1
    assert attempt["outcome"] == "provider_unavailable"
    assert attempt["stop_confirmed_unix"] == attempt["host_turn_end_unix"] == clock.now
    assert attempt["os_process"]["terminal"]["observation"] == refused()
    assert not jobs._pending_worker(job) and job["cancellation_pending"] is False
    assert [event["suspensions"] for event in events_of(queue, "worker_provider_unavailable")] == [1]
    assert events_of(queue, "worker_failed") == []
    # max_attempts is 2: two further suspensions still leave the job claimable.
    assert retarget(queue, "os-alias-2")["attempt"] == 2
    suspend(queue, clock, 1)
    assert retarget(queue, "os-alias-3")["attempt"] == 3
    bind(queue, clock, process=identity(2))
    clock.now += 1
    stop(queue, clock, process=identity(2))
    write_response(queue)
    assert jobs.complete(queue.root, **legacy_args(queue))["status"] == "completed"
    assert len(jobs.assemble(queue.root)["results"]) == 1


def test_provider_refusals_hold_the_job_at_the_exact_bound(queue_factory, clock, boot):
    process = importlib.import_module(PROCESS_MODULE)
    bound = process.MAX_PROVIDER_SUSPENSIONS
    queue = queue_factory(count=2)
    for index in range(bound):
        assert queue.args["job_id"] == "job-0001" and queue.args["attempt"] == index + 1
        assert suspend(queue, clock, index, renewed=index % 2 == 0)["status"] == "queued"
        assert job_of(queue)["provider_suspensions"] == index + 1
        state = stored(queue)
        assert state["status"] != "invalid" and state.get("invalid_reason") is None
        retarget(queue, "os-alias-%d" % (index + 2))
    # At the bound the queue offers the other job, never the held one.
    assert queue.args["job_id"] == "job-0002" and queue.args["attempt"] == 1
    bind(queue, clock, process=identity(bound))
    clock.now += 1
    stop(queue, clock, process=identity(bound))
    write_response(queue)
    jobs.complete(queue.root, **legacy_args(queue))
    held = stored(queue)["jobs"][0]
    assert held["status"] == "queued" and held["provider_suspensions"] == bound
    assert held["attempt"] == bound and len(held["attempts"]) == bound
    # Beyond the bound: repeated claims, a restarted coordinator of the same epoch and new
    # aliases never offer it again; nothing is spent, failed or invalidated meanwhile.
    for retry in range(3):
        jobs.capability(queue.root, adapter_id=ADAPTER, model_subagents=True, capacity=1, available_workers=1)
        before = state_bytes(queue)
        assert jobs.claim(queue.root, worker_id="os-retry-%d" % retry) is None
        assert state_bytes(queue) == before
    snapshot = jobs.snapshot(queue.root)
    assert [job["status"] for job in snapshot["jobs"]] == ["queued", "completed"]
    assert snapshot["status"] != "invalid" and snapshot.get("invalid_reason") is None
    assert events_of(queue, "worker_failed") == [] and events_of(queue, "invalidated") == []
    assert len(events_of(queue, "worker_provider_unavailable")) == bound
    with pytest.raises(jobs.JobProtocolError):
        jobs.assemble(queue.root)
    assert stored(queue)["jobs"][0] == held
    # Other routes never consult the bound.
    assert process.claimable({"capability": {"adapter_id": NATIVE_ADAPTER}}, held) is True
    assert process.claimable(stored(queue), dict(held, provider_suspensions=bound - 1)) is True


def test_counted_failures_keep_their_disposition_around_suspensions(queue_factory, clock):
    queue = queue_factory(count=2)
    for index in range(3):
        suspend(queue, clock, index)
        retarget(queue, "os-alias-s%d" % index)
    bind(queue, clock, process=identity(3))
    clock.now += 1
    ack, _ = stop(queue, clock, observation=exited(1), process=identity(3))
    assert ack["status"] == "queued" and job_of(queue)["attempts"][-1]["outcome"] == "worker_failed"
    assert retarget(queue, "os-alias-f1")["attempt"] == 5
    suspend(queue, clock, 4)
    retarget(queue, "os-alias-f2")
    assert queue.args["attempt"] == 6
    bind(queue, clock, process=identity(5))
    clock.now += 1
    ack, _ = stop(queue, clock, observation=exited(None, 9), process=identity(5))
    # The second counted failure of max_attempts=2 fails the job and the frozen queue as before.
    assert ack["status"] == "invalid"
    assert [event["reason"] for event in events_of(queue, "worker_failed")] == ["worker_failed"] * 2
    assert [event["reason"] for event in events_of(queue, "invalidated")] == ["worker_failed"]
    state = stored(queue)
    assert state["status"] == "invalid" and state["invalid_reason"] == "worker_failed"
    assert state["jobs"][0]["provider_suspensions"] == 4
    assert [attempt["outcome"] for attempt in state["jobs"][0]["attempts"]] == [
        "provider_unavailable"] * 3 + ["worker_failed", "provider_unavailable", "worker_failed"]


@pytest.mark.parametrize("observation,accept_result,reason", [
    (refused(), True, "process_cause_not_admissible"),
    (refused(0), True, "process_cause_not_admissible"),
    (refused(group_empty=False), False, "process_group_not_empty"),
    (dict(exited(1), cause="quota"), False, "invalid_process_observation"),
    (dict(exited(1), cause="Provider_Unavailable"), False, "invalid_process_observation"),
    (dict(exited(1), cause=None), False, "invalid_process_observation"),
    (dict(exited(1), cause=True), False, "invalid_process_observation"),
    (dict(exited(1), cause=["provider_unavailable"]), False, "invalid_process_observation"),
    (dict(refused(), extra=1), False, "invalid_process_observation"),
    (dict(absent("identity_gone"), cause="provider_unavailable"), False, "invalid_process_observation"),
    (dict(absent("boot_changed"), cause="provider_unavailable"), False, "invalid_process_observation"),
])
def test_forged_or_misplaced_provider_causes_refuse_without_mutation(queue_factory, clock, observation,
                                                                    accept_result, reason):
    queue = queue_factory(count=2)
    bind(queue, clock)
    clock.now += 1
    write_response(queue)
    assert_refused_unchanged(queue, reason, stop, queue, clock, observation=observation,
                             accept_result=accept_result)
    assert jobs.claim(queue.root, worker_id="os-alias-2") is None


def test_provider_cause_is_refused_on_bind_renew_and_legacy_operations(queue_factory, clock):
    queue = queue_factory()
    supplied = os_receipt(clock, dict(CREATED, cause="provider_unavailable"))
    assert_refused_unchanged(queue, "invalid_process_observation", jobs.bind_os_process, queue.root,
                             **queue.args, receipt=supplied, attempt_cap_seconds=CAP)
    assert_refused_unchanged(queue, "invalid_protocol", jobs.fail, queue.root, **legacy_args(queue),
                             stopped=True, reason="provider_unavailable")
    bind(queue, clock)
    clock.now += 1
    supplied = os_receipt(clock, dict(ALIVE, cause="provider_unavailable"), sequence=2)
    assert_refused_unchanged(queue, "invalid_process_observation", jobs.renew_os_process, queue.root,
                             **queue.args, receipt=supplied, expected_deadline_unix=queue.claim["deadline_unix"])
    for adapter in (NATIVE_ADAPTER, "native-host", "synthetic-legacy"):
        other = queue_factory(adapter_id=adapter)
        assert_refused_unchanged(other, "invalid_protocol", jobs.fail, other.root, **legacy_args(other),
                                 stopped=True, reason="provider_unavailable")


@pytest.mark.parametrize("disposition", ["cancelled", "superseded", "lease_snapshot", "lease_elapsed", "global"])
def test_disposition_wins_over_a_provider_cause(queue_factory, clock, disposition):
    queue = queue_factory(count=2, global_seconds=600 if disposition == "global" else None)
    bind(queue, clock)
    clock.now += 1
    ack, _ = renew(queue, clock)
    if disposition == "cancelled":
        jobs.invalidate(queue.root, "cancelled")
    elif disposition == "superseded":
        state = stored(queue)
        state["jobs"][0].update(status="superseded", cancellation_pending=True)
        jobs._save(queue.root, state)
    elif disposition == "lease_snapshot":
        clock.now = ack["deadline_unix"]
        jobs.snapshot(queue.root)
    elif disposition == "lease_elapsed":
        clock.now = ack["deadline_unix"]  # No snapshot: the persisted status is still running.
        assert stored(queue)["jobs"][0]["status"] == "running"
    else:
        clock.now = queue.binding["deadline_unix"]
    clock.now += 0.001
    stopped, _ = stop(queue, clock, sequence=3, observation=refused(), accept_result=False)
    assert stopped["result_admitted"] is False
    job = stored(queue)["jobs"][0]
    assert "provider_suspensions" not in job and job["attempts"][0]["outcome"] == "worker_cancelled"
    assert events_of(queue, "worker_provider_unavailable") == []
    assert job["status"] == {"cancelled": "invalid", "superseded": "superseded", "lease_snapshot": "queued",
                             "lease_elapsed": "queued", "global": "invalid"}[disposition]


def test_provider_suspension_replays_and_never_decides_again(queue_factory, clock):
    queue = queue_factory(count=2)
    bind(queue, clock)
    clock.now += 1
    ack, supplied = stop(queue, clock, observation=refused(), accept_result=False)
    recorded = stored(queue)
    clock.now += 30
    before = state_bytes(queue)
    assert jobs.os_process_exit(queue.root, **queue.args, receipt=supplied, accept_result=False) == ack
    assert state_bytes(queue) == before
    assert_refused_unchanged(queue, "process_cause_not_admissible", jobs.os_process_exit, queue.root,
                             **queue.args, receipt=supplied, accept_result=True)
    # A new fresh observation of the same exit returns the recorded decision only.
    assert stop(queue, clock, sequence=3, observation=refused(), accept_result=False)[0] == dict(ack, sequence=3)
    for observation in (exited(1), refused(2), refused(None, 15)):
        assert_refused_unchanged(queue, "process_terminal_recorded", stop, queue, clock, sequence=4,
                                 observation=observation, accept_result=False)
    assert_refused_unchanged(queue, "stale_process_sequence", jobs.os_process_exit, queue.root,
                             **queue.args, receipt=supplied, accept_result=False)
    job = stored(queue)["jobs"][0]
    assert job["provider_suspensions"] == 1 and job["status"] == "queued"
    assert len(events_of(queue, "worker_provider_unavailable")) == 1
    assert {key: value for key, value in job.items() if key != "attempts"} == {
        key: value for key, value in recorded["jobs"][0].items() if key != "attempts"}
    # A counted failure cannot be turned into a suspension by a later caused observation.
    retarget(queue, "os-alias-2")
    bind(queue, clock, process=identity(1))
    clock.now += 1
    stop(queue, clock, observation=exited(1), process=identity(1))
    assert_refused_unchanged(queue, "process_terminal_recorded", stop, queue, clock, sequence=3,
                             observation=refused(), accept_result=False, process=identity(1))
    assert stored(queue)["jobs"][0]["provider_suspensions"] == 1
    # The old attempt's receipt cannot reach the new assignment.
    old = dict(queue.args, lease_id=recorded["jobs"][0]["attempts"][0]["lease_id"], attempt=1)
    with pytest.raises(jobs.JobProtocolError):
        jobs.os_process_exit(queue.root, **old, receipt=supplied, accept_result=False)


# ---- administrator-authorized provider allowance extension ----

GRANT = "0123456789abcdef0123456789abcdef"


def hold(queue, clock, *, start=0):
    """Suspend the claimed job until it is held; returns the next free identity index."""
    process = importlib.import_module(PROCESS_MODULE)
    index = start
    while True:
        suspend(queue, clock, index)
        index += 1
        job = job_of(queue)
        if job["provider_suspensions"] >= process.allowance(job):
            return index
        retarget(queue, "os-alias-h%d" % index)


def grant(queue, *, grant_id=GRANT, of="job-0001", **overrides):
    """The request a page would bind to the current durable state of job `of`, then overrides."""
    state = stored(queue)
    job = next(item for item in state["jobs"] if item["job_id"] == of)
    request = dict(job_id=of, session_sha256=state["session_sha256"], packet_sha256=job["packet_sha256"],
                   adapter_id=state["capability"]["adapter_id"], expected_attempt=job["attempt"],
                   expected_suspensions=job.get("provider_suspensions", 0),
                   expected_grants=len(job.get("provider_grants", [])), grant_id=grant_id)
    request.update(overrides)
    return jobs.extend_provider_allowance(queue.root, **request)


def test_a_grant_extends_one_held_job_without_resetting_anything(queue_factory, clock):
    process = importlib.import_module(PROCESS_MODULE)
    bound = process.MAX_PROVIDER_SUSPENSIONS
    queue = queue_factory()
    hold(queue, clock)
    held = job_of(queue)
    assert held["provider_suspensions"] == bound and jobs.claim(queue.root, worker_id="os-before-grant") is None
    ack = grant(queue)
    assert ack == dict(job_id="job-0001", grant_id=GRANT, status="queued", provider_suspensions=bound,
                       allowance_after=2 * bound, grants=1, replayed=False)
    job = job_of(queue)
    assert {key: value for key, value in job.items() if key != "provider_grants"} == held
    [record] = job["provider_grants"]
    assert record["request"] == dict(attempt=bound, suspensions=bound, grants=0)
    assert (record["allowance_before"], record["allowance_after"]) == (bound, 2 * bound)
    [event] = events_of(queue, "provider_allowance_extended")
    assert (event["job_id"], event["grant_id"], event["suspensions"], event["allowance"]) == (
        "job-0001", GRANT, bound, 2 * bound)
    # A double click, a lost ACK or a restarted coordinator replays the same grant: no second one.
    jobs.capability(queue.root, adapter_id=ADAPTER, model_subagents=True, capacity=1, available_workers=1)
    before = state_bytes(queue)
    assert grant(queue, expected_grants=0) == dict(ack, replayed=True) and state_bytes(queue) == before
    # The released job resumes at its next attempt number; a later success completes normally.
    assert retarget(queue, "os-after-grant")["attempt"] == bound + 1
    bind(queue, clock, process=identity(99))
    clock.now += 1
    stop(queue, clock, process=identity(99))
    write_response(queue)
    assert jobs.complete(queue.root, **legacy_args(queue))["status"] == "completed"
    assert grant(queue, expected_grants=0, expected_attempt=bound) == dict(ack, status="completed", replayed=True)
    assert len(jobs.assemble(queue.root)["results"]) == 1
    assert len(events_of(queue, "provider_allowance_extended")) == 1


def test_grants_are_bounded_and_further_refusals_hold_again(queue_factory, clock):
    process = importlib.import_module(PROCESS_MODULE)
    bound, grants = process.MAX_PROVIDER_SUSPENSIONS, process.MAX_PROVIDER_GRANTS
    queue = queue_factory()
    index = hold(queue, clock)
    for number in range(grants):
        assert grant(queue, grant_id="%032x" % (number + 1))["allowance_after"] == bound * (number + 2)
        retarget(queue, "os-alias-g%d" % number)
        index = hold(queue, clock, start=index)
        assert job_of(queue)["provider_suspensions"] == bound * (number + 2)
    assert jobs.claim(queue.root, worker_id="os-exhausted") is None
    assert_refused_unchanged(queue, "provider_grants_exhausted", grant, queue, grant_id="f" * 32)
    state = stored(queue)
    assert state["status"] != "invalid" and state["jobs"][0]["status"] == "queued"
    assert len(state["jobs"][0]["provider_grants"]) == grants and events_of(queue, "worker_failed") == []


def test_grants_refuse_stale_competing_or_foreign_requests_without_mutation(queue_factory, clock):
    queue = queue_factory(count=2)
    # Not held yet: nine suspensions.
    process = importlib.import_module(PROCESS_MODULE)
    for index in range(process.MAX_PROVIDER_SUSPENSIONS - 1):
        suspend(queue, clock, index)
        retarget(queue, "os-alias-n%d" % index)
    assert queue.args["job_id"] == "job-0001"
    assert_refused_unchanged(queue, "provider_grant_not_held", grant, queue)  # leased now
    jobs.fail(queue.root, **legacy_args(queue), stopped=True, reason="worker_unavailable")  # unbound release
    assert_refused_unchanged(queue, "provider_grant_not_held", grant, queue)  # queued, below the allowance
    retarget(queue, "os-alias-last")
    suspend(queue, clock, 50)
    retarget(queue, "os-alias-other")  # the held job is skipped: job-0002 is leased meanwhile
    assert queue.args["job_id"] == "job-0002"
    held = job_of(SimpleNamespace(root=queue.root, args={"job_id": "job-0001"}))
    for overrides, error in [
            (dict(expected_suspensions=held["provider_suspensions"] - 1), "stale_provider_grant"),
            (dict(expected_attempt=held["attempt"] + 1), "stale_provider_grant"),
            (dict(expected_grants=1), "stale_provider_grant"),
            (dict(session_sha256="0" * 64), "stale_provider_grant"),
            (dict(packet_sha256="0" * 64), "stale_provider_grant"),
            (dict(adapter_id="os-process-once-v1:svc-other-job"), "adapter_changed"),
            (dict(job_id="job-9999"), "unknown_job"),
            (dict(grant_id="G" * 32), "invalid_provider_grant"),
            (dict(grant_id="a" * 31), "invalid_provider_grant"),
            (dict(grant_id=None), "invalid_provider_grant"),
            (dict(expected_grants=True), "invalid_provider_grant"),
            (dict(expected_suspensions=-1), "invalid_provider_grant"),
            (dict(job_id="job-0002"), "stale_provider_grant")]:
        assert_refused_unchanged(queue, error, grant, queue, **overrides)
    ack = grant(queue)
    # A competing administrator with another grant id: the job is no longer held at that state.
    assert_refused_unchanged(queue, "stale_provider_grant", grant, queue, grant_id="b" * 32, expected_grants=0)
    assert_refused_unchanged(queue, "provider_grant_not_held", grant, queue, grant_id="b" * 32)
    # The same grant id with another request is not a replay.
    assert_refused_unchanged(queue, "provider_grant_changed", grant, queue, expected_grants=1)
    assert grant(queue, expected_grants=0) == dict(ack, replayed=True)


@pytest.mark.parametrize("disposition", ["cancelled", "superseded", "expired", "legacy"])
def test_grants_never_resurrect_invalid_superseded_expired_or_other_routes(queue_factory, clock, disposition):
    if disposition == "legacy":
        other = queue_factory(adapter_id=NATIVE_ADAPTER)
        assert_refused_unchanged(other, "process_adapter_required", grant, other, adapter_id=NATIVE_ADAPTER)
        return
    queue = queue_factory(global_seconds=3600 if disposition == "expired" else None)
    hold(queue, clock)
    if disposition == "cancelled":
        jobs.invalidate(queue.root, "cancelled")
        error = "queue_invalid"
    elif disposition == "superseded":
        state = stored(queue)
        state["jobs"][0]["status"] = "superseded"
        jobs._save(queue.root, state)
        error = "provider_grant_not_held"
    else:
        clock.now = queue.binding["deadline_unix"] + 1
        error = "queue_invalid"
    with pytest.raises(jobs.JobProtocolError, match=error):
        grant(queue)
    assert "provider_grants" not in stored(queue)["jobs"][0]
    assert events_of(queue, "provider_allowance_extended") == []


def test_a_grant_rechecks_the_packet_bytes(queue_factory, clock):
    queue = queue_factory()
    hold(queue, clock)
    packet_path = queue.root / "packets" / "job-0001.json"
    packet_path.write_bytes(packet_path.read_bytes() + b" ")
    assert_refused_unchanged(queue, "packet_changed", grant, queue)
    assert "provider_grants" not in job_of(queue)


# ---- precise retry feedback for rejected network citations (this route only) ----

FRAGMENT = slice(60, 109)  # a genuine 49-character same-row path substring, as in the incident


def pbn_records(length=178):
    """Three distinct roots repeating one URL-promotion path with compatible same-row metadata."""
    record = receipt(count=3)
    for row in record["rows"]:
        url = "https://" + row["fields"]["root_name_source"] + promotion_path(length)
        row["fields"].update(url_from=url, page_type_source="/Article/Story", page_category_source=SEO)
        row["context"]["url_from"] = row["context"]["record_identity"]["url_from"] = url
    return [record]


def write_pbn_response(queue, *, complete_path):
    shard = jobs.decode(jobs._read(Path(queue.claim["packet_path"]), jobs.MAX_JOB_BYTES))
    results = []
    for donor in shard["donors"]:
        [family] = policy.families_for_donors(shard["network_families"], [donor["donor_id"]])
        row = policy._qualified_rows(donor, family)[0]
        path = promotion_path(178)
        refs = [dict(row_id=row["row_id"], field="url_from", quote=path if complete_path else path[FRAGMENT])]
        refs += [dict(row_id=row["row_id"], field=name, quote=value) for name, value in policy._page_context(row)]
        results.append(dict(donor_id=donor["donor_id"], category="pbn", confidence="low",
                            reason="Synthetic optional low-confidence network hypothesis.", evidence_refs=refs,
                            network_refs=[dict(family_id=family["family_id"], summary_sha256=family["summary_sha256"])]))
    value = dict(contract=jobs.SHARD_CONTRACT, session_sha256=queue.claim["session_sha256"],
                 job_id=queue.claim["job_id"], lease_id=queue.claim["lease_id"], attempt=queue.claim["attempt"],
                 packet_sha256=queue.claim["packet_sha256"], results=results)
    jobs._new(Path(queue.claim["response_path"]), jobs._bytes(value))
    return shard


def pbn_attempt(queue, clock, index, *, complete_path):
    """One bound, cleanly exited, admitted attempt; then canonical complete or retirement."""
    bind(queue, clock, process=identity(index))
    clock.now += 1
    shard = write_pbn_response(queue, complete_path=complete_path)
    stop(queue, clock, process=identity(index))
    if complete_path:
        return jobs.complete(queue.root, **legacy_args(queue)), shard
    with pytest.raises(jobs.JobProtocolError, match="invalid_shard_response"):
        jobs.complete(queue.root, **legacy_args(queue))
    return retire(queue), shard


def assert_source_free(value):
    serialized = json.dumps(value, sort_keys=True)
    path = promotion_path(178)
    for text in (path, path[FRAGMENT], path[1:20], "donor-0", ".example", SEO, "backlink"):
        assert text not in serialized


def test_rejected_citations_feed_the_next_attempt_through_its_bound_contract(queue_factory, clock):
    queue = queue_factory(records=pbn_records())
    first_claim = queue.claim
    assert set(first_claim) == BASE_CLAIM_FIELDS | {"protocol_cwd", "check_argv", "complete_argv"}
    assert set(job_of(queue)["attempts"][0]["worker_contract"]) == {"prompt_sha256", "schema_sha256"}
    assert not (Path(first_claim["response_dir"]) / "retry-feedback.txt").exists()
    ack, shard = pbn_attempt(queue, clock, 0, complete_path=False)
    assert ack["retired"] is True and ack["status"] == "queued"
    first = job_of(queue)["attempts"][0]
    assert first["outcome"] == "malformed_response"
    record = first["retry_feedback"]
    assert record["contract"] == jobs.RETRY_FEEDBACK
    assert [entry["donor_id"] for entry in record["entries"]] == [donor["donor_id"] for donor in shard["donors"]]
    for entry, donor in zip(record["entries"], shard["donors"], strict=True):
        assert entry == dict(code="pbn_network_citation_incomplete", donor_id=donor["donor_id"],
                             family_id=shard["network_families"][0]["family_id"], row_id=donor["rows"][0]["row_id"],
                             missing_fields=["url_from"], required_path_chars=178)
    assert_source_free(record)
    claim = retarget(queue, "os-alias-2")
    assert claim["attempt"] == 2 and set(claim) == set(first_claim) | {"feedback_path", "previous_response_path",
                                                                       "previous_response_sha256"}
    feedback = Path(claim["feedback_path"])
    assert feedback.parent == Path(claim["response_dir"])
    second = job_of(queue)["attempts"][1]
    assert second["worker_contract"]["feedback_sha256"] == sha256(feedback.read_bytes()).hexdigest()
    assert "retry_feedback" not in second
    text = feedback.read_text("utf-8")
    assert "official check rejected the previous attempt (attempt 1)" in text
    assert "choose another supported category or Other" in text and "PBN is never required" in text
    assert text.count("178 characters long") == len(record["entries"])
    for entry in record["entries"]:
        assert entry["donor_id"] in text and entry["row_id"] in text and entry["family_id"] in text
    assert_source_free(text)
    ack, _ = pbn_attempt(queue, clock, 1, complete_path=True)
    assert ack["status"] == "completed"
    job = job_of(queue)
    assert job["status"] == "completed" and [a["outcome"] for a in job["attempts"]] == ["malformed_response", "completed"]
    assert stored(queue)["status"] == "frozen"


def test_still_fragmentary_second_attempt_fails_exactly_at_max_attempts(queue_factory, clock):
    queue = queue_factory(records=pbn_records())
    pbn_attempt(queue, clock, 0, complete_path=False)
    retarget(queue, "os-alias-2")
    ack, _ = pbn_attempt(queue, clock, 1, complete_path=False)
    assert ack["status"] == "invalid"  # failed, then invalidated with the whole queue
    state = stored(queue)
    job = job_of(queue)
    assert state["status"] == "invalid" and state["invalid_reason"] == "worker_failed"
    assert job["attempt"] == 2 and len(job["attempts"]) == 2
    assert [a["outcome"] for a in job["attempts"]] == ["malformed_response", "malformed_response"]
    assert job["attempts"][1]["retry_feedback"] == job["attempts"][0]["retry_feedback"]
    assert len(events_of(queue, "worker_failed")) == 2 and len(events_of(queue, "invalidated")) == 1
    with pytest.raises(jobs.JobProtocolError, match="queue_invalid"):
        jobs.claim(queue.root, worker_id="os-alias-3")


def test_changed_feedback_bytes_refuse_the_attempt(queue_factory, clock):
    queue = queue_factory(records=pbn_records())
    pbn_attempt(queue, clock, 0, complete_path=False)
    retarget(queue, "os-alias-2")
    feedback = Path(queue.claim["feedback_path"])
    feedback.write_bytes(feedback.read_bytes().replace(b"Other", b"PBN!!"))
    supplied = os_receipt(clock, CREATED, process=identity(1))
    assert_refused_unchanged(queue, "worker_contract_changed", jobs.bind_os_process, queue.root, **queue.args,
                             receipt=supplied, attempt_cap_seconds=CAP)


@pytest.mark.parametrize("operation", ["renew", "exit", "check", "complete"])
@pytest.mark.parametrize("change", ["edited", "deleted"])
def test_feedback_binding_is_rechecked_after_bind(queue_factory, clock, operation, change):
    queue = queue_factory(records=pbn_records())
    pbn_attempt(queue, clock, 0, complete_path=False)
    retarget(queue, "os-alias-2")
    bind(queue, clock, process=identity(1))
    clock.now += 1
    if operation in {"check", "complete"}:
        write_pbn_response(queue, complete_path=True)
        stop(queue, clock, process=identity(1))
    feedback = Path(queue.claim["feedback_path"])
    if change == "deleted":
        feedback.unlink()
    else:
        feedback.write_bytes(feedback.read_bytes() + b"x")
    calls = {"renew": lambda: renew(queue, clock, process=identity(1)),
             "exit": lambda: stop(queue, clock, process=identity(1)),
             "check": lambda: jobs.check(queue.root, **legacy_args(queue)),
             "complete": lambda: jobs.complete(queue.root, **legacy_args(queue))}
    # A missing bound file fails closed exactly like a missing per-attempt prompt.xml.
    expected = (jobs.JobProtocolError, {"match": "worker_contract_changed"}) if change == "edited" \
        else (FileNotFoundError, {})
    with pytest.raises(expected[0], **expected[1]):
        calls[operation]()
    assert job_of(queue)["status"] != "completed"


def test_retire_replay_keeps_the_recorded_feedback(queue_factory, clock):
    queue = queue_factory(records=pbn_records())
    ack, _ = pbn_attempt(queue, clock, 0, complete_path=False)
    before = state_bytes(queue)
    assert retire(queue) == ack
    assert state_bytes(queue) == before


def test_legacy_state_without_feedback_loads_and_retries_unchanged(queue_factory, clock):
    queue = queue_factory(records=pbn_records())
    pbn_attempt(queue, clock, 0, complete_path=False)
    state = stored(queue)
    state["jobs"][0]["attempts"][0].pop("retry_feedback")
    jobs._atomic(queue.root / "state.json", jobs._bytes(state))
    claim = retarget(queue, "os-alias-2")
    assert "feedback_path" not in claim
    assert set(job_of(queue)["attempts"][1]["worker_contract"]) == {"prompt_sha256", "schema_sha256"}
    assert not (Path(claim["response_dir"]) / "retry-feedback.txt").exists()
    assert pbn_attempt(queue, clock, 1, complete_path=True)[0]["status"] == "completed"


def test_unusable_response_records_only_the_coarse_code(queue_factory, clock):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 1
    stop(queue, clock)
    jobs._new(Path(queue.claim["response_path"]), b"{}\n")
    retire(queue)
    assert job_of(queue)["attempts"][0]["retry_feedback"] == dict(
        contract=jobs.RETRY_FEEDBACK, entries=[{"code": "response_rejected_other"}])
    text = Path(retarget(queue, "os-alias-2")["feedback_path"]).read_text("utf-8")
    assert "[response_rejected_other]" in text and "Citation rule" not in text and "Other" in text


def test_provider_suspension_neither_counts_nor_drops_the_feedback(queue_factory, clock):
    queue = queue_factory(records=pbn_records())
    pbn_attempt(queue, clock, 0, complete_path=False)
    retarget(queue, "os-alias-2")
    assert suspend(queue, clock, 1)["status"] == "queued"
    job = job_of(queue)
    assert job["provider_suspensions"] == 1 and job["status"] == "queued"
    assert "retry_feedback" not in job["attempts"][1]
    claim = retarget(queue, "os-alias-3")
    assert claim["attempt"] == 3
    assert "previous attempt (attempt 1)" in Path(claim["feedback_path"]).read_text("utf-8")
    ack, _ = pbn_attempt(queue, clock, 2, complete_path=False)
    assert ack["status"] == "invalid" and stored(queue)["invalid_reason"] == "worker_failed"
    assert len(events_of(queue, "worker_provider_unavailable")) == 1 and len(events_of(queue, "worker_failed")) == 2


@pytest.mark.parametrize("field,value", [("missing_fields", ["https://donor-00.example/a-copied-path"]),
                                         ("row_id", "r:not-a-packet-identifier"), ("code", "free_text")])
def test_forged_feedback_records_are_never_rendered(queue_factory, clock, field, value):
    queue = queue_factory(records=pbn_records())
    pbn_attempt(queue, clock, 0, complete_path=False)
    state = stored(queue)
    state["jobs"][0]["attempts"][0]["retry_feedback"]["entries"][0][field] = value
    jobs._atomic(queue.root / "state.json", jobs._bytes(state))
    assert_refused_unchanged(queue, "invalid_retry_feedback", jobs.claim, queue.root, worker_id="os-alias-2")
