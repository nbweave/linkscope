"""Synthetic native host receipts and exact processing-clock lease boundaries."""

from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from linkscope.pipeline import _vendor_classification_jobs as jobs
from linkscope.pipeline import _vendor_classification_job_cli as cli
from tests.test_vendor_classification_jobs import packet, receipt


NAME = "/root/synthetic_native_task"
EPOCH = "synthetic-coordinator-epoch"
RECEIPT = {"id": "vendor-native-task-receipt", "version": 1}


@pytest.fixture
def clock(monkeypatch):
    value = SimpleNamespace(now=1_800_000_000.0)
    monkeypatch.setattr(jobs.time, "time", lambda: value.now)
    return value


@pytest.fixture
def queue_factory(tmp_path, clock):
    sequence = 0

    def build(*, count=1, lease_seconds=120, global_seconds=None, adapter_id=None):
        nonlocal sequence
        sequence += 1
        root = tmp_path / ("queue-%s" % sequence)
        prompt = jobs._ROOT / "docs/contracts/vendor-classification-prompt-v1.xml"
        schema = jobs._ROOT / "design/schemas/vendor-classification-response.schema.json"
        binding = dict(invocation_id="synthetic-native", collection_run_id="synthetic-jobs",
                       profile_id="vendor-context-v1", profile_sha256="a" * 64,
                       manifest_fingerprint="synthetic-manifest", run_start_sha256="b" * 64,
                       started_unix=clock.now - 1,
                       deadline_unix=None if global_seconds is None else clock.now + global_seconds,
                       country="US", taxonomy="b501", prompt_sha256=sha256(prompt.read_bytes()).hexdigest(),
                       schema_sha256=sha256(schema.read_bytes()).hexdigest())
        jobs.create(root, binding, requested_workers=2, lease_seconds=lease_seconds)
        records = [receipt(count=count)]
        document = packet(records)
        baseline = {"donors": [dict(subject_domain=row["subject_domain"], donor_domain=row["donor_domain"],
                                    all_categories=["other"]) for row in document["donors"]]}
        identity = {key: value for key, value in binding.items() if key not in
                    {"collection_run_id", "country", "taxonomy", "profile_id", "profile_sha256"}}
        identity.update(contract=document["contract"], run_id="synthetic-jobs", raw_sha256="c" * 64,
                        context_sha256="d" * 64, baseline_sha256="e" * 64,
                        packet_sha256=sha256(jobs._bytes(document)).hexdigest())
        jobs.freeze(root, document, identity, records, baseline)
        jobs.capability(root, adapter_id=adapter_id or "native-task-once-v1:" + EPOCH, model_subagents=True,
                        capacity=1, available_workers=1)
        claim = jobs.claim(root, worker_id="native-alias-1")
        args = {key: claim[key] for key in ("job_id", "lease_id", "session_sha256", "attempt", "packet_sha256")}
        args["worker_id"] = "native-alias-1"
        return SimpleNamespace(root=root, binding=binding, claim=claim, args=args, document=document)

    return build


def host_receipt(clock, *, creation=False, sequence=1, name=NAME, status="running", epoch=EPOCH):
    result = {"agent_name": name} if creation else {"agents": [{"agent_name": name, "agent_status": status}]}
    return dict(contract=deepcopy(RECEIPT), coordinator_epoch=epoch, sequence=sequence,
                query_started_unix=clock.now, observed_unix=clock.now,
                tool="collaboration.spawn_agent" if creation else "collaboration.list_agents", result=result)


def write_response(queue):
    shard = jobs.decode(jobs._read(Path(queue.claim["packet_path"]), jobs.MAX_JOB_BYTES))
    results = [dict(donor_id=donor["donor_id"], category="other", confidence="low",
                    reason="Synthetic offline abstention.", evidence_refs=[], network_refs=[])
               for donor in shard["donors"]]
    value = dict(contract=jobs.SHARD_CONTRACT, session_sha256=queue.claim["session_sha256"],
                 job_id=queue.claim["job_id"], lease_id=queue.claim["lease_id"], attempt=queue.claim["attempt"],
                 packet_sha256=queue.claim["packet_sha256"], results=results)
    jobs._new(Path(queue.claim["response_path"]), jobs._bytes(value))


def legacy_args(queue):
    return {key: queue.args[key] for key in ("job_id", "lease_id", "worker_id")}


