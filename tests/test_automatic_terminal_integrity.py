"""Offline automatic-session terminal integrity and publication regressions."""

import json
from pathlib import Path
import subprocess
from threading import Thread
import time

import pytest

from linkscope.launch import runtime, security, session, session_protocol as protocol
from linkscope.launch import _session_publication as publication
from linkscope.launch.inputs import LaunchError
from linkscope.narrative.providers import FakeNarrativeProvider
from linkscope.pipeline.io import write_json_atomic
from tests.donor_read_fakes import write_author_response
from tests.test_automatic_suffix_cancellation import _guarded_args, _offline


def _seed(output="deterministic"):
    return dict(domain="client.example", geo="tier1", vertical="standard", country_code="US",
                competitors=["rival-a.example", "rival-b.example", "rival-c.example"],
                source="fixture", output=output, classification="off", donor_reads=False)


def _host_response(run, state):
    if state["status"] == "AWAITING_HOST_RESPONSE":
        handoff = Path(state["result"]["handoff"])
        packet = json.loads((handoff / "evidence.json").read_text())
        identity = json.loads((handoff / "identity.json").read_text())
        write_json_atomic(handoff / "response.json", FakeNarrativeProvider().generate(packet, identity))
        protocol.send(run, "continue")


def test_missing_control_stops_before_canonical_collection(monkeypatch, tmp_path):
    run, calls = tmp_path / "run", []
    original = runtime.inprocess_invoke

    def invoke(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    def emit(state):
        if state["status"] == "COLLECTING":
            (run / ".session-control").rename(run / ".disconnected-control")

    monkeypatch.setattr(runtime, "inprocess_invoke", invoke)
    result = session.automatic(_seed(), run, emit=emit)
    assert result["status"] == "FAILED" and "result" not in result
    assert not calls
    assert not (run / "pipeline/report.xlsx").exists()
    assert not (run / "pipeline/report-binding.json").exists()
    assert not (run / ".session-control").exists()


def test_request_drift_after_final_child_withholds_new_publication(monkeypatch, tmp_path):
    run, generated = tmp_path / "run", []

    def offline(args, **kwargs):
        result = _offline(args, **kwargs)
        if "--force-from=report" in args:
            generated.append((run / "pipeline/report.xlsx").read_bytes())
            path = run / "launch-input.json"
            path.write_bytes(path.read_bytes() + b" ")
        return result

    monkeypatch.setattr(runtime, "offline_invoke", offline)
    result = session.automatic(_seed("host"), run, emit=lambda state: _host_response(run, state))
    assert generated and result["status"] == "FAILED" and "result" not in result
    assert not (run / "pipeline/report.xlsx").exists()
    assert not (run / "pipeline/report-binding.json").exists()
    preserved = list(run.glob(".cancelled-publication-*/report.xlsx"))
    assert len(preserved) == 1 and preserved[0].read_bytes() == generated[0]


@pytest.mark.parametrize("error", [BrokenPipeError, RuntimeError, KeyboardInterrupt])
def test_terminal_callback_disconnect_preserves_committed_finished(tmp_path, error):
    run = tmp_path / "run"

    def emit(state):
        if state["status"] == "FINISHED":
            raise error("Synthetic disconnected terminal output")

    result = session.automatic(_seed(), run, emit=emit)
    assert result["status"] == protocol.status(run)["status"] == "FINISHED"
    assert result["result"]["provisional_report"]
    assert (run / "pipeline/report.xlsx").is_file()
    assert (run / "pipeline/report-binding.json").is_file()


@pytest.mark.parametrize("replacement", ["directory", "file", "symlink"])
def test_replaced_control_admits_no_collection(monkeypatch, tmp_path, replacement):
    run, calls = tmp_path / "run", []

    def emit(state):
        if state["status"] == "COLLECTING":
            control = run / ".session-control"
            control.rename(run / ".old-control")
            if replacement == "directory":
                control.mkdir()
            elif replacement == "file":
                control.write_text("invalid control directory")
            else:
                control.symlink_to(run / ".old-control", target_is_directory=True)

    monkeypatch.setattr(runtime, "inprocess_invoke", lambda *_args, **_kwargs: calls.append(True))
    result = session.automatic(_seed(), run, emit=emit)
    assert result["status"] == "FAILED" and "result" not in result
    assert not calls and not (run / "pipeline/report.xlsx").exists()


def test_missing_control_after_report_withholds_without_fabricated_receipt(monkeypatch, tmp_path):
    run, report = tmp_path / "run", []

    def offline(args, **kwargs):
        result = _offline(args, **kwargs)
        if "--force-from=report" in args:
            report.append((run / "pipeline/report.xlsx").read_bytes())
            (run / ".session-control").rename(run / ".lost-control")
        return result

    monkeypatch.setattr(runtime, "offline_invoke", offline)
    result = session.automatic(_seed("host"), run, emit=lambda state: _host_response(run, state))
    assert report and result["status"] == "FAILED"
    assert "result" not in result and "sequence" not in result and "session_id" not in result
    assert not (run / ".session-control").exists()
    assert not (run / "pipeline/report.xlsx").exists()
    assert not (run / "pipeline/report-binding.json").exists()


@pytest.mark.parametrize("name", ["session.json", "session-start.json", "resolved-input.json", "pipeline/run-start.json"])
def test_original_metadata_drift_after_final_suffix_withholds_publication(monkeypatch, tmp_path, name):
    run, frozen, generated = tmp_path / "run", {}, []

    def offline(args, **kwargs):
        result = _offline(args, **kwargs)
        if "--force-from=report" in args:
            frozen["upstream"] = runtime._host_upstream_snapshot(run / "pipeline")
            generated.append((run / "pipeline/report.xlsx").read_bytes())
            path = run / name
            frozen["original"] = path.read_bytes()
            if name == "session.json":
                value = json.loads(path.read_text())
                value["session_id"] = "c" * 32
                path.write_text(json.dumps(value))
            else:
                path.write_bytes(path.read_bytes() + b" ")
        return result

    monkeypatch.setattr(runtime, "offline_invoke", offline)
    result = session.automatic(_seed("host"), run, emit=lambda state: _host_response(run, state))
    assert generated and result["status"] == "FAILED" and "result" not in result
    assert not (run / "pipeline/report.xlsx").exists()
    assert not (run / "pipeline/report-binding.json").exists()
    assert runtime._host_upstream_snapshot(run / "pipeline") == frozen["upstream"]
    # Restore only this test's deliberately altered bytes; recovery cannot
    # rewrite them or acquire a new invocation clock on its own.
    (run / name).write_bytes(frozen["original"])
    monkeypatch.setattr(runtime, "offline_invoke", _offline)
    assert runtime.finish(run)["provisional_report"]


def test_nonterminal_callback_failure_preserves_complete_source_free_prefix(monkeypatch, tmp_path):
    run, ready, frozen = tmp_path / "run", [], {}

    def emit(state):
        if state["status"] == "AWAITING_HOST_RESPONSE":
            ready.append(state)
            frozen["upstream"] = runtime._host_upstream_snapshot(run / "pipeline")
            frozen["clock"] = (run / "pipeline/run-start.json").read_bytes()
            raise ConnectionResetError("Synthetic host disconnect before response")

    monkeypatch.setattr(runtime, "offline_invoke", _offline)
    result = session.automatic(_seed("host"), run, emit=emit)
    assert ready and result["status"] == protocol.status(run)["status"] == "FAILED"
    assert not (run / "pipeline/report.xlsx").exists()
    assert (run / "pipeline-result.json").is_file()
    write_author_response(Path(ready[0]["result"]["handoff"]))
    recovered = runtime.finish(run)
    assert recovered["provisional_report"]
    assert runtime._host_upstream_snapshot(run / "pipeline") == frozen["upstream"]
    assert (run / "pipeline/run-start.json").read_bytes() == frozen["clock"]


def test_failed_terminal_persistence_withholds_new_report(monkeypatch, tmp_path):
    run, attempts = tmp_path / "run", []
    original = protocol.new_record

    def reject_finished(path, value):
        if isinstance(value, dict) and value.get("status") == "FINISHED":
            attempts.append(path)
            raise LaunchError("Synthetic terminal persistence failure")
        return original(path, value)

    monkeypatch.setattr(protocol, "new_record", reject_finished)
    result = session.automatic(_seed(), run)
    assert attempts and result["status"] == protocol.status(run)["status"] == "FAILED"
    assert "result" not in result
    assert not (run / "pipeline/report.xlsx").exists()
    assert not (run / "pipeline/report-binding.json").exists()


def test_failure_cleanup_denial_blocks_residual_publication(monkeypatch, tmp_path):
    run, before, denied = tmp_path / "run", [], []
    rename, unlink = Path.rename, Path.unlink

    def offline(args, **kwargs):
        result = _offline(args, **kwargs)
        if "--force-from=report" in args:
            path = run / "launch-input.json"
            before.append(path.read_bytes())
            path.write_bytes(path.read_bytes() + b" ")
        return result

    def deny_rename(path, target):
        if path == run / "pipeline/report.xlsx":
            denied.append("rename")
            raise PermissionError("Synthetic report quarantine denial")
        return rename(path, target)

    def deny_unlink(path, *args, **kwargs):
        if path == run / "pipeline/report.xlsx":
            denied.append("unlink")
            raise PermissionError("Synthetic report removal denial")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(runtime, "offline_invoke", offline)
    monkeypatch.setattr(Path, "rename", deny_rename)
    monkeypatch.setattr(Path, "unlink", deny_unlink)
    result = session.automatic(_seed("host"), run, emit=lambda state: _host_response(run, state))
    assert result["status"] == "FAILED" and "result" not in result
    assert denied == ["rename", "unlink"]
    assert (run / "pipeline/report.xlsx").exists()
    assert not (run / "pipeline/report-binding.json").exists()
    assert (run / "continuation-blocked.json").is_file()
    (run / "launch-input.json").write_bytes(before[0])
    with pytest.raises(LaunchError, match="blocked"):
        runtime.finish(run)


def test_withholding_preserves_preexisting_valid_publication(tmp_path):
    run = tmp_path / "run"
    assert session.automatic(_seed(), run)["status"] == "FINISHED"
    paths = publication.snapshot(run)
    previous = {path: path.read_bytes() for path in paths}
    temporary = run / "pipeline/report.xlsx.tmp"
    temporary.write_bytes(b"Synthetic later uncommitted publication")
    assert publication.withhold(run, paths)
    assert not temporary.exists()
    assert all(path.read_bytes() == value for path, value in previous.items())


@pytest.mark.parametrize("replace", [False, True])
def test_missing_control_cancels_and_reaps_real_owned_suffix_child(monkeypatch, tmp_path, replace):
    run, marker = tmp_path / "run", tmp_path / "child-ready"
    children, errors = [], []
    original = subprocess.Popen

    def record(*args, **kwargs):
        child = original(*args, **kwargs)
        children.append(child)
        return child

    def offline(args, **kwargs):
        if "--force-from=report" not in args:
            return _offline(args, **kwargs)
        args = _guarded_args("from pathlib import Path;import time;"
                             "Path(sys.argv[1]).write_text('ready');time.sleep(10)", marker)
        with security.child_environment() as (env, redact):
            return runtime.invoke(args, env=env, redact=redact, timeout=15)

    def disconnect():
        end = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < end:
            time.sleep(0.01)
        if marker.exists():
            (run / ".session-control").rename(run / ".lost-control")
            if replace:
                (run / ".session-control").mkdir()
        else:
            errors.append("Guarded child did not start")

    monkeypatch.setattr(subprocess, "Popen", record)
    monkeypatch.setattr(runtime, "offline_invoke", offline)
    watcher = Thread(target=disconnect, daemon=True)
    watcher.start()
    try:
        result = session.automatic(_seed("host"), run, emit=lambda state: _host_response(run, state))
    finally:
        watcher.join(timeout=1)
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=1)
    assert not errors and marker.is_file()
    assert result["status"] == "FAILED" and "result" not in result
    assert len(children) == 1 and children[0].returncode is not None
    assert not (run / "pipeline/report.xlsx").exists()


