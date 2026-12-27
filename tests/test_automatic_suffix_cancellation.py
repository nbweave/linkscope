"""Guarded automatic-session cancellation across source-free continuations."""

from contextlib import redirect_stderr, redirect_stdout
from contextlib import contextmanager
from datetime import date
import importlib
import io
import json
from pathlib import Path
import sys
import subprocess
from threading import Event, Thread
import time

import pytest

from linkscope.launch import runtime, security, session, session_protocol as protocol, spec
from linkscope.launch import _continuation_cancel as continuation
from linkscope.launch.inputs import LaunchError
from linkscope.pipeline import _vendor_classification_jobs as jobs, vendor_classification as vendor
from linkscope.sources import ahrefs
from tests.donor_read_fakes import write_author_response
from tests.offline_ahrefs import DUMMY_API_KEY
from tests.test_vendor_context_collection import ContextTransport


def _offline(args, **_kwargs):
    module = args[2]
    target = {"linkscope.pipeline": "linkscope.pipeline.__main__", "linkscope.narrative": "linkscope.narrative.cli"}.get(module, module)
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        code = importlib.import_module(target).main(args[3:])
    return runtime.InvokeResult(code or 0, output.getvalue(), errors.getvalue())


def _complete_jobs(queue):
    jobs.capability(queue, adapter_id="synthetic-cancel", model_subagents=True, capacity=1, available_workers=1)
    count = 0
    while True:
        alias = "synthetic-cancel-%s" % count
        claim = jobs.claim(queue, worker_id=alias)
        if claim is None:
            break
        fields = {name: claim[name] for name in ("job_id", "lease_id")}
        fields["worker_id"] = alias
        jobs.started(queue, **fields, observation_kind="host_turn_started")
        packet = jobs.decode(Path(claim["packet_path"]).read_bytes())
        results = [dict(donor_id=row["donor_id"], category="other", confidence="low",
                        reason="Synthetic cancellation fixture abstention.", evidence_refs=[], network_refs=[])
                   for row in packet["donors"]]
        envelope = dict(contract=jobs.SHARD_CONTRACT,
                        **{name: claim[name] for name in ("job_id", "lease_id", "attempt", "packet_sha256", "session_sha256")},
                        results=results)
        jobs._new(Path(claim["response_path"]), jobs._bytes(envelope))
        jobs.ended(queue, **fields, observation_kind="host_turn_ended")
        jobs.complete(queue, **fields)
        count += 1
    assert count > 0


def _workflow(monkeypatch, run, *, output="host", on_ready=None):
    real_source = ahrefs.AhrefsSource
    transports, keys, statuses, frozen = [], [], [], {}

    def source_factory(*, api_key, **kwargs):
        assert api_key == DUMMY_API_KEY
        transport = ContextTransport()
        transports.append(transport)
        return real_source(api_key=api_key, transport=transport, retries=0,
                           today=date(2026, 9, 15), **kwargs)

    def host(state):
        statuses.append(state["status"])
        if state["status"] in {"AWAITING_CLASSIFICATION_RESPONSE", "AWAITING_HOST_RESPONSE"}:
            frozen["calls"] = [len(item.calls) for item in transports]
            for name in ("raw.json", "run-start.json"):
                frozen[name] = (run / "pipeline" / name).read_bytes()
            frozen["session-start.json"] = (run / "session-start.json").read_bytes()
            if state["status"] == "AWAITING_CLASSIFICATION_RESPONSE":
                _complete_jobs(Path(state["result"]["host_queue"]))
            else:
                write_author_response(Path(state["result"]["handoff"]))
                frozen["upstream"] = runtime._host_upstream_snapshot(run / "pipeline")
            protocol.send(run, "continue")
            if on_ready:
                on_ready(state)

    monkeypatch.setattr(ahrefs, "AhrefsSource", source_factory)
    value = dict(domain="client.example", competitors=["rival-a.example", "rival-b.example", "rival-c.example"],
                 geo="tier1", vertical="standard", country_code="US", classification="host",
                 output=output, donor_reads=False)
    result = session.automatic(value, run, key_reader=lambda: keys.append(1) or DUMMY_API_KEY, emit=host)
    assert keys == [1] and len(transports) == 1
    assert [len(item.calls) for item in transports] == frozen["calls"]
    for name in ("raw.json", "run-start.json"):
        assert (run / "pipeline" / name).read_bytes() == frozen[name]
    assert (run / "session-start.json").read_bytes() == frozen["session-start.json"]
    if "upstream" in frozen:
        assert runtime._host_upstream_snapshot(run / "pipeline") == frozen["upstream"]
    assert DUMMY_API_KEY not in json.dumps(result)
    return result, statuses


