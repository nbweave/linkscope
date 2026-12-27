"""Official worker checks validate whole contributions without admitting them."""

from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from xml.etree import ElementTree

from jsonschema import Draft202012Validator
import pytest

from linkscope.pipeline import _vendor_classification_job_cli as cli
from linkscope.pipeline import _vendor_classification_jobs as jobs
from linkscope.pipeline.outdir_lock import WRITER_CLAIM_NAME
from tests import test_native_classification_worker_handoff as handoff
from tests.test_native_classification_leases import queue_factory as _queue_factory, legacy_args


REAL_TIME = time.time
BASE_CLAIM_FIELDS = {
    "job_id", "lease_id", "attempt", "packet_sha256", "session_sha256", "packet_path",
    "response_dir", "response_path", "prompt_path", "schema_path", "donor_count", "deadline_unix",
}
ACTION_FIELDS = {"check_argv", "started_argv", "ended_argv", "complete_argv", "protocol_cwd"}
MUTATORS = (
    "_alive", "_live_lease", "snapshot", "_expire_leases", "_invalidate", "_save", "_atomic",
    "_new", "_event", "_record_failure", "_peak_intervals", "complete", "started", "ended",
    "fail", "invalidate", "assemble", "metric", "accept_manual_response",
)


@pytest.fixture
def clock(monkeypatch):
    value = SimpleNamespace(now=REAL_TIME())
    monkeypatch.setattr(jobs.time, "time", lambda: value.now)
    return value


@pytest.fixture
def queue_factory(tmp_path, clock):
    build = _queue_factory.__wrapped__(tmp_path, clock)

    def native_host(**kwargs):
        kwargs.setdefault("adapter_id", "native-host")
        return build(**kwargs)

    return native_host


def artifact_bytes(queue):
    return {str(path.relative_to(queue.root)): path.read_bytes() for path in queue.root.rglob("*")
            if path.is_file() and path.name != WRITER_CLAIM_NAME}


@contextmanager
def unchanged(queue, monkeypatch):
    before = artifact_bytes(queue)

    def forbidden(*args, **kwargs):
        raise AssertionError("Worker check called a queue mutator")

    with monkeypatch.context() as guarded:
        for name in MUTATORS:
            guarded.setattr(jobs, name, forbidden)
        try:
            yield
        finally:
            assert artifact_bytes(queue) == before


def write_response(queue, value=None, *, payload=None):
    if payload is None:
        payload = jobs._bytes(value if value is not None else handoff.cold_response(queue.claim)[0])
    jobs._atomic(Path(queue.claim["response_path"]), payload)
    return payload


def observe(queue, stage):
    if stage in {"running", "returned", "completed"}:
        jobs.started(queue.root, **legacy_args(queue), observation_kind="host_turn_started")
    if stage in {"returned", "completed"}:
        jobs.ended(queue.root, **legacy_args(queue), observation_kind="host_turn_ended")
    if stage == "completed":
        jobs.complete(queue.root, **legacy_args(queue))


def run_claim_action(queue, command):
    return subprocess.run(queue.claim[command + "_argv"], cwd=queue.claim["protocol_cwd"],
                          capture_output=True, text=True, check=False)


@pytest.mark.parametrize("stage", ["leased", "running", "returned", "completed"])
def test_check_is_pure_metadata_in_each_current_contribution_state(queue_factory, monkeypatch, stage):
    queue = queue_factory(count=4)
    payload = write_response(queue)
    observe(queue, stage)
    with unchanged(queue, monkeypatch):
        result = cli.dispatch(queue.root, "check", legacy_args(queue))
    assert result == dict(status="VALID_RESPONSE", accepted=False, job_id=queue.claim["job_id"],
                          donors=2, response_sha256=sha256(payload).hexdigest())
    assert jobs._json(queue.root / "state.json")["jobs"][0]["status"] == stage


