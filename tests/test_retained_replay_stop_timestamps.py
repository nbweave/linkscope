"""Current predecessor timestamp rules without new route-proof or witness formats."""

import time
from types import SimpleNamespace

import pytest

from linkscope.pipeline import _retained_replay as retained
from linkscope.pipeline import _vendor_classification_jobs as jobs
from linkscope.pipeline import _vendor_classification_replay as replay
from tests import retained_replay_fakes as fakes
from tests import test_native_classification_leases as native_route
from tests import test_os_process_classification_route as process_route
from tests.test_native_classification_worker_handoff import freeze
from tests.test_vendor_classification_jobs import packet, receipt


def _job():
    return dict(job_id="synthetic-job", attempts=[dict(
        attempt=1, outcome="worker_cancelled", host_turn_start_unix=None,
        host_turn_end_unix=None, stop_confirmed_unix=None)])


@pytest.mark.parametrize("field", ["host_turn_start_unix", "host_turn_end_unix", "stop_confirmed_unix"])
@pytest.mark.parametrize("value", ["synthetic-terminal", True, False, {}, [], float("nan"),
                                  float("inf"), float("-inf"), 10 ** 400])
def test_malformed_timestamp_never_proves_a_predecessor_stopped(field, value):
    job = _job()
    job["attempts"][0].update(host_turn_end_unix=10, stop_confirmed_unix=10)
    job["attempts"][0][field] = value
    assert replay.worker_unresolved(job)
    assert replay.worker_unresolved(replay.disposition(job))


@pytest.mark.parametrize("field", ["host_turn_end_unix", "stop_confirmed_unix"])
@pytest.mark.parametrize("value", [0, 0.0, 10, 10.5])
def test_finite_terminal_and_zero_are_valid_without_inventing_missing_legacy_fields(field, value):
    job = _job()
    job["attempts"][0][field] = value
    assert not replay.worker_unresolved(job)
    assert not replay.worker_unresolved(replay.disposition(job))


@pytest.mark.parametrize("field", ["host_turn_end_unix", "stop_confirmed_unix"])
def test_terminal_before_a_recorded_start_is_unresolved(field):
    job = _job()
    job["attempts"][0].update(host_turn_start_unix=10)
    job["attempts"][0][field] = 9
    assert replay.worker_unresolved(job)
    job["attempts"][0][field] = 10
    assert not replay.worker_unresolved(job)


def test_persisted_stop_does_not_reapply_a_live_observation_clock_window(monkeypatch):
    monkeypatch.setattr(replay.time, "time", lambda: 100)
    job = _job()
    job["attempts"][0].update(host_turn_start_unix=120, host_turn_end_unix=130, stop_confirmed_unix=130)
    assert not replay.worker_unresolved(job)
    assert not replay.worker_unresolved(replay.disposition(job))