@pytest.mark.parametrize("stage", ["assembly", "classification", "narrative", "report", "report_complete"])
def test_cancel_after_continue_withholds_fresh_output(monkeypatch, tmp_path, stage):
    run = tmp_path / "run"
    seen = []

    def cancel():
        protocol.send(run, "cancel")
        protocol.send(run, "cancel")
        seen.append(stage)

    def offline(args, **kwargs):
        selected = ((stage == "classification" and "--continue-classification" in args)
                    or (stage == "narrative" and args[2:4] == ["linkscope.narrative", "finalize"])
                    or (stage in {"report", "report_complete"} and "--force-from=report" in args))
        if selected and stage != "report_complete":
            cancel()
        result = _offline(args, **kwargs)
        if selected and stage == "report_complete":
            assert (run / "pipeline" / "report.xlsx").is_file()
            cancel()
        return result

    monkeypatch.setattr(runtime, "offline_invoke", offline)
    if stage == "assembly":
        original = vendor.assemble_jobs
        def assemble(*args, **kwargs):
            cancel()
            return original(*args, **kwargs)
        monkeypatch.setattr(vendor, "assemble_jobs", assemble)
    result, statuses = _workflow(monkeypatch, run)
    assert seen == [stage]
    assert result["status"] == "CANCELLED", result
    assert statuses[-1] == "CANCELLED" and "FINISHED" not in statuses
    assert "result" not in result
    assert not (run / "pipeline" / "report.xlsx").exists()
    assert not (run / "pipeline" / "report-binding.json").exists()
    assert not (run / "finish-result.json").exists()


@pytest.mark.parametrize("output", ["host", "deterministic"])
def test_normal_suffix_positive_control(monkeypatch, tmp_path, output):
    monkeypatch.setattr(runtime, "offline_invoke", _offline)
    result, statuses = _workflow(monkeypatch, tmp_path / "run", output=output)
    assert result["status"] == "FINISHED", result
    assert statuses[-1] == "FINISHED"
    assert (tmp_path / "run" / "pipeline" / "report.xlsx").is_file()


def _guarded_args(script, *arguments):
    guard = "import sys;from tools.offline_tests import _deny_network;sys.addaudithook(_deny_network);"
    return [sys.executable, "-c", guard + script, *map(str, arguments)]