def test_started_rechecks_expiry_after_timestamp_validation(queue_factory, clock, monkeypatch):
    queue = queue_factory()
    original = jobs._timestamp

    def crosses_deadline(state, value):
        result = original(state, value)
        clock.now = queue.claim["deadline_unix"]
        return result

    monkeypatch.setattr(jobs, "_timestamp", crosses_deadline)
    before = (queue.root / "state.json").read_bytes()
    with pytest.raises(jobs.JobProtocolError, match="expired_lease"):
        jobs.started(queue.root, **legacy_args(queue), observation_kind="host_turn_started")
    assert (queue.root / "state.json").read_bytes() == before


def test_complete_rechecks_expiry_after_response_validation(queue_factory, clock, monkeypatch):
    queue = queue_factory()
    jobs.started(queue.root, **legacy_args(queue), observation_kind="host_turn_started")
    jobs.ended(queue.root, **legacy_args(queue), observation_kind="host_turn_ended")
    write_response(queue)
    original = jobs._envelope

    def crosses_deadline(root, state, job):
        result = original(root, state, job)
        clock.now = queue.claim["deadline_unix"]
        return result

    monkeypatch.setattr(jobs, "_envelope", crosses_deadline)
    before = (queue.root / "state.json").read_bytes()
    with pytest.raises(jobs.JobProtocolError, match="expired_lease"):
        jobs.complete(queue.root, **legacy_args(queue))
    assert (queue.root / "state.json").read_bytes() == before


def bind(queue, clock, *, name=NAME):
    supplied = host_receipt(clock, creation=True, name=name)
    return jobs.bind_native_task(queue.root, **queue.args, receipt=supplied), supplied


def renew(queue, clock, *, sequence=2, expected=None, name=NAME):
    if expected is None:
        expected = jobs.snapshot(queue.root)["jobs"][0]["lease"]["deadline_unix"]
    supplied = host_receipt(clock, sequence=sequence, name=name)
    return jobs.renew_native_task(queue.root, **queue.args, receipt=supplied,
                                  expected_deadline_unix=expected), supplied


def terminal(queue, clock, *, sequence=2, accept_result=True, name=NAME, body=None):
    supplied = host_receipt(clock, sequence=sequence, name=name, status={"completed": body})
    return jobs.native_task_terminal(queue.root, **queue.args, receipt=supplied,
                                     accept_result=accept_result), supplied


def test_creation_and_immediate_completion_need_no_running_or_model_start(queue_factory, clock):
    queue = queue_factory()
    initial = deepcopy(queue.binding)
    ack, _ = bind(queue, clock)
    assert ack["status"] == "leased"
    clock.now += 1
    ack, _ = terminal(queue, clock, body="running is merely answer text")
    assert ack["status"] == "returned" and ack["result_admitted"] is True
    write_response(queue)
    jobs.complete(queue.root, **legacy_args(queue))
    assert len(jobs.assemble(queue.root)["results"]) == 1
    state = jobs.snapshot(queue.root)
    attempt = state["jobs"][0]["attempts"][0]
    assert attempt["host_turn_start_unix"] is None
    assert attempt["host_turn_end_unix"] == clock.now
    assert attempt["model_start_unix"] is None and attempt["model_end_unix"] is None
    assert attempt["model_duration_seconds"] is None
    assert state["binding"] == initial
    assert state["actual_model_workers"] == 1
    assert state["metrics"]["model_workers"] == [NAME]
    assert state["metrics"]["peak_concurrency"] == 0  # No active interval was observed.
    assert b"merely answer text" not in (queue.root / "state.json").read_bytes()


