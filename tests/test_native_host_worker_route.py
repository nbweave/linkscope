"""Native hosts use generic observations and claim-local contracts, offline."""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from xml.etree import ElementTree

from jsonschema import Draft202012Validator
import pytest

from linkscope.pipeline import _vendor_classification_job_cli as cli
from linkscope.pipeline import _vendor_classification_jobs as jobs
from tests.test_native_classification_leases import (
    clock as _clock, queue_factory as _queue_factory, legacy_args,
    write_response as legacy_response,
)
from tests.test_native_classification_worker_handoff import cold_response, freeze
from tests import test_vendor_classification_jobs as synthetic


RETIRED_ADAPTER = "claude-native-observed-v1"
RETIRED_COMMANDS = (
    "bind_claude_task", "claude_task_terminal", "admit_claude_dispatch",
    "release_unlaunched_claude",
)


@pytest.fixture
def clock(monkeypatch):
    return _clock.__wrapped__(monkeypatch)


@pytest.fixture
def queue_factory(tmp_path, clock):
    build = _queue_factory.__wrapped__(tmp_path, clock)

    def native_host(**kwargs):
        kwargs.setdefault("adapter_id", "native-host")
        return build(**kwargs)

    return native_host


def host_started(queue):
    return cli.dispatch(queue.root, "started", dict(legacy_args(queue), observation_kind="host_turn_started"))


def host_ended(queue):
    return cli.dispatch(queue.root, "ended", dict(legacy_args(queue), observation_kind="host_turn_ended"))


def write_response(queue, value):
    jobs._new(Path(queue.claim["response_path"]), jobs._bytes(value))


def finish(queue):
    value, _, _ = cold_response(queue.claim)
    host_started(queue)
    write_response(queue, value)
    host_ended(queue)
    return cli.dispatch(queue.root, "complete", legacy_args(queue))


def replace_claim(queue, worker_id):
    queue.claim = jobs.claim(queue.root, worker_id=worker_id)
    queue.args = {key: queue.claim[key] for key in
                  ("job_id", "lease_id", "session_sha256", "attempt", "packet_sha256")}
    queue.args["worker_id"] = worker_id


def test_fresh_host_completes_and_assembles_without_claude_runtime(queue_factory, clock):
    queue = queue_factory(count=4)
    assert not Path(jobs.__file__).with_name("_vendor_classification_claude.py").exists()
    for command in RETIRED_COMMANDS:
        assert command not in cli.COMMANDS
        assert not hasattr(jobs, command)
        with pytest.raises(jobs.JobProtocolError, match="unknown_command"):
            cli.dispatch(queue.root, command, {})
    original = deepcopy(queue.binding)
    assert finish(queue) == {"status": "completed", "provisional": False}
    clock.now += 1
    replace_claim(queue, "native-alias-2")
    assert finish(queue) == {"status": "completed", "provisional": False}
    result = cli.dispatch(queue.root, "assemble", {})
    assert [row["donor_id"] for row in result["results"]] == [row["donor_id"] for row in queue.document["donors"]]
    state = jobs.snapshot(queue.root)
    assert state["binding"] == original
    assert state["actual_model_workers"] == 2
    assert state["metrics"]["model_duration_seconds"] is None
    assert state["metrics"]["tokens"] is None and state["metrics"]["cost"] is None
    assert not any("claude" in event["kind"] for event in state["events"])
    for job in state["jobs"]:
        for attempt in job["attempts"]:
            assert "native_task" not in attempt and "claude_task" not in attempt
            assert attempt["model_start_unix"] is None and attempt["model_end_unix"] is None
            assert attempt["model_duration_seconds"] is None
            assert attempt["tokens"] is None and attempt["cost"] is None
            assert attempt["host_turn_start_unix"] is not None and attempt["host_turn_end_unix"] is not None