def test_check_accepts_canonical_reorder_and_cannot_complete_or_release_a_worker(queue_factory, monkeypatch):
    queue = queue_factory(count=4)
    value, _, _ = handoff.cold_response(queue.claim)
    value["results"].reverse()
    write_response(queue, value)
    with unchanged(queue, monkeypatch):
        assert jobs.check(queue.root, **legacy_args(queue))["accepted"] is False
    with pytest.raises(jobs.JobProtocolError, match="invalid_transition"):
        jobs.complete(queue.root, **legacy_args(queue))
    with pytest.raises(jobs.JobProtocolError, match="incomplete_shards"):
        jobs.assemble(queue.root)
    assert jobs.claim(queue.root, worker_id="must-stay-reserved") is None
    observe(queue, "running")
    with unchanged(queue, monkeypatch):
        assert jobs.check(queue.root, **legacy_args(queue))["status"] == "VALID_RESPONSE"
    with pytest.raises(jobs.JobProtocolError, match="invalid_transition"):
        jobs.complete(queue.root, **legacy_args(queue))
    jobs.ended(queue.root, **legacy_args(queue), observation_kind="host_turn_ended")
    assert jobs.complete(queue.root, **legacy_args(queue))["status"] == "completed"


@pytest.mark.parametrize("field", ["job_id", "lease_id", "worker_id"])
def test_wrong_owner_never_checks_or_changes_artifacts(queue_factory, monkeypatch, field):
    queue = queue_factory()
    write_response(queue)
    args = dict(legacy_args(queue), **{field: "foreign-owner"})
    reason = "unknown_job" if field == "job_id" else "stale_lease"
    with unchanged(queue, monkeypatch), pytest.raises(jobs.JobProtocolError, match=reason):
        jobs.check(queue.root, **args)


@pytest.mark.parametrize("field", ["session_sha256", "job_id", "lease_id", "attempt", "packet_sha256"])
def test_changed_response_assignment_refuses_without_mutation(queue_factory, monkeypatch, field):
    queue = queue_factory()
    value, _, schema = handoff.cold_response(queue.claim)
    value[field] = 2 if field == "attempt" else "f" * 64
    assert not Draft202012Validator(schema).is_valid(value)
    write_response(queue, value)
    with unchanged(queue, monkeypatch), pytest.raises(jobs.JobProtocolError, match="stale_shard_response"):
        jobs.check(queue.root, **legacy_args(queue))


@pytest.mark.parametrize("kind", ["missing", "duplicate", "foreign", "citation", "category", "network"])
def test_canonical_membership_and_evidence_failure_remains_authoritative(queue_factory, monkeypatch, kind):
    queue = queue_factory(count=4)
    value, supplied, schema = handoff.cold_response(queue.claim, category="articles")
    if kind == "missing":
        value["results"].pop()
    elif kind == "duplicate":
        value["results"][1] = deepcopy(value["results"][0])
    elif kind == "foreign":
        value["results"][0]["donor_id"] = "foreign-donor"
    elif kind == "citation":
        value["results"][0]["evidence_refs"][0]["row_id"] = supplied["donors"][1]["rows"][0]["row_id"]
        Draft202012Validator(schema).validate(value)
    elif kind == "category":
        value["results"][0]["category"] = "not-a-category"
    else:
        value["results"][0]["network_refs"] = [dict(family_id="f:" + "f" * 64, summary_sha256="f" * 64)]
        Draft202012Validator(schema).validate(value)
    write_response(queue, value)
    reason = "shard_membership_mismatch" if kind in {"missing", "duplicate", "foreign"} else "invalid_shard_response"
    with unchanged(queue, monkeypatch), pytest.raises(jobs.JobProtocolError, match=reason):
        jobs.check(queue.root, **legacy_args(queue))


@pytest.mark.parametrize("kind", ["duplicate_root", "duplicate_result", "nan", "infinity", "exponent", "malformed"])
def test_strict_json_failure_never_changes_artifacts(queue_factory, monkeypatch, kind):
    queue = queue_factory()
    value = handoff.cold_response(queue.claim)[0]
    text = json.dumps(value)
    if kind == "duplicate_root":
        text = text.replace('"results":', '"results": [], "results":', 1)
        assert json.loads(text) == value  # The retired helper accepted this ambiguity.
    elif kind == "duplicate_result":
        text = text.replace('"confidence": "low"', '"confidence": "high", "confidence": "low"', 1)
        assert json.loads(text) == value
    elif kind in {"nan", "infinity", "exponent"}:
        text = text.replace('"confidence": "low"', '"confidence": ' + {
            "nan": "NaN", "infinity": "Infinity", "exponent": "1e1000"}[kind], 1)
    else:
        text = "not JSON"
    write_response(queue, payload=text.encode())
    with unchanged(queue, monkeypatch), pytest.raises(jobs.JobProtocolError, match="invalid_json"):
        jobs.check(queue.root, **legacy_args(queue))