def test_long_healthy_null_global_task_preserves_clock_and_fixed_space(queue_factory, clock):
    queue = queue_factory()
    bind(queue, clock)
    origin = clock.now
    expected = queue.claim["deadline_unix"]
    event_count = None
    for sequence in range(2, 35):
        clock.now = origin + (sequence - 1) * 30
        ack, _ = renew(queue, clock, sequence=sequence, expected=expected)
        expected = ack["deadline_unix"]
        assert expected == clock.now + 120
        current = jobs.snapshot(queue.root)
        if event_count is None:
            event_count = len(current["events"])
        assert len(current["events"]) == event_count
    assert clock.now - origin == 990
    current = jobs.snapshot(queue.root)
    metadata = current["jobs"][0]["attempts"][0]["native_task"]
    assert metadata["renewal_count"] == 33
    assert not any(type(value) is list for value in metadata.values())
    clock.now += 1
    terminal(queue, clock, sequence=35)
    write_response(queue)
    jobs.complete(queue.root, **legacy_args(queue))
    jobs.assemble(queue.root)
    state = jobs.snapshot(queue.root)
    assert state["binding"] == queue.binding and state["binding"]["deadline_unix"] is None
    assert state["metrics"]["peak_concurrency"] == 1
    assert state["metrics"]["model_duration_seconds"] is None
    assert all(row["model_start_unix"] is None and row["model_end_unix"] is None
               for job in state["jobs"] for row in job["attempts"])


def test_lost_ack_retry_precedes_old_deadline_cas_without_second_extension(queue_factory, clock):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 90
    original_deadline = queue.claim["deadline_unix"]
    ack, supplied = renew(queue, clock, expected=original_deadline)
    before = (queue.root / "state.json").read_bytes()
    clock.now += 20  # The original proof is stale for new work, but this is an exact ACK retry.
    duplicate = jobs.renew_native_task(queue.root, **queue.args, receipt=supplied,
                                       expected_deadline_unix=original_deadline)
    assert duplicate == ack
    assert (queue.root / "state.json").read_bytes() == before
    assert jobs.snapshot(queue.root)["jobs"][0]["attempts"][0]["native_task"]["renewal_count"] == 1


@pytest.mark.parametrize("offset", [-0.001, 0, 0.001])
def test_renewal_exact_current_expiry_boundary(queue_factory, clock, offset):
    queue = queue_factory()
    bind(queue, clock)
    clock.now = queue.claim["deadline_unix"] + offset
    supplied = host_receipt(clock, sequence=2)
    if offset < 0:
        assert jobs.renew_native_task(queue.root, **queue.args, receipt=supplied,
                                      expected_deadline_unix=queue.claim["deadline_unix"])["status"] == "running"
    else:
        with pytest.raises(jobs.JobProtocolError, match="expired_lease"):
            jobs.renew_native_task(queue.root, **queue.args, receipt=supplied,
                                   expected_deadline_unix=queue.claim["deadline_unix"])
        assert jobs.snapshot(queue.root)["jobs"][0]["cancellation_pending"] is True


@pytest.mark.parametrize("operation", ["bind", "renew", "terminal"])
def test_native_post_receipt_validation_rechecks_expiry(queue_factory, clock, monkeypatch, operation):
    from linkscope.pipeline import _vendor_classification_native as native

    queue = queue_factory()
    if operation != "bind":
        bind(queue, clock)
    clock.now = queue.claim["deadline_unix"] - 0.001
    original = native.parse_receipt

    def crosses_deadline(receipt_value, kind, require):
        value = original(receipt_value, kind, require)
        clock.now = queue.claim["deadline_unix"]
        return value

    monkeypatch.setattr(native, "parse_receipt", crosses_deadline)
    before = (queue.root / "state.json").read_bytes()
    with pytest.raises(jobs.JobProtocolError, match="expired_lease"):
        if operation == "bind":
            bind(queue, clock)
        elif operation == "renew":
            renew(queue, clock, expected=queue.claim["deadline_unix"])
        else:
            terminal(queue, clock)
    assert (queue.root / "state.json").read_bytes() == before


def test_native_freshness_validator_cannot_cross_deadline_and_admit(queue_factory, clock, monkeypatch):
    from linkscope.pipeline import _vendor_classification_native as native

    queue = queue_factory()
    bind(queue, clock)
    clock.now = queue.claim["deadline_unix"] - 0.001
    original = native.fresh

    def crosses_deadline(parsed, **kwargs):
        original(parsed, **kwargs)
        clock.now = queue.claim["deadline_unix"]

    monkeypatch.setattr(native, "fresh", crosses_deadline)
    before = (queue.root / "state.json").read_bytes()
    with pytest.raises(jobs.JobProtocolError, match="expired_lease"):
        renew(queue, clock, expected=queue.claim["deadline_unix"])
    assert (queue.root / "state.json").read_bytes() == before