def test_host_claim_files_supply_exact_attempt_and_preserve_policy(queue_factory):
    queue = queue_factory(count=4)
    value, supplied, schema = cold_response(queue.claim)
    assert Path(queue.claim["schema_path"]).parent == Path(queue.claim["response_dir"])
    assert Path(queue.claim["prompt_path"]).parent == Path(queue.claim["response_dir"])
    assert set(schema["properties"]) == set(value)
    for field in ("session_sha256", "job_id", "lease_id", "attempt", "packet_sha256"):
        assert schema["properties"][field]["const"] == queue.claim[field]
    assert schema["properties"]["results"]["items"]["properties"]["donor_id"]["enum"] == [
        row["donor_id"] for row in supplied["donors"]]
    assert "network_refs" in schema["properties"]["results"]["items"]["required"]
    original = ElementTree.fromstring((queue.root / "prompt.xml").read_bytes())
    focused = ElementTree.fromstring(Path(queue.claim["prompt_path"]).read_bytes())
    assert queue.claim["response_path"] in focused.find("task").text
    assert "raw_sha256" not in focused.find("task").text
    for child in original:
        if child.tag not in {"task", "bounds"}:
            assert ElementTree.tostring(focused.find(child.tag)) == ElementTree.tostring(child)
    assert sha256((queue.root / "prompt.xml").read_bytes()).hexdigest() == queue.binding["prompt_sha256"]
    assert sha256((queue.root / "response.schema.json").read_bytes()).hexdigest() == queue.binding["schema_sha256"]


@pytest.mark.parametrize("field", ["session_sha256", "job_id", "lease_id", "attempt", "packet_sha256"])
def test_changed_claim_identity_never_completes(queue_factory, field):
    queue = queue_factory()
    value, _, schema = cold_response(queue.claim)
    value[field] = 2 if field == "attempt" else "f" * 64
    assert not Draft202012Validator(schema).is_valid(value)
    host_started(queue)
    host_ended(queue)
    write_response(queue, value)
    before = (queue.root / "state.json").read_bytes()
    with pytest.raises(jobs.JobProtocolError, match="stale_shard_response"):
        jobs.complete(queue.root, **legacy_args(queue))
    assert (queue.root / "state.json").read_bytes() == before


@pytest.mark.parametrize("kind", ["missing", "duplicate", "foreign", "citation"])
def test_bad_donor_membership_and_foreign_citation_never_complete(queue_factory, kind):
    queue = queue_factory(count=4)
    value, supplied, schema = cold_response(queue.claim, category="articles")
    if kind == "missing":
        value["results"].pop()
    elif kind == "duplicate":
        value["results"][1] = deepcopy(value["results"][0])
    elif kind == "foreign":
        value["results"][0]["donor_id"] = "foreign-donor"
    else:
        value["results"][0]["evidence_refs"][0]["row_id"] = supplied["donors"][1]["rows"][0]["row_id"]
        Draft202012Validator(schema).validate(value)
    host_started(queue)
    host_ended(queue)
    write_response(queue, value)
    reason = "invalid_shard_response" if kind == "citation" else "shard_membership_mismatch"
    with pytest.raises(jobs.JobProtocolError, match=reason):
        jobs.complete(queue.root, **legacy_args(queue))
    assert jobs.snapshot(queue.root)["jobs"][0]["status"] == "returned"


@pytest.mark.parametrize("started", [False, True])
def test_response_file_does_not_complete_before_host_ended(queue_factory, started):
    queue = queue_factory()
    if started:
        host_started(queue)
    write_response(queue, cold_response(queue.claim)[0])
    before = (queue.root / "state.json").read_bytes()
    with pytest.raises(jobs.JobProtocolError, match="invalid_transition"):
        jobs.complete(queue.root, **legacy_args(queue))
    assert (queue.root / "state.json").read_bytes() == before
    assert jobs.claim(queue.root, worker_id="must-stay-reserved") is None