@pytest.mark.parametrize("suffix", ["classification", "report"])
def test_cancel_terminates_actual_owned_suffix_child(monkeypatch, tmp_path, suffix):
    run = tmp_path / "run"
    marker, escaped = tmp_path / "started", tmp_path / "escaped"
    child_handles, errors = [], []
    original_popen = subprocess.Popen

    def owned_popen(*args, **kwargs):
        child = original_popen(*args, **kwargs)
        child_handles.append(child)
        return child

    def offline(args, **kwargs):
        selected = "--continue-classification" in args if suffix == "classification" else "--force-from=report" in args
        if not selected:
            return _offline(args, **kwargs)
        child_args = _guarded_args(
            "from pathlib import Path;import os,time;"
            "Path(sys.argv[1]).write_text(str(os.getpid()));time.sleep(10);"
            "Path(sys.argv[2]).write_text('cancel escaped')", marker, escaped)
        with security.child_environment() as (env, redact):
            return runtime.invoke(child_args, env=env, redact=redact, timeout=15)

    def cancel_when_ready():
        end = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < end:
            time.sleep(0.01)
        if marker.exists():
            try:
                protocol.send(run, "cancel")
            except Exception as error:
                errors.append(error)
        else:
            errors.append(AssertionError("Owned child did not start within bounded wait."))

    monkeypatch.setattr(subprocess, "Popen", owned_popen)
    monkeypatch.setattr(runtime, "offline_invoke", offline)
    canceller = Thread(target=cancel_when_ready, daemon=True)
    canceller.start()
    started = time.monotonic()
    try:
        result, statuses = _workflow(monkeypatch, run)
    finally:
        canceller.join(timeout=1)
        for child in child_handles:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=1)
    assert not errors and marker.is_file()
    assert time.monotonic() - started < 7
    assert result["status"] == "CANCELLED", result
    assert statuses[-1] == "CANCELLED"
    assert len(child_handles) == 1 and child_handles[0].returncode is not None
    assert not escaped.exists() and not (run / "pipeline/report.xlsx").exists()


def test_private_scope_prevents_start_and_does_not_signal_unowned_child(tmp_path):
    unrelated = subprocess.Popen(_guarded_args("import time;time.sleep(10)"), cwd=runtime.REPO_ROOT)
    cancelled = Event()
    cancelled.set()
    try:
        with pytest.raises(KeyboardInterrupt):
            with continuation.continuation_cancellation(cancelled, lambda: False):
                continuation.run_child(_guarded_args("raise AssertionError('must not start')"),
                                       cwd=runtime.REPO_ROOT, env={}, timeout=1)
        assert unrelated.poll() is None
    finally:
        unrelated.terminate()
        unrelated.wait(timeout=1)
    assert not continuation.active()


def test_private_scope_cancels_and_reaps_real_guarded_child(monkeypatch, tmp_path):
    marker, escaped = tmp_path / "child-start", tmp_path / "child-escaped"
    event, errors, owned = Event(), [], []
    original = subprocess.Popen

    def record(*args, **kwargs):
        child = original(*args, **kwargs)
        owned.append(child)
        return child

    def cancel():
        end = time.monotonic() + 2
        while not marker.exists() and time.monotonic() < end:
            time.sleep(0.01)
        if not marker.exists():
            errors.append("Guarded child failed to start")
        event.set()

    monkeypatch.setattr(subprocess, "Popen", record)
    thread = Thread(target=cancel, daemon=True)
    thread.start()
    started = time.monotonic()
    args = _guarded_args("from pathlib import Path;import time;"
                         "Path(sys.argv[1]).write_text('ready');time.sleep(10);"
                         "Path(sys.argv[2]).write_text('escaped')", marker, escaped)
    try:
        with pytest.raises(KeyboardInterrupt):
            with continuation.continuation_cancellation(event, lambda: False):
                continuation.run_child(args, cwd=runtime.REPO_ROOT, env={}, timeout=3)
    finally:
        thread.join(timeout=1)
        for child in owned:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=1)
    assert not errors and marker.exists()
    assert time.monotonic() - started < 2
    assert len(owned) == 1 and owned[0].returncode is not None
    assert not escaped.exists() and not continuation.active()


def test_private_scope_timeout_reaps_child_without_extending_clock(tmp_path):
    start = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        with continuation.continuation_cancellation(Event(), lambda: False):
            continuation.run_child(_guarded_args("import time;time.sleep(10)"),
                                   cwd=runtime.REPO_ROOT, env={}, timeout=0.05)
    assert time.monotonic() - start < 1
    assert not continuation.active()