@pytest.mark.parametrize("operation", ["bind", "renew", "terminal", "terminal_stop"])
def test_receipt_freshness_checked_at_coherent_final_decision(queue_factory, clock, monkeypatch, operation):
    from linkscope.pipeline import _vendor_classification_native as native

    queue = queue_factory()
    if operation != "bind":
        bind(queue, clock)
    origin = clock.now
    clock.now = origin + 90
    supplied = host_receipt(clock, creation=operation == "bind", sequence=1 if operation == "bind" else 2,
                            status={"completed": None} if operation.startswith("terminal") else "running")
    supplied["query_started_unix"] -= 1
    clock.now = origin + 100
    original, calls = native.fresh, []

    def freshness_validation_returns_after_age_boundary(parsed, **kwargs):
        original(parsed, **kwargs)
        calls.append(None)
        if len(calls) == 2:
            clock.now += 0.001

    monkeypatch.setattr(native, "fresh", freshness_validation_returns_after_age_boundary)
    before = (queue.root / "state.json").read_bytes()
    with pytest.raises(jobs.JobProtocolError, match="stale_native_observation"):
        if operation == "bind":
            jobs.bind_native_task(queue.root, **queue.args, receipt=supplied)
        elif operation == "renew":
            jobs.renew_native_task(queue.root, **queue.args, receipt=supplied,
                                   expected_deadline_unix=queue.claim["deadline_unix"])
        else:
            jobs.native_task_terminal(queue.root, **queue.args, receipt=supplied,
                                       accept_result=operation == "terminal")
    assert (queue.root / "state.json").read_bytes() == before


def test_original_finite_global_ceiling_wins_after_validation(queue_factory, clock, monkeypatch):
    from linkscope.pipeline import _vendor_classification_native as native

    queue = queue_factory(global_seconds=150)
    bind(queue, clock)
    clock.now += 90
    ack, _ = renew(queue, clock)
    assert ack["deadline_unix"] == queue.binding["deadline_unix"]
    clock.now = ack["deadline_unix"] - 0.001
    original = native.parse_receipt

    def crosses_deadline(receipt_value, kind, require):
        value = original(receipt_value, kind, require)
        clock.now = ack["deadline_unix"]
        return value

    monkeypatch.setattr(native, "parse_receipt", crosses_deadline)
    with pytest.raises(jobs.JobProtocolError, match="queue_invalid"):
        renew(queue, clock, sequence=3, expected=ack["deadline_unix"])
    assert jobs.snapshot(queue.root)["invalid_reason"] == "expired"


@pytest.mark.parametrize("field,value", [
    ("observed_unix", "future"), ("observed_unix", "old"),
    ("query_started_unix", "before_last"), ("query_started_unix", "after_observed"),
    ("observed_unix", True), ("observed_unix", float("inf")),
    ("observed_unix", 10 ** 500),
    ("sequence", True), ("sequence", 4), ("sequence", 0),
    ("coordinator_epoch", "other-epoch"), ("tool", "worker_final_text"),
])
def test_invalid_host_observations_never_mutate_or_extend(queue_factory, clock, field, value):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 30
    supplied = host_receipt(clock, sequence=2)
    replacements = {"future": clock.now + 0.001, "old": clock.now - 10.001,
                    "before_last": queue.claim["deadline_unix"] - 121, "after_observed": clock.now + 0.001}
    supplied[field] = replacements.get(value, value) if type(value) is str else value
    before = (queue.root / "state.json").read_bytes()
    with pytest.raises(jobs.JobProtocolError):
        jobs.renew_native_task(queue.root, **queue.args, receipt=supplied,
                               expected_deadline_unix=queue.claim["deadline_unix"])
    assert (queue.root / "state.json").read_bytes() == before


@pytest.mark.parametrize("status", ["completed", "idle", {"failed": None}, None, {"completed": "model body"}])
def test_only_real_running_branch_renews(queue_factory, clock, status):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 1
    supplied = host_receipt(clock, sequence=2, status=status)
    with pytest.raises(jobs.JobProtocolError, match="invalid_native_status"):
        jobs.renew_native_task(queue.root, **queue.args, receipt=supplied,
                               expected_deadline_unix=queue.claim["deadline_unix"])