@pytest.mark.parametrize("route", ["legacy", "native-task", "os-process"])
def test_current_real_routes_keep_their_existing_terminal_timestamp_controls(tmp_path, monkeypatch, route):
    monkeypatch.setattr(jobs.process, "boot_probe", lambda: process_route.BOOT)
    queue = tmp_path / "queue"
    binding = process_route.binding_for(fakes._now())
    jobs.create(queue, binding, lease_seconds=1)
    records = [receipt(count=1)]
    freeze(queue, binding, packet(records), records)
    adapter = "synthetic-offline" if route == "legacy" else fakes.route_adapter(route)
    jobs.capability(queue, adapter_id=adapter, model_subagents=True, capacity=1, available_workers=1)
    claim = dict(jobs.claim(queue, worker_id="synthetic-timestamp"), worker="synthetic-timestamp")
    args = fakes._route_args(claim)
    if route == "legacy":
        jobs.started(queue, **fakes._legacy(claim), observation_kind="host_turn_started")
        # The public legacy owner route accepts exactly the existing five-second allowance.
        now = time.time()
        monkeypatch.setattr(jobs.time, "time", lambda: now)
        before = (queue / "state.json").read_bytes()
        with pytest.raises(jobs.JobProtocolError, match="^invalid_timestamp$"):
            jobs.fail(queue, **fakes._legacy(claim), stopped=True, at_unix=now + 5.001)
        assert (queue / "state.json").read_bytes() == before
        jobs.fail(queue, **fakes._legacy(claim), stopped=True, at_unix=now + 5)
    elif route == "native-task":
        jobs.bind_native_task(queue, **args, receipt=native_route.host_receipt(
            fakes._now(), creation=True, name="/root/synthetic_timestamp"))
        jobs.renew_native_task(queue, **args, receipt=native_route.host_receipt(
            fakes._now(), sequence=2, name="/root/synthetic_timestamp", status="running"),
            expected_deadline_unix=claim["deadline_unix"])
        jobs.native_task_terminal(queue, **args, receipt=native_route.host_receipt(
            fakes._now(), sequence=3, name="/root/synthetic_timestamp", status={"completed": None}),
            accept_result=False)
    else:
        jobs.bind_os_process(queue, **args, receipt=fakes._os_receipt(1, process_route.CREATED, 4242),
                             attempt_cap_seconds=600)
        jobs.renew_os_process(queue, **args, receipt=fakes._os_receipt(2, process_route.ALIVE, 4242),
                              expected_deadline_unix=claim["deadline_unix"])
        lease_end = fakes.read(queue / "state.json")["jobs"][0]["lease"]["deadline_unix"]
        monkeypatch.setattr(jobs.time, "time", lambda: lease_end + 10)
        jobs.os_process_exit(queue, **args, receipt=fakes._os_receipt(3, process_route.exited(), 4242),
                             accept_result=False)
    job = fakes.read(queue / "state.json")["jobs"][0]
    assert not replay.worker_unresolved(job)
    assert not replay.worker_unresolved(replay.disposition(job))
    before = (queue / "state.json").read_bytes()
    stopped_at = job["attempts"][-1]["stop_confirmed_unix"]
    monkeypatch.setattr(jobs.time, "time", lambda: stopped_at - 30)
    assert not replay.worker_unresolved(job)
    assert not replay.worker_unresolved(replay.disposition(job))
    assert (queue / "state.json").read_bytes() == before


def test_current_origin_and_saved_witness1_admission_survive_a_backward_clock_step(tmp_path, monkeypatch):
    origin = tmp_path / "origin" / "run-1"
    pipeline = fakes.collect_prefix(origin, origin="current")
    clock = SimpleNamespace(now=time.time() + 60)
    monkeypatch.setattr(jobs.time, "time", lambda: clock.now)
    fakes.drive_failed_queue(pipeline)
    stopped = retained.evaluate(origin)
    assert stopped["eligible"] and stopped["counts"]["carried_jobs"] == 0
    before = fakes.tree(origin)
    clock.now -= 30
    after_step = retained.evaluate(origin)
    assert after_step["eligible"] and after_step["counts"] == stopped["counts"]
    assert after_step["digest"] == stopped["digest"] and fakes.tree(origin) == before
    out = tmp_path / "saved-replay"
    retained.prepare(origin, out, replay_invocation=fakes.replay_invocation(clock.now - 1),
                     origin_job_id="synthetic-backward-clock", expected_digest=after_step["digest"])
    assert fakes.read(out / replay.NAME)["contract"] == replay.CONTRACT_V2
    assert fakes.read(out / replay.ORIGIN_NAME / replay.ACCEPTANCE_NAME)["contract"] == replay.ACCEPTANCE
    queue = out / jobs.QUEUE_NAME
    saved_before = (queue / "state.json").read_bytes()
    assert jobs.snapshot(queue)["status"] == "frozen"
    clock.now += 1
    assert jobs.snapshot(queue)["status"] == "frozen"
    assert (queue / "state.json").read_bytes() == saved_before


@pytest.fixture(scope="module")
def current_origin(tmp_path_factory):
    return fakes.build_origin(tmp_path_factory.mktemp("current-timestamp-origin"), origin="current")[0]


def test_noncarried_prior_attempt_with_malformed_terminal_refuses_origin(current_origin, tmp_path):
    origin = fakes.clone(current_origin, tmp_path / "origin")
    state = fakes.state_of(origin)
    job = next(item for item in state["jobs"] if len(item["attempts"]) == 2)
    job["attempts"][0]["host_turn_end_unix"] = "synthetic-terminal"
    fakes.save_state(origin, state)
    before = fakes.tree(origin)
    record = retained.evaluate(origin)
    assert not record["eligible"] and record["refusal"] == "origin_worker_unresolved"
    assert fakes.tree(origin) == before