def test_stale_command_after_terminal_publication_is_refused(monkeypatch, tmp_path):
    run = spec.save(dict(version=2, domain="client.example", geo="tier1", vertical="standard",
                         country_code="US", competitors=["a.example", "b.example", "c.example"]), tmp_path / "run")
    row = protocol.create(run, spec.load(run), "a" * 32)
    protocol.publish(row, 1, {"status": "AWAITING_HOST_RESPONSE"})
    original = protocol.locked

    @contextmanager
    def completed_before_lock(directory):
        with original(directory) as claim:
            protocol.publish(row, 2, {"status": "FINISHED"})
            yield claim

    monkeypatch.setattr(protocol, "locked", completed_before_lock)
    with pytest.raises(LaunchError, match="terminal"):
        protocol.send(run, "cancel")
    assert not protocol.cancelled(row)
    assert not list((run / ".session-control").glob("command-*.json"))


def test_terminal_publication_reconciles_cancel_holding_control_lock(monkeypatch, tmp_path):
    run = spec.save(dict(version=2, domain="client.example", geo="tier1", vertical="standard",
                         country_code="US", competitors=["a.example", "b.example", "c.example"]), tmp_path / "run")
    request = spec.load(run)
    row = protocol.create(run, request, "b" * 32)
    owner = session.AutomaticSession(run, request, row, key_reader=None, emit=None)
    owner.publish("AWAITING_HOST_RESPONSE")
    entered, release, errors = Event(), Event(), []
    original = protocol.new_record

    def delayed_record(path, value):
        if path.name.startswith("command-"):
            entered.set()
            assert release.wait(timeout=1)
        return original(path, value)

    def cancel():
        try:
            protocol.send(run, "cancel")
        except Exception as error:
            errors.append(error)

    monkeypatch.setattr(protocol, "new_record", delayed_record)
    sender = Thread(target=cancel, daemon=True)
    sender.start()
    assert entered.wait(timeout=1)
    releaser = Thread(target=lambda: (time.sleep(0.1), release.set()), daemon=True)
    releaser.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            owner.publish("FINISHED", result={"status": "OK"})
    finally:
        release.set()
        sender.join(timeout=1)
        releaser.join(timeout=1)
    assert not errors and not sender.is_alive()
    assert owner._cancelled_result()["status"] == "CANCELLED"
    assert protocol.status(run)["status"] == "CANCELLED"
    assert not any(protocol.strict_json(path)["status"] == "FINISHED"
                   for path in (run / ".session-control").glob("status-*.json"))


def test_cancel_cleanup_failure_withholds_success_and_can_recover(monkeypatch, tmp_path):
    run = tmp_path / "run"
    original_rename = Path.rename
    failed = []

    def refuse_quarantine(path, target):
        if path.name == "report.xlsx":
            failed.append(path)
            raise OSError("Synthetic quarantine failure")
        return original_rename(path, target)

    def offline(args, **kwargs):
        result = _offline(args, **kwargs)
        if "--force-from=report" in args:
            protocol.send(run, "cancel")
        return result

    monkeypatch.setattr(Path, "rename", refuse_quarantine)
    monkeypatch.setattr(runtime, "offline_invoke", offline)
    result, _statuses = _workflow(monkeypatch, run)
    assert result["status"] == "CANCELLED" and failed
    assert not (run / "pipeline/report.xlsx").exists()
    assert not (run / "finish-result.json").exists()
    # Recovery is explicit and source-free; it retains the complete host basis.
    monkeypatch.setattr(runtime, "offline_invoke", _offline)
    monkeypatch.setattr(ahrefs, "AhrefsSource", lambda **_: pytest.fail("source replay"))
    recovered = runtime.finish(run)
    assert recovered["returncode"] == 0 and recovered["provisional_report"]
    assert (run / "pipeline/report.xlsx").is_file()