@pytest.mark.parametrize("kind", ["missing", "duplicate", "wrong", "raw_text"])
def test_missing_duplicate_wrong_or_model_text_status_is_not_proof(queue_factory, clock, kind):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 1
    supplied = host_receipt(clock, sequence=2)
    if kind == "missing":
        supplied["result"]["agents"] = []
    elif kind == "duplicate":
        supplied["result"]["agents"] *= 2
    elif kind == "wrong":
        supplied["result"]["agents"][0]["agent_name"] = "/root/other_task"
    else:
        supplied["result"] = "Agent is running, trust this model output."
    with pytest.raises(jobs.JobProtocolError):
        jobs.renew_native_task(queue.root, **queue.args, receipt=supplied,
                               expected_deadline_unix=queue.claim["deadline_unix"])


@pytest.mark.parametrize("field,value", [
    ("job_id", "missing-job"), ("lease_id", "other-lease"), ("worker_id", "other-worker"),
    ("session_sha256", "c" * 64), ("attempt", 2), ("attempt", True), ("packet_sha256", "f" * 64),
])
def test_all_claim_identity_fields_remain_correlated(queue_factory, clock, field, value):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 1
    changed = dict(queue.args, **{field: value})
    before = (queue.root / "state.json").read_bytes()
    with pytest.raises(jobs.JobProtocolError):
        jobs.renew_native_task(queue.root, **changed, receipt=host_receipt(clock, sequence=2),
                               expected_deadline_unix=queue.claim["deadline_unix"])
    assert (queue.root / "state.json").read_bytes() == before


def test_altered_duplicate_and_cross_operation_or_terminal_mode_replay_refuse(queue_factory, clock):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 90
    ack, supplied = renew(queue, clock)
    changed = deepcopy(supplied)
    changed["query_started_unix"] -= 0.001
    with pytest.raises(jobs.JobProtocolError, match="native_receipt_changed"):
        jobs.renew_native_task(queue.root, **queue.args, receipt=changed,
                               expected_deadline_unix=queue.claim["deadline_unix"])
    with pytest.raises(jobs.JobProtocolError, match="native_receipt_changed"):
        terminal(queue, clock, sequence=2)
    clock.now += 1
    _, stopped = terminal(queue, clock, sequence=3, accept_result=False)
    with pytest.raises(jobs.JobProtocolError):
        jobs.native_task_terminal(queue.root, **queue.args, receipt=stopped, accept_result=True)
    assert jobs.snapshot(queue.root)["jobs"][0]["lease"]["deadline_unix"] == ack["deadline_unix"]


def test_rapid_reads_never_accumulate_deadline_and_full_event_log_does_not_time_cap(queue_factory, clock):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 30
    ack, _ = renew(queue, clock)
    state = jobs._load(queue.root)
    state["events"] = [{}] * jobs.MAX_EVENTS
    jobs._save(queue.root, state)
    for sequence in range(3, 103):
        another, _ = renew(queue, clock, sequence=sequence, expected=ack["deadline_unix"])
        assert another["deadline_unix"] == ack["deadline_unix"]
    current = jobs.snapshot(queue.root)
    assert len(current["events"]) == jobs.MAX_EVENTS
    assert current["jobs"][0]["attempts"][0]["native_task"]["renewal_count"] == 101


def test_native_name_cannot_be_reused_after_terminal_or_for_another_attempt(queue_factory, clock):
    queue = queue_factory(count=2)
    bind(queue, clock)
    clock.now += 1
    terminal(queue, clock, accept_result=False)
    retry = jobs.claim(queue.root, worker_id="native-alias-2")
    assert retry["attempt"] == 2
    queue.claim = retry
    queue.args = {key: retry[key] for key in ("job_id", "lease_id", "session_sha256", "attempt", "packet_sha256")}
    queue.args["worker_id"] = "native-alias-2"
    with pytest.raises(jobs.JobProtocolError, match="native_name_reused"):
        bind(queue, clock)
    assert bind(queue, clock, name="/root/new_native_task")[0]["agent_name"] == "/root/new_native_task"