@pytest.mark.parametrize("kind", ["missing", "oversized", "symlink", "hardlink"])
def test_artifact_failures_are_finite_cli_errors_with_no_excerpts(queue_factory, monkeypatch, capsys, kind):
    queue = queue_factory()
    path = Path(queue.claim["response_path"])
    if kind == "oversized":
        write_response(queue, payload=b" " * (jobs.MAX_RESPONSE_BYTES + 1))
    elif kind in {"symlink", "hardlink"}:
        target = queue.root / "synthetic-response-target.json"
        jobs._new(target, jobs._bytes(handoff.cold_response(queue.claim)[0]))
        if kind == "symlink":
            path.symlink_to(target)
        else:
            os.link(target, path)
    with unchanged(queue, monkeypatch):
        code = cli.main(queue.claim["check_argv"][3:])
    assert code == 1
    output = capsys.readouterr()
    error = json.loads(output.out)
    assert error == {"error": {"missing": "job_protocol_failed", "oversized": "invalid_artifact",
                               "symlink": "unsafe_path", "hardlink": "invalid_artifact"}[kind]}
    assert output.err == ""


def test_symlinked_queue_refuses_before_acquiring_its_lock(queue_factory, tmp_path, monkeypatch):
    queue = queue_factory()
    write_response(queue)
    alias = tmp_path / "queue-alias"
    alias.symlink_to(queue.root, target_is_directory=True)
    with unchanged(queue, monkeypatch), pytest.raises(jobs.JobProtocolError, match="unsafe_path"):
        jobs.check(alias, **legacy_args(queue))


@pytest.mark.parametrize("field", ["prompt_path", "schema_path", "packet_path", "canonical_prompt", "canonical_schema"])
def test_tampered_policy_and_assignment_artifacts_refuse(queue_factory, monkeypatch, field):
    queue = queue_factory()
    write_response(queue)
    path = ({"canonical_prompt": queue.root / "prompt.xml", "canonical_schema": queue.root / "response.schema.json"}[field]
            if field.startswith("canonical") else Path(queue.claim[field]))
    jobs._atomic(path, path.read_bytes() + b"\n")
    reason = ("contract_changed" if field.startswith("canonical") else
              "packet_changed" if field == "packet_path" else "worker_contract_changed")
    with unchanged(queue, monkeypatch), pytest.raises(jobs.JobProtocolError, match=reason):
        jobs.check(queue.root, **legacy_args(queue))


def test_completed_response_hash_cannot_be_changed_by_check(queue_factory, monkeypatch):
    queue = queue_factory()
    write_response(queue)
    observe(queue, "completed")
    value = handoff.cold_response(queue.claim)[0]
    value["results"][0]["reason"] = "A changed but otherwise valid synthetic reason."
    write_response(queue, value)
    with unchanged(queue, monkeypatch), pytest.raises(jobs.JobProtocolError, match="response_changed"):
        jobs.check(queue.root, **legacy_args(queue))


@pytest.mark.parametrize("status", ["queued", "failed", "invalid", "superseded", "cancelling"])
def test_noncurrent_job_dispositions_refuse_without_cleanup(queue_factory, monkeypatch, status):
    queue = queue_factory()
    write_response(queue)
    state = jobs._json(queue.root / "state.json")
    state["jobs"][0]["status"] = status
    jobs._save(queue.root, state)
    with unchanged(queue, monkeypatch), pytest.raises(jobs.JobProtocolError, match="invalid_transition"):
        jobs.check(queue.root, **legacy_args(queue))


@pytest.mark.parametrize("kind", ["cancelled", "assembled", "pending"])
def test_invalid_queue_or_pending_cancellation_refuses_without_disposition_change(queue_factory, monkeypatch, kind):
    queue = queue_factory()
    write_response(queue)
    if kind == "cancelled":
        jobs.invalidate(queue.root, "cancelled")
    else:
        state = jobs._json(queue.root / "state.json")
        if kind == "assembled":
            state["status"] = "assembled"
        else:
            state["jobs"][0]["cancellation_pending"] = True
        jobs._save(queue.root, state)
    reason = "queue_invalid" if kind == "cancelled" else "invalid_transition"
    with unchanged(queue, monkeypatch), pytest.raises(jobs.JobProtocolError, match=reason):
        jobs.check(queue.root, **legacy_args(queue))