def test_canonical_failure_with_new_report_never_returns_workbook(monkeypatch, tmp_path):
    run = tmp_path / "run"
    original = runtime._handle_pipeline_result

    def fail_result(*args, **kwargs):
        result = original(*args, **kwargs)
        assert result["provisional_report"]
        result["status"] = "FAILED"
        return result

    monkeypatch.setattr(runtime, "_handle_pipeline_result", fail_result)
    result = session.automatic(_seed(), run)
    assert result["status"] == protocol.status(run)["status"] == "FAILED"
    assert "result" not in result
    assert not (run / "pipeline/report.xlsx").exists()
    assert not (run / "pipeline/report-binding.json").exists()


@pytest.mark.parametrize("admission", ["report_path", "finish", "classification"])
def test_unconfirmed_publication_stays_blocked_after_all_failure_writes_denied(monkeypatch, tmp_path, admission):
    run = tmp_path / "run"
    report_path = run / "pipeline/report.xlsx"
    actual_reports, deny_caller = [], [True]
    rename, unlink, record = Path.rename, Path.unlink, protocol.new_record

    def guarded(args, *, timeout=None):
        script = ("import importlib;module=sys.argv[1];"
                  "target={'linkscope.pipeline':'linkscope.pipeline.__main__',"
                  "'linkscope.narrative':'linkscope.narrative.cli'}.get(module,module);"
                  "sys.exit(importlib.import_module(target).main(sys.argv[2:]) or 0)")
        with security.child_environment() as (env, redact):
            result = runtime.invoke(_guarded_args(script, *args[2:]), env=env,
                                    redact=redact, timeout=timeout)
        if "--force-from=report" in args and deny_caller[0]:
            assert result.returncode == 0 and report_path.is_file()
            actual_reports.append(report_path)
            raise LaunchError("Synthetic caller failure after completed guarded report child")
        return result

    def deny_rename(path, target):
        if path == report_path:
            raise PermissionError("Synthetic report quarantine denial")
        return rename(path, target)

    def deny_unlink(path, *args, **kwargs):
        if path == report_path:
            raise PermissionError("Synthetic report deletion denial")
        return unlink(path, *args, **kwargs)

    def deny_failure_records(path, value):
        if path.name == "continuation-blocked.json" or value.get("status") == "FAILED":
            raise PermissionError("Synthetic failure persistence denial")
        return record(path, value)

    monkeypatch.setattr(runtime, "offline_invoke", guarded)
    with monkeypatch.context() as faults:
        faults.setattr(Path, "rename", deny_rename)
        faults.setattr(Path, "unlink", deny_unlink)
        faults.setattr(protocol, "new_record", deny_failure_records)
        outcome = session.automatic(_seed("host"), run, emit=lambda state: _host_response(run, state))
    # Restoring IO proves nothing about the earlier unresolved publication.
    deny_caller[0] = False
    assert actual_reports == [report_path]
    assert outcome["status"] == "FAILED" and "result" not in outcome
    assert outcome["notice"].startswith("Continuation blocked:")
    assert protocol.status(run)["status"] == "AWAITING_HOST_RESPONSE"
    assert report_path.is_file() and not (run / "continuation-blocked.json").exists()
    with pytest.raises(LaunchError, match="blocked"):
        if admission == "report_path":
            runtime._validate_report_path(str(report_path), run / "pipeline")
        elif admission == "finish":
            runtime.finish(run)
        else:
            runtime.continue_classification(run)