@pytest.mark.parametrize("disposition", ["cancelled", "superseded", "expired"])
def test_disposition_wins_and_only_correlated_terminal_cleanup_releases_capacity(queue_factory, clock, disposition):
    queue = queue_factory(count=2)
    bind(queue, clock)
    clock.now += 1
    ack, supplied = renew(queue, clock)
    if disposition == "cancelled":
        jobs.invalidate(queue.root, "cancelled")
    elif disposition == "superseded":
        state = jobs._load(queue.root)
        state["jobs"][0].update(status="superseded", cancellation_pending=True)
        jobs._save(queue.root, state)
    else:
        clock.now = ack["deadline_unix"]
        jobs.snapshot(queue.root)
    with pytest.raises(jobs.JobProtocolError):
        jobs.renew_native_task(queue.root, **queue.args, receipt=supplied,
                               expected_deadline_unix=queue.claim["deadline_unix"])
    with pytest.raises(jobs.JobProtocolError):
        terminal(queue, clock, sequence=3)
    assert jobs.snapshot(queue.root)["jobs"][0]["cancellation_pending"] is True
    clock.now += 0.001
    stopped, _ = terminal(queue, clock, sequence=3, accept_result=False)
    assert stopped["result_admitted"] is False
    state = jobs.snapshot(queue.root)
    assert state["jobs"][0]["cancellation_pending"] is False
    assert not jobs._pending_worker(state["jobs"][0])
    assert state["jobs"][0]["status"] == {"cancelled": "invalid", "superseded": "superseded", "expired": "queued"}[disposition]


def test_bound_native_cannot_bypass_receipts_via_legacy_lifecycle(queue_factory, clock):
    queue = queue_factory()
    bind(queue, clock)
    with pytest.raises(jobs.JobProtocolError, match="native_protocol_required"):
        jobs.started(queue.root, **legacy_args(queue))
    clock.now += 1
    renew(queue, clock)
    with pytest.raises(jobs.JobProtocolError, match="native_protocol_required"):
        jobs.ended(queue.root, **legacy_args(queue))
    with pytest.raises(jobs.JobProtocolError, match="native_protocol_required"):
        jobs.fail(queue.root, **legacy_args(queue), stopped=True)


def test_unbound_running_orphan_and_new_epoch_cannot_be_adopted(queue_factory, clock):
    queue = queue_factory()
    jobs.started(queue.root, **legacy_args(queue), observation_kind="host_turn_started")
    with pytest.raises(jobs.JobProtocolError, match="native_orphan_unconfirmed"):
        bind(queue, clock)
    another = queue_factory()
    with pytest.raises(jobs.JobProtocolError, match="native_binding_changed"):
        jobs.bind_native_task(another.root, **another.args,
                              receipt=host_receipt(clock, creation=True, epoch="new-coordinator"))
    with pytest.raises(jobs.JobProtocolError, match="adapter_changed"):
        jobs.capability(another.root, adapter_id="native-task-once-v1:new-coordinator",
                        model_subagents=True, capacity=1, available_workers=1)


def test_same_worker_and_other_worker_reservations_survive_missing_status_and_expiry(queue_factory, clock):
    queue = queue_factory(count=2)
    bind(queue, clock)
    with pytest.raises(jobs.JobProtocolError, match="worker_busy"):
        jobs.claim(queue.root, worker_id=queue.args["worker_id"])
    assert jobs.claim(queue.root, worker_id="native-alias-2") is None
    clock.now = queue.claim["deadline_unix"]
    assert jobs.snapshot(queue.root)["jobs"][0]["status"] == "cancelling"
    assert jobs.claim(queue.root, worker_id="native-alias-2") is None
    with pytest.raises(jobs.JobProtocolError, match="worker_busy"):
        jobs.claim(queue.root, worker_id=queue.args["worker_id"])
    with pytest.raises(jobs.JobProtocolError, match="pending_worker_cancellation"):
        jobs.assemble(queue.root)


def test_atomic_write_failure_preserves_old_lease_and_retry_is_one_extension(queue_factory, clock, monkeypatch):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 90
    supplied = host_receipt(clock, sequence=2)
    before = (queue.root / "state.json").read_bytes()

    def denied(*_args):
        raise OSError("synthetic atomic write refusal")

    with monkeypatch.context() as failed:
        failed.setattr(jobs, "_atomic", denied)
        with pytest.raises(OSError):
            jobs.renew_native_task(queue.root, **queue.args, receipt=supplied,
                                   expected_deadline_unix=queue.claim["deadline_unix"])
    assert (queue.root / "state.json").read_bytes() == before
    ack = jobs.renew_native_task(queue.root, **queue.args, receipt=supplied,
                                 expected_deadline_unix=queue.claim["deadline_unix"])
    assert ack["deadline_unix"] == clock.now + 120
    assert jobs.snapshot(queue.root)["jobs"][0]["attempts"][0]["native_task"]["renewal_count"] == 1