def test_missing_response_can_retry_only_after_host_end(queue_factory):
    queue = queue_factory()
    host_started(queue)
    host_ended(queue)
    with pytest.raises(FileNotFoundError):
        jobs.complete(queue.root, **legacy_args(queue))
    assert jobs.fail(queue.root, **legacy_args(queue), reason="malformed_response")["status"] == "queued"
    replace_claim(queue, "fresh-retry")
    assert queue.claim["attempt"] == 2
    assert finish(queue)["status"] == "completed"


def test_duplicate_completion_is_idempotent_but_mutated_response_refuses(queue_factory):
    queue = queue_factory()
    assert finish(queue)["status"] == "completed"
    before = (queue.root / "state.json").read_bytes()
    assert jobs.complete(queue.root, **legacy_args(queue))["status"] == "completed"
    assert (queue.root / "state.json").read_bytes() == before
    value = json.loads(Path(queue.claim["response_path"]).read_bytes())
    value["results"][0]["reason"] = "A different valid synthetic reason."
    jobs._atomic(Path(queue.claim["response_path"]), jobs._bytes(value))
    with pytest.raises(jobs.JobProtocolError, match="response_changed"):
        jobs.complete(queue.root, **legacy_args(queue))
    assert (queue.root / "state.json").read_bytes() == before


@pytest.mark.parametrize("field", ["prompt_path", "schema_path", "packet_path"])
def test_mutated_claim_artifact_never_completes(queue_factory, field):
    queue = queue_factory()
    value, _, _ = cold_response(queue.claim)
    host_started(queue)
    host_ended(queue)
    write_response(queue, value)
    path = Path(queue.claim[field])
    jobs._atomic(path, path.read_bytes() + b"\n")
    reason = "packet_changed" if field == "packet_path" else "worker_contract_changed"
    with pytest.raises(jobs.JobProtocolError, match=reason):
        jobs.complete(queue.root, **legacy_args(queue))


def test_retry_needs_new_alias_and_keeps_prior_contract_immutable(queue_factory):
    queue = queue_factory()
    old_claim = deepcopy(queue.claim)
    old_value, _, old_schema = cold_response(old_claim)
    original = {field: Path(old_claim[field]).read_bytes() for field in ("prompt_path", "schema_path")}
    jobs.fail(queue.root, **legacy_args(queue), reason="worker_unavailable", stopped=True)
    before = (queue.root / "state.json").read_bytes()
    with pytest.raises(jobs.JobProtocolError, match="native_alias_reused"):
        jobs.claim(queue.root, worker_id=queue.args["worker_id"])
    assert (queue.root / "state.json").read_bytes() == before
    replace_claim(queue, "fresh-retry")
    assert queue.claim["attempt"] == old_claim["attempt"] + 1
    assert queue.claim["lease_id"] != old_claim["lease_id"]
    new_value, _, new_schema = cold_response(queue.claim)
    assert not Draft202012Validator(new_schema).is_valid(old_value)
    assert not Draft202012Validator(old_schema).is_valid(new_value)
    assert original == {field: Path(old_claim[field]).read_bytes() for field in original}
    with pytest.raises(jobs.JobProtocolError, match="stale_lease"):
        jobs.started(queue.root, job_id=old_claim["job_id"], lease_id=old_claim["lease_id"],
                     worker_id="native-alias-1", observation_kind="host_turn_started")
    assert finish(queue)["status"] == "completed"


def test_completed_alias_cannot_be_used_for_another_job(queue_factory):
    queue = queue_factory(count=2)
    finish(queue)
    with pytest.raises(jobs.JobProtocolError, match="native_alias_reused"):
        jobs.claim(queue.root, worker_id=queue.args["worker_id"])
    replace_claim(queue, "fresh-second-job")
    assert queue.claim["attempt"] == 1
    assert finish(queue)["status"] == "completed"
    assert len(jobs.assemble(queue.root)["results"]) == 2