@pytest.mark.parametrize("action", ["cancel", "close"])
def test_cancel_before_assembly_starts_no_suffix(monkeypatch, tmp_path, action):
    run = tmp_path / "run"
    monkeypatch.setattr(runtime, "offline_invoke", _offline)
    original = vendor.assemble_jobs
    entered = []

    def assemble(*args, **kwargs):
        entered.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(vendor, "assemble_jobs", assemble)
    result, _states = _workflow(monkeypatch, run,
                               on_ready=lambda state: protocol.send(run, action))
    assert result["status"] == "CANCELLED"
    assert not entered and not (run / "pipeline/report.xlsx").exists()


def test_failed_owned_signals_retain_exact_child_and_block_recovery(monkeypatch, tmp_path):
    marker, owner = tmp_path / "unconfirmed-child", tmp_path / "owner"
    event, children, errors = Event(), [], []
    original = subprocess.Popen

    def refuse():
        raise OSError("Synthetic owned signal refusal")

    def record(*args, **kwargs):
        child = original(*args, **kwargs)
        children.append(child)
        child.terminate = refuse
        child.kill = refuse
        return child

    def cancel():
        end = time.monotonic() + 2
        while not marker.exists() and time.monotonic() < end:
            time.sleep(0.01)
        if not marker.exists():
            errors.append("Child did not start")
        event.set()

    monkeypatch.setattr(subprocess, "Popen", record)
    watcher = Thread(target=cancel, daemon=True)
    watcher.start()
    args = _guarded_args("from pathlib import Path;import time;"
                         "Path(sys.argv[1]).write_text('ready');time.sleep(20)", marker)
    started = time.monotonic()
    try:
        with pytest.raises(continuation.OwnedChildStopUnconfirmed) as failed:
            with continuation.continuation_cancellation(event, lambda: False, owner=owner):
                continuation.run_child(args, cwd=runtime.REPO_ROOT, env={}, timeout=5)
        assert len(children) == 1 and children[0].poll() is None
        assert failed.value.child is children[0]
        assert continuation.retained_children(owner) == (children[0],)
        with pytest.raises(LaunchError, match="blocked"):
            continuation.assert_reconciled(owner)
        with pytest.raises(continuation.OwnedChildStopUnconfirmed):
            continuation.reconcile_owned_children(owner)
        assert continuation.retained_children(owner) == (children[0],)
        assert not continuation.active()
        assert time.monotonic() - started < 2 and not errors
    finally:
        watcher.join(timeout=1)
        for child in children:
            if child.poll() is None:
                original.kill(child)
                child.wait(timeout=1)
        continuation.reconcile_owned_children(owner)
    assert not continuation.retained_children(owner)
    continuation.assert_reconciled(owner)


def test_unconfirmed_owned_stop_is_failed_not_cancelled(monkeypatch, tmp_path):
    run = tmp_path / "run"
    owned = object()

    def offline(args, **kwargs):
        if "--force-from=report" in args:
            protocol.send(run, "cancel")
            raise continuation.OwnedChildStopUnconfirmed(owned)
        return _offline(args, **kwargs)

    monkeypatch.setattr(runtime, "offline_invoke", offline)
    result, statuses = _workflow(monkeypatch, run)
    assert result["status"] == "FAILED" and statuses[-1] == "FAILED"
    assert "CANCELLED" not in statuses and "FINISHED" not in statuses
    assert "result" not in result and result["notice"].startswith("Continuation blocked:")
    assert protocol.strict_json(run / "continuation-blocked.json")["reason"] == "owned_child_stop_unconfirmed"
    with pytest.raises(LaunchError, match="blocked"):
        continuation.assert_reconciled(run)