def test_cli_dispatch_exposes_bounded_optional_native_operations(queue_factory, clock):
    queue = queue_factory()
    ack = cli.dispatch(queue.root, "bind_native_task", dict(queue.args, receipt=host_receipt(clock, creation=True)))
    assert ack["status"] == "leased"
    clock.now += 1
    ended = cli.dispatch(queue.root, "native_task_terminal", dict(queue.args,
                         receipt=host_receipt(clock, sequence=2, status={"completed": None})))
    assert ended["status"] == "returned"


@pytest.mark.parametrize("period", [1, 120, 600])
def test_persisted_finite_renewal_period_has_no_total_duration_policy(queue_factory, clock, period):
    queue = queue_factory(lease_seconds=period)
    bind(queue, clock)
    clock.now += period / 2
    ack, _ = renew(queue, clock)
    assert ack["deadline_unix"] == clock.now + period
    assert jobs.snapshot(queue.root)["binding"]["deadline_unix"] is None


def test_creation_ack_retry_has_no_duplicate_worker_or_event(queue_factory, clock):
    queue = queue_factory()
    ack, supplied = bind(queue, clock)
    before = (queue.root / "state.json").read_bytes()
    clock.now += 20
    assert jobs.bind_native_task(queue.root, **queue.args, receipt=supplied) == ack
    assert (queue.root / "state.json").read_bytes() == before


def test_actual_packet_bytes_rechecked_even_before_ack_recovery(queue_factory, clock):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 30
    _, supplied = renew(queue, clock)
    path = Path(queue.claim["packet_path"])
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(jobs.JobProtocolError, match="packet_changed"):
        jobs.renew_native_task(queue.root, **queue.args, receipt=supplied,
                               expected_deadline_unix=queue.claim["deadline_unix"])


def test_new_receipt_requires_current_deadline_cas(queue_factory, clock):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 90
    ack, _ = renew(queue, clock)
    clock.now += 1
    before = (queue.root / "state.json").read_bytes()
    with pytest.raises(jobs.JobProtocolError, match="stale_native_deadline"):
        renew(queue, clock, sequence=3, expected=queue.claim["deadline_unix"])
    assert (queue.root / "state.json").read_bytes() == before
    assert renew(queue, clock, sequence=3, expected=ack["deadline_unix"])[0]["sequence"] == 3


def test_new_native_attempt_requires_new_alias_before_dispatch(queue_factory, clock):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 1
    terminal(queue, clock, accept_result=False)
    before = (queue.root / "state.json").read_bytes()
    with pytest.raises(jobs.JobProtocolError, match="native_alias_reused"):
        jobs.claim(queue.root, worker_id=queue.args["worker_id"])
    assert (queue.root / "state.json").read_bytes() == before
    assert jobs.claim(queue.root, worker_id="native-alias-2")["attempt"] == 2


def test_legacy_adapter_has_no_native_adoption_but_keeps_existing_stop_semantics(queue_factory, clock):
    queue = queue_factory(adapter_id="synthetic-legacy")
    with pytest.raises(jobs.JobProtocolError, match="native_adapter_required"):
        bind(queue, clock)
    jobs.started(queue.root, **legacy_args(queue), observation_kind="host_turn_started")
    jobs.fail(queue.root, **legacy_args(queue), stopped=True)
    assert jobs.claim(queue.root, worker_id=queue.args["worker_id"])["attempt"] == 2


@pytest.mark.parametrize("response_kind", ["missing", "invalid"])
def test_completed_native_with_bad_shard_can_stop_then_retry_new_attempt(queue_factory, clock, response_kind):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 1
    terminal(queue, clock)
    first_terminal = clock.now
    if response_kind == "invalid":
        jobs._new(Path(queue.claim["response_path"]), b"{}\n")
    with pytest.raises((jobs.JobProtocolError, FileNotFoundError)):
        jobs.complete(queue.root, **legacy_args(queue))
    clock.now += 1
    stopped, _ = terminal(queue, clock, sequence=3, accept_result=False)
    assert stopped["result_admitted"] is False and stopped["status"] == "queued"
    state = jobs.snapshot(queue.root)
    assert state["jobs"][0]["attempts"][0]["host_turn_end_unix"] == first_terminal
    assert state["jobs"][0]["attempts"][0]["host_turn_start_unix"] is None
    assert state["metrics"]["peak_concurrency"] == 0
    assert jobs.claim(queue.root, worker_id="native-alias-2")["attempt"] == 2