@pytest.mark.parametrize("offset", [-0.001, 0, 0.001])
def test_finite_lease_exact_completion_boundary(queue_factory, clock, offset):
    queue = queue_factory(lease_seconds=1)
    host_started(queue)
    host_ended(queue)
    write_response(queue, cold_response(queue.claim)[0])
    clock.now = queue.claim["deadline_unix"] + offset
    if offset < 0:
        assert jobs.complete(queue.root, **legacy_args(queue))["status"] == "completed"
    else:
        with pytest.raises(jobs.JobProtocolError, match="expired_lease"):
            jobs.complete(queue.root, **legacy_args(queue))
        assert jobs.snapshot(queue.root)["jobs"][0]["cancellation_pending"] is True


def test_expired_running_host_keeps_capacity_until_confirmed_stop(queue_factory, clock):
    queue = queue_factory(count=2, lease_seconds=1)
    host_started(queue)
    write_response(queue, cold_response(queue.claim)[0])
    clock.now = queue.claim["deadline_unix"]
    with pytest.raises(jobs.JobProtocolError, match="expired_lease"):
        host_ended(queue)
    assert jobs.claim(queue.root, worker_id="replacement") is None
    with pytest.raises(jobs.JobProtocolError, match="expired_lease"):
        jobs.fail(queue.root, **legacy_args(queue), reason="worker_cancelled")
    assert jobs.fail(queue.root, **legacy_args(queue), reason="worker_cancelled", stopped=True)["status"] == "queued"
    replace_claim(queue, "replacement")
    assert queue.claim["attempt"] == 2
    assert finish(queue)["status"] == "completed"


def test_cancellation_bars_late_result_and_preserves_original_clock(queue_factory):
    queue = queue_factory()
    host_started(queue)
    write_response(queue, cold_response(queue.claim)[0])
    jobs.invalidate(queue.root, "cancelled")
    for operation in (host_ended, lambda item: jobs.complete(item.root, **legacy_args(item))):
        with pytest.raises(jobs.JobProtocolError, match="queue_invalid"):
            operation(queue)
    assert jobs.snapshot(queue.root)["jobs"][0]["cancellation_pending"] is True
    jobs.fail(queue.root, **legacy_args(queue), reason="worker_cancelled", stopped=True)
    state = jobs.snapshot(queue.root)
    assert state["binding"] == queue.binding and state["status"] == "invalid"
    assert state["jobs"][0]["cancellation_pending"] is False
    assert not (queue.root / "response.json").exists()


def test_superseded_host_keeps_capacity_and_cannot_admit_old_labels(queue_factory):
    seed = queue_factory()
    first, later = synthetic.QueueTests.family_records()
    root = seed.root / "collecting-host"
    jobs.create(root, seed.binding, requested_workers=2)
    jobs.enqueue(root, synthetic.packet([first]), [first])
    jobs.capability(root, adapter_id="native-host", model_subagents=True, capacity=1, available_workers=1)
    seed.root = root
    replace_claim(seed, "early-host")
    old_claim = deepcopy(seed.claim)
    old_value, _, _ = cold_response(old_claim)
    host_started(seed)
    write_response(seed, old_value)
    jobs.enqueue(root, synthetic.packet([later]), [later])
    freeze(root, seed.binding, synthetic.packet([first, later]), [first, later])
    assert jobs.claim(root, worker_id="replacement") is None
    with pytest.raises(jobs.JobProtocolError, match="invalid_transition"):
        host_ended(seed)
    with pytest.raises(jobs.JobProtocolError, match="invalid_transition"):
        jobs.complete(root, **legacy_args(seed))
    jobs.fail(root, **legacy_args(seed), reason="worker_cancelled", stopped=True)
    sequence = 0
    while True:
        sequence += 1
        claim = jobs.claim(root, worker_id="replacement-%s" % sequence)
        if claim is None:
            break
        seed.claim = claim
        seed.args = dict(job_id=claim["job_id"], lease_id=claim["lease_id"], worker_id="replacement-%s" % sequence)
        assert finish(seed)["status"] == "completed"
    assert len(jobs.assemble(root)["results"]) == 6
    assert jobs.snapshot(root)["binding"] == seed.binding
    assert Path(old_claim["response_path"]).read_bytes() == jobs._bytes(old_value)