@pytest.mark.parametrize("kind", ["global", "lease"])
@pytest.mark.parametrize("offset", [-0.001, 0, 0.001])
def test_exact_expiry_boundary_never_extends_time_or_invalidates_queue(queue_factory, clock, monkeypatch, kind, offset):
    queue = queue_factory(global_seconds=30 if kind == "global" else None)
    write_response(queue)
    clock.now = (queue.binding["deadline_unix"] if kind == "global" else queue.claim["deadline_unix"]) + offset
    with unchanged(queue, monkeypatch):
        if offset < 0:
            assert jobs.check(queue.root, **legacy_args(queue))["status"] == "VALID_RESPONSE"
        else:
            with pytest.raises(jobs.JobProtocolError, match="queue_expired" if kind == "global" else "expired_lease"):
                jobs.check(queue.root, **legacy_args(queue))


@pytest.mark.parametrize("kind", ["global", "lease"])
def test_expiry_crossing_validation_refuses_without_calling_mutators(queue_factory, clock, monkeypatch, kind):
    queue = queue_factory(global_seconds=30 if kind == "global" else None)
    write_response(queue)
    original = jobs._envelope

    def crossing(*args):
        result = original(*args)
        clock.now = queue.binding["deadline_unix"] if kind == "global" else queue.claim["deadline_unix"]
        return result

    monkeypatch.setattr(jobs, "_envelope", crossing)
    with unchanged(queue, monkeypatch), pytest.raises(
            jobs.JobProtocolError, match="queue_expired" if kind == "global" else "expired_lease"):
        jobs.check(queue.root, **legacy_args(queue))


@pytest.mark.parametrize("kind", ["cancelled", "superseded", "owner", "attempt", "packet", "session"])
def test_post_validation_state_and_assignment_are_rechecked(queue_factory, monkeypatch, kind):
    queue = queue_factory()
    write_response(queue)
    original, calls = jobs._load, []

    def reloaded(root):
        state = original(root)
        calls.append(None)
        if len(calls) == 2:
            if kind == "cancelled":
                state["status"] = "invalid"
            elif kind == "superseded":
                state["jobs"][0]["status"] = "superseded"
            elif kind == "owner":
                state["jobs"][0]["lease"]["worker_id"] = "foreign-owner"
            elif kind == "attempt":
                state["jobs"][0]["attempt"] += 1
            elif kind == "packet":
                state["jobs"][0]["packet_sha256"] = "f" * 64
            else:
                state["session_sha256"] = "f" * 64
        return state

    monkeypatch.setattr(jobs, "_load", reloaded)
    reason = {"cancelled": "queue_invalid", "superseded": "invalid_transition", "owner": "stale_lease"}.get(
        kind, "stale_shard_response")
    with unchanged(queue, monkeypatch), pytest.raises(jobs.JobProtocolError, match=reason):
        jobs.check(queue.root, **legacy_args(queue))
    assert len(calls) == 2


def test_unrelated_family_whole_shard_failure_cannot_fall_back_to_valid_donors(queue_factory, monkeypatch):
    queue = queue_factory(count=4)
    value, packet, schema = handoff.cold_response(queue.claim)
    packet["network_families"].append(dict(family_id="unrelated-family", member_donor_ids=["foreign-donor"]))
    state = jobs._json(queue.root / "state.json")
    identity = state["final"]["identity"]
    with pytest.raises(jobs.JobProtocolError, match="invalid_shard_response"):
        jobs._validate_results(value["results"], packet, identity)
    for donor, result in zip(packet["donors"], value["results"], strict=True):
        single = dict(packet, donors=[donor], network_families=[])
        jobs._validate_results([result], single, identity)  # Retired diagnostic fallback would report success.
    payload = jobs._bytes(packet)
    digest = sha256(payload).hexdigest()
    jobs._atomic(Path(queue.claim["packet_path"]), payload)
    state["jobs"][0]["packet_sha256"] = digest
    schema["properties"]["packet_sha256"]["const"] = digest
    schema_bytes = jobs._bytes(schema)
    jobs._atomic(Path(queue.claim["schema_path"]), schema_bytes)
    state["jobs"][0]["attempts"][-1]["worker_contract"]["schema_sha256"] = sha256(schema_bytes).hexdigest()
    jobs._save(queue.root, state)
    value["packet_sha256"] = digest
    write_response(queue, value)
    with unchanged(queue, monkeypatch), pytest.raises(jobs.JobProtocolError, match="invalid_shard_response"):
        jobs.check(queue.root, **legacy_args(queue))