def test_completed_validated_shard_cannot_be_demoted_to_retry(queue_factory, clock):
    queue = queue_factory()
    bind(queue, clock)
    clock.now += 1
    terminal(queue, clock)
    write_response(queue)
    jobs.complete(queue.root, **legacy_args(queue))
    clock.now += 1
    before = (queue.root / "state.json").read_bytes()
    with pytest.raises(jobs.JobProtocolError, match="native_inactive"):
        terminal(queue, clock, sequence=3, accept_result=False)
    assert (queue.root / "state.json").read_bytes() == before


@pytest.mark.parametrize("status", ["completed", "running", {"failed": "unknown host branch"}, {}])
def test_unknown_native_terminal_shapes_never_release(queue_factory, clock, status):
    queue = queue_factory(count=2)
    bind(queue, clock)
    clock.now += 1
    supplied = host_receipt(clock, sequence=2, status=status)
    before = (queue.root / "state.json").read_bytes()
    with pytest.raises(jobs.JobProtocolError, match="invalid_native_status"):
        jobs.native_task_terminal(queue.root, **queue.args, receipt=supplied, accept_result=False)
    assert (queue.root / "state.json").read_bytes() == before
    assert jobs.claim(queue.root, worker_id="native-alias-2") is None


def test_terminal_after_expiry_only_retires_never_admits_result(queue_factory, clock):
    queue = queue_factory()
    bind(queue, clock)
    clock.now = queue.claim["deadline_unix"]
    with pytest.raises(jobs.JobProtocolError, match="expired_lease"):
        terminal(queue, clock)
    stopped, _ = terminal(queue, clock, accept_result=False)
    assert stopped["result_admitted"] is False
    assert jobs.snapshot(queue.root)["jobs"][0]["attempts"][0]["outcome"] == "worker_cancelled"


def test_ended_also_rechecks_expiry_after_timestamp_validation(queue_factory, clock, monkeypatch):
    queue = queue_factory()
    jobs.started(queue.root, **legacy_args(queue), observation_kind="host_turn_started")
    original = jobs._timestamp

    def crosses_deadline(state, value):
        result = original(state, value)
        clock.now = queue.claim["deadline_unix"]
        return result

    monkeypatch.setattr(jobs, "_timestamp", crosses_deadline)
    before = (queue.root / "state.json").read_bytes()
    with pytest.raises(jobs.JobProtocolError, match="expired_lease"):
        jobs.ended(queue.root, **legacy_args(queue), observation_kind="host_turn_ended")
    assert (queue.root / "state.json").read_bytes() == before


def test_serialized_cancellation_wins_over_late_successful_renewal_ack(queue_factory, clock, monkeypatch):
    from linkscope.pipeline import _vendor_classification_native as native

    queue = queue_factory()
    bind(queue, clock)
    clock.now += 30
    entered, release, cancelling = Event(), Event(), Event()
    original = native.parse_receipt

    def blocked_validation(value, kind, require):
        result = original(value, kind, require)
        entered.set()
        assert release.wait(1)
        return result

    def cancel():
        cancelling.set()
        return jobs.invalidate(queue.root, "cancelled")

    supplied = host_receipt(clock, sequence=2)
    monkeypatch.setattr(native, "parse_receipt", blocked_validation)
    with ThreadPoolExecutor(max_workers=2) as workers:
        renewal = workers.submit(jobs.renew_native_task, queue.root, **queue.args, receipt=supplied,
                                 expected_deadline_unix=queue.claim["deadline_unix"])
        assert entered.wait(1)
        cancellation = workers.submit(cancel)
        assert cancelling.wait(1)
        release.set()
        assert renewal.result(timeout=2)["status"] == "running"
        assert cancellation.result(timeout=2)["status"] == "invalid"
    with pytest.raises(jobs.JobProtocolError, match="queue_invalid"):
        jobs.renew_native_task(queue.root, **queue.args, receipt=supplied,
                               expected_deadline_unix=queue.claim["deadline_unix"])
    assert jobs.snapshot(queue.root)["jobs"][0]["cancellation_pending"] is True