def test_actual_unconfirmed_stop_retains_run_owner_after_session_failure(monkeypatch, tmp_path):
    run, marker = tmp_path / "run", tmp_path / "owned-child-ready"
    children, errors = [], []
    original = subprocess.Popen

    def refuse():
        raise OSError("Synthetic direct-child signal refusal")

    def record(*args, **kwargs):
        child = original(*args, **kwargs)
        children.append(child)
        child.terminate = refuse
        child.kill = refuse
        return child

    def offline(args, **kwargs):
        if "--force-from=report" not in args:
            return _offline(args, **kwargs)
        child_args = _guarded_args("from pathlib import Path;import time;"
                                   "Path(sys.argv[1]).write_text('ready');time.sleep(20)", marker)
        return continuation.run_child(child_args, cwd=runtime.REPO_ROOT, env={}, timeout=5)

    def cancel():
        end = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < end:
            time.sleep(0.01)
        if not marker.exists():
            errors.append("Child did not start")
            return
        protocol.send(run, "cancel")

    monkeypatch.setattr(subprocess, "Popen", record)
    monkeypatch.setattr(runtime, "offline_invoke", offline)
    watcher = Thread(target=cancel, daemon=True)
    watcher.start()
    try:
        result, statuses = _workflow(monkeypatch, run)
        assert not errors and result["status"] == "FAILED"
        assert statuses[-1] == "FAILED" and "CANCELLED" not in statuses
        assert len(children) == 1 and children[0].poll() is None
        assert continuation.retained_children(run) == (children[0],)
        assert (run / "continuation-blocked.json").is_file()
        with pytest.raises(LaunchError, match="blocked"):
            continuation.assert_reconciled(run)
    finally:
        watcher.join(timeout=1)
        for child in children:
            if child.poll() is None:
                original.kill(child)
                child.wait(timeout=1)
        continuation.reconcile_owned_children(run)
    # Confirming the exact stop does not erase the durable recovery block.
    assert not continuation.retained_children(run)
    with pytest.raises(LaunchError, match="blocked"):
        continuation.assert_reconciled(run)


@pytest.mark.parametrize("block_record_failure", [False, True])
def test_dual_publication_cleanup_denial_is_failed_and_blocks_recovery(monkeypatch, tmp_path, block_record_failure):
    run = tmp_path / "run"
    rename, unlink, record = Path.rename, Path.unlink, protocol.new_record
    refused = []

    def refuse_rename(path, target):
        if path == run / "pipeline/report.xlsx":
            refused.append("rename")
            raise PermissionError("Synthetic workbook quarantine denial")
        return rename(path, target)

    def refuse_unlink(path, *args, **kwargs):
        if path == run / "pipeline/report.xlsx":
            refused.append("unlink")
            raise PermissionError("Synthetic workbook deletion denial")
        return unlink(path, *args, **kwargs)

    def refuse_block_record(path, value):
        if block_record_failure and path.name == "continuation-blocked.json":
            raise PermissionError("Synthetic block-record denial")
        return record(path, value)

    def offline(args, **kwargs):
        result = _offline(args, **kwargs)
        if "--force-from=report" in args:
            protocol.send(run, "cancel")
        return result

    monkeypatch.setattr(Path, "rename", refuse_rename)
    monkeypatch.setattr(Path, "unlink", refuse_unlink)
    monkeypatch.setattr(protocol, "new_record", refuse_block_record)
    monkeypatch.setattr(runtime, "offline_invoke", offline)
    result, statuses = _workflow(monkeypatch, run)
    assert refused == ["rename", "unlink"]
    assert (run / "pipeline/report.xlsx").exists()
    assert not (run / "pipeline/report-binding.json").exists()
    assert result["status"] == "FAILED" and statuses[-1] == "FAILED"
    assert "CANCELLED" not in statuses and "FINISHED" not in statuses and "result" not in result
    assert result["notice"].startswith("Continuation blocked:")
    assert (run / "continuation-blocked.json").exists() is not block_record_failure
    with pytest.raises(LaunchError, match="blocked"):
        continuation.assert_reconciled(run)


def test_complete_recovery_block_refuses_existing_marker_without_session(tmp_path):
    run = tmp_path / "standalone"
    run.mkdir()
    protocol.new_record(run / "continuation-blocked.json", {"reason": "owned_child_stop_unconfirmed"})
    with pytest.raises(LaunchError, match="blocked"):
        continuation.assert_reconciled(run)