def test_pbn_family_support_is_checked_without_returning_baseline_labels(tmp_path, monkeypatch, clock):
    queue = handoff.queue_factory.__wrapped__(tmp_path)(records=[handoff.offered_receipt()], frozen=True)
    queue.args = dict(job_id=queue.claim["job_id"], lease_id=queue.claim["lease_id"], worker_id=queue.worker_id)
    value, _, schema = handoff.pbn_response(queue.claim)
    write_response(queue, value)
    with unchanged(queue, monkeypatch):
        assert jobs.check(queue.root, **legacy_args(queue))["donors"] == 3
    value["results"][0]["network_refs"][0]["summary_sha256"] = "f" * 64
    Draft202012Validator(schema).validate(value)
    write_response(queue, value)
    with unchanged(queue, monkeypatch), pytest.raises(jobs.JobProtocolError, match="invalid_shard_response"):
        jobs.check(queue.root, **legacy_args(queue))


def test_native_host_claim_has_exact_ready_commands_and_worker_permission(queue_factory):
    queue = queue_factory()
    assert set(queue.claim) == BASE_CLAIM_FIELDS | ACTION_FIELDS
    assert queue.claim["protocol_cwd"] == str(Path(jobs.__file__).resolve().parents[2])
    for command in ("check", "started", "ended", "complete"):
        argv = queue.claim[command + "_argv"]
        assert argv[:7] == [sys.executable, "-m", "linkscope.pipeline._vendor_classification_job_cli",
                            command, "--queue", str(queue.root), "--json"]
        request = jobs.decode(argv[7].encode())
        expected = legacy_args(queue)
        if command in {"started", "ended"}:
            expected["observation_kind"] = "host_turn_" + command
        assert request == expected and len(argv) == 8
    task = ElementTree.fromstring(Path(queue.claim["prompt_path"]).read_bytes()).find("task").text
    assert "official read-only check command" in task
    assert "cannot accept labels" in task
    assert "Only the trusted coordinator executes started, ended and complete" in task


@pytest.mark.parametrize("adapter", ["native-task-once-v1:synthetic-coordinator-epoch", "codex-app-server-v1", "synthetic-legacy"])
def test_other_adapter_claim_shapes_and_optional_native_prompt_are_unchanged(queue_factory, adapter):
    queue = queue_factory(adapter_id=adapter)
    assert set(queue.claim) == BASE_CLAIM_FIELDS
    if adapter.startswith("native-task-once-v1:"):
        task = ElementTree.fromstring(Path(queue.claim["prompt_path"]).read_bytes()).find("task").text
        assert "official read-only check command" not in task


def test_ready_argv_runs_official_check_and_trusted_lifecycle_without_helper_files(queue_factory):
    queue = queue_factory()
    missing = run_claim_action(queue, "check")
    assert missing.returncode == 1 and json.loads(missing.stdout) == {"error": "job_protocol_failed"}
    assert missing.stderr == ""
    write_response(queue)
    before = artifact_bytes(queue)
    checked = run_claim_action(queue, "check")
    assert checked.returncode == 0 and json.loads(checked.stdout)["accepted"] is False
    assert checked.stderr == "" and artifact_bytes(queue) == before
    premature = run_claim_action(queue, "complete")
    assert premature.returncode == 1 and json.loads(premature.stdout) == {"error": "invalid_transition"}
    for command in ("started", "ended", "complete"):
        result = run_claim_action(queue, command)
        assert result.returncode == 0 and result.stderr == ""
    assert jobs._json(queue.root / "state.json")["jobs"][0]["status"] == "completed"
    assert len(jobs.assemble(queue.root)["results"]) == 1
    assert not any("helper" in name or "request" in name for name in artifact_bytes(queue))


def test_serve_exposes_check_with_finite_metadata_and_finite_failure(queue_factory, monkeypatch):
    queue = queue_factory()
    write_response(queue)
    requests = [dict(id="valid", command="check", request=legacy_args(queue)),
                dict(id="foreign", command="check", request=dict(legacy_args(queue), worker_id="foreign"))]
    stdin = SimpleNamespace(buffer=io.BytesIO(b"".join(jobs._bytes(request).replace(b"\n", b"") + b"\n"
                                                   for request in requests)))
    stdout = io.StringIO()
    monkeypatch.setattr(cli.sys, "stdin", stdin)
    monkeypatch.setattr(cli.sys, "stdout", stdout)
    with unchanged(queue, monkeypatch):
        assert cli.serve(queue.root) == 0
    outputs = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert outputs[0]["id"] == "valid" and outputs[0]["result"]["accepted"] is False
    assert outputs[1] == {"id": "foreign", "error": "stale_lease"}