@pytest.mark.parametrize("capacity", [1, 2, 64])
def test_capacity_is_finite_and_clamped_to_requested_useful_work(queue_factory, capacity):
    queue = queue_factory(count=4)
    state = jobs.capability(queue.root, adapter_id="native-host", model_subagents=True,
                            capacity=capacity, available_workers=capacity)
    assert state["worker_limit"] == min(capacity, 2)
    second = jobs.claim(queue.root, worker_id="second")
    assert (second is not None) is (capacity > 1)
    assert jobs.claim(queue.root, worker_id="over-limit") is None
    assert jobs.snapshot(queue.root)["actual_model_workers"] == 0


@pytest.mark.parametrize("capacity", [0, 65])
def test_invalid_capacity_refuses_before_mutation(queue_factory, capacity):
    queue = queue_factory()
    before = (queue.root / "state.json").read_bytes()
    with pytest.raises(jobs.JobProtocolError, match="unsupported_adapter"):
        jobs.capability(queue.root, adapter_id="native-host", model_subagents=True,
                        capacity=capacity, available_workers=capacity)
    assert (queue.root / "state.json").read_bytes() == before


def test_retired_adapter_cannot_be_selected(queue_factory):
    queue = queue_factory()
    before = (queue.root / "state.json").read_bytes()
    with pytest.raises(jobs.JobProtocolError, match="unsupported_adapter"):
        jobs.capability(queue.root, adapter_id=RETIRED_ADAPTER, model_subagents=True,
                        capacity=1, available_workers=1)
    assert (queue.root / "state.json").read_bytes() == before


@pytest.mark.parametrize("command", ["snapshot", "capability", "claim", "started", "ended", "complete", "fail", "invalidate", "assemble"])
def test_persisted_retired_queue_has_no_generic_fallback(queue_factory, command):
    queue = queue_factory()
    state = jobs._json(queue.root / "state.json")
    state["capability"]["adapter_id"] = RETIRED_ADAPTER
    jobs._atomic(queue.root / "state.json", jobs._bytes(state))
    requests = {
        "snapshot": {},
        "capability": dict(adapter_id="native-host", model_subagents=True, capacity=1, available_workers=1),
        "claim": dict(worker_id="fresh-host"),
        "started": dict(legacy_args(queue), observation_kind="host_turn_started"),
        "ended": dict(legacy_args(queue), observation_kind="host_turn_ended"),
        "complete": legacy_args(queue),
        "fail": dict(legacy_args(queue), stopped=True),
        "invalidate": dict(reason="cancelled"),
        "assemble": {},
    }
    before = (queue.root / "state.json").read_bytes()
    with pytest.raises(jobs.JobProtocolError, match="unsupported_adapter"):
        cli.dispatch(queue.root, command, requests[command])
    assert (queue.root / "state.json").read_bytes() == before


def test_optional_app_server_keeps_generic_contract_and_reusable_alias(queue_factory):
    queue = queue_factory(count=2, adapter_id="codex-app-server-v1")
    assert Path(queue.claim["schema_path"]) == queue.root / "response.schema.json"
    assert Path(queue.claim["prompt_path"]) == queue.root / "prompt.xml"
    host_started(queue)
    legacy_response(queue)
    host_ended(queue)
    jobs.complete(queue.root, **legacy_args(queue))
    replace_claim(queue, "native-alias-1")
    assert queue.claim["attempt"] == 1
    assert Path(queue.claim["schema_path"]) == queue.root / "response.schema.json"
