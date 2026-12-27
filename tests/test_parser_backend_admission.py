"""Fail-closed admission, payload isolation and finite ownership cleanup."""

from __future__ import annotations

import io
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from linkscope.pagereads import dom_reading, evidence

backend = evidence._process_backend()


@pytest.fixture(autouse=True)
def isolated_quarantine(monkeypatch):
    monkeypatch.setattr(backend, "_QUARANTINED", set())


def test_resource_missing_on_posix_cannot_fall_back_to_an_ordinary_worker(monkeypatch):
    monkeypatch.setitem(sys.modules, "resource", None)
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_kw: pytest.fail("uncontained worker launched"))
    assert evidence.parser_backend_capability()["available"] is False
    with pytest.raises(evidence.EvidenceError, match="limits unavailable"):
        evidence._parse_isolated({"untrusted": "HTML"}, 1, 64 << 20)


@pytest.mark.parametrize("time_limit,memory_limit", [(0, 1), (-1, 1), (float("inf"), 1),
                                                       (float("nan"), 1), (True, 1), (1, 0), (1, True)])
def test_invalid_bounds_refuse_before_launch(monkeypatch, time_limit, memory_limit):
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_kw: pytest.fail("worker launched"))
    with pytest.raises(evidence.EvidenceError, match="bounds"):
        evidence._parse_owned({}, time_limit, memory_limit, spawn=None, release=None)


class Process:
    def __init__(self, ack=backend.ACK):
        self._handle = 1234
        self.stdin, self.stdout, self.stderr = io.BytesIO(), io.BytesIO(ack), io.BytesIO()
        self.returncode = None
        self.args = ["trusted-bootstrap"]
        self.kills = 0
        self.waits = []
        self.payloads = []

    def poll(self):
        return self.returncode

    def kill(self):
        self.kills += 1
        self.returncode = 1

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def communicate(self, input=None, timeout=None):
        self.payloads.append(input)
        self.returncode = 0
        return b'{"status":"absent"}', b""


class Job:
    def __init__(self, *, fail=None):
        self.fail = fail
        self.attached = None
        self.closed = False
        self.active = 0
        self.cpu = 0.0

    def attach(self, handle):
        self.attached = handle
        self.active = 1
        if self.fail in ("assign", "query"):
            raise RuntimeError("author text must not escape")

    def terminate(self):
        if self.fail != "active":
            self.active = 0

    def accounting(self):
        if self.fail == "query":
            raise RuntimeError("query failed")
        return SimpleNamespace(ActiveProcesses=self.active)

    def cpu_seconds(self):
        if self.fail == "cpu-query":
            raise RuntimeError("query failed")
        return self.cpu

    def close(self):
        self.closed = True


def fake_windows(monkeypatch, *, ack=backend.ACK, fail=None):
    proc, job = Process(ack), Job(fail=fail)
    monkeypatch.setattr(backend, "windows_module", lambda: SimpleNamespace(WindowsJob=lambda _memory: job))
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **kw: proc)
    return proc, job


@pytest.mark.parametrize("failure", ["assign", "ack", "query"])
def test_setup_failure_never_sends_payload_and_kills_only_exact_child(monkeypatch, failure):
    proc, job = fake_windows(monkeypatch, ack=b"bad-ack\n" if failure == "ack" else backend.ACK,
                             fail=failure if failure != "ack" else None)
    with pytest.raises(backend.ParserBackendError) as raised:
        backend.spawn(["trusted-bootstrap"], {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE,
                                               "stderr": subprocess.PIPE, "env": {}},
                      backend="windows-job", memory_limit=64 << 20, cpu_seconds=1, time_limit=1)
    assert proc.payloads == []
    assert proc.kills == 1 and proc.returncode is not None
    assert job.attached == proc._handle
    assert all(wait is not None and wait <= backend.CLEANUP_S for wait in proc.waits)
    assert raised.value.cleanup_confirmed is (failure != "query")
    if failure == "query":
        assert backend.capability()["available"] is False


def test_admission_success_precedes_payload_and_uses_empty_env_shell_false(monkeypatch):
    proc, job = fake_windows(monkeypatch)
    seen = []

    def popen(argv, **kwargs):
        seen.append((argv, kwargs))
        return proc

    monkeypatch.setattr(subprocess, "Popen", popen)
    owned = backend.spawn([sys.executable, "-I", "bootstrap"], {"env": {}, "stdin": subprocess.PIPE,
                           "stdout": subprocess.PIPE, "stderr": subprocess.PIPE}, backend="windows-job",
                          memory_limit=64 << 20, cpu_seconds=1, time_limit=1)
    assert proc.stdin.getvalue() == backend.ADMISSION and proc.payloads == []
    assert seen[0][1]["env"] == {} and seen[0][1]["shell"] is False
    assert owned.communicate(b'{"untrusted":"HTML"}', timeout=1)[0] == b'{"status":"absent"}'
    assert proc.payloads == [b'{"untrusted":"HTML"}']
    assert owned.finish() and job.closed


@pytest.mark.parametrize("frame,verify_ok", [(b"bad\nBODY", True), (backend.ADMISSION + b"BODY", False)])
def test_child_reads_no_body_and_writes_no_ack_until_admission_verifies(monkeypatch, frame, verify_ok):
    stdin, stdout = io.BytesIO(frame), io.BytesIO()

    def verify(_memory):
        if not verify_ok:
            raise RuntimeError("unverified")

    monkeypatch.setattr(backend, "windows_module", lambda: SimpleNamespace(verify_child=verify))
    with pytest.raises(Exception):
        backend.child_admission(64 << 20, stdin, stdout)
    assert stdout.getvalue() == b""
    assert stdin.read() == b"BODY"


def test_worker_admission_failure_never_decodes_json_or_calls_parser(monkeypatch):
    monkeypatch.setattr(backend, "child_admission", lambda *_a: (_ for _ in ()).throw(RuntimeError()))
    monkeypatch.setattr(evidence.json, "loads", lambda *_a: pytest.fail("untrusted JSON decoded"))
    monkeypatch.setattr(evidence, "_parse_worker", lambda *_a: pytest.fail("HTML parser reached"))
    written = []
    monkeypatch.setattr(evidence.os, "write", lambda _fd, body: written.append(body) or len(body))
    assert evidence._worker_main(64 << 20, 1, windows_job=True) == 4
    assert written == [b'{"error":"ParserAdmissionError"}']


def test_total_cpu_watchdog_refuses_kernel_plus_user_budget(monkeypatch):
    proc, job = Process(), Job()
    job.cpu = 1.1
    owned = backend.JobProcess(proc, job, 1)
    with pytest.raises(subprocess.TimeoutExpired):
        owned.communicate(b"payload", timeout=1)
    assert owned.termination_reason == "time"
    assert owned.finish()


def test_cleanup_uncertain_retains_owner_handle_and_capacity(monkeypatch):
    proc, job = Process(), Job(fail="active")
    job.active = 1
    owned = backend.JobProcess(proc, job, 1)
    assert owned.finish(allowance=0.001) is False
    assert owned in backend._QUARANTINED and not job.closed
    assert evidence.parser_backend_capability()["available"] is False
    semaphore = threading.BoundedSemaphore(1)
    monkeypatch.setattr(dom_reading, "_PARSERS", semaphore)

    def refuse(*_a, **_kw):
        error = evidence.EvidenceError("parser cleanup unconfirmed")
        error._parser_cleanup_confirmed = False
        raise error

    monkeypatch.setattr(evidence, "extract_dom_provenance", refuse)
    with pytest.raises(dom_reading._Outcome):
        dom_reading._parse(b"HTML", "https://donor.example", [], "client.example", None, None,
                          lambda: 2, {}, None)
    assert not semaphore.acquire(blocking=False)


def test_positive_windows_exit_is_never_interpreted_as_a_posix_signal():
    with pytest.raises(evidence.EvidenceError, match="exit 77"):
        evidence._worker_result(77, b"")


def test_windows_high_bit_exit_is_an_error_with_explicit_platform_semantics():
    with pytest.raises(evidence.EvidenceError, match="exit -1073741819"):
        evidence._worker_result(-1073741819, b"", posix_signals=False)


def test_owner_closes_exact_child_even_when_job_termination_api_fails(monkeypatch):
    proc, job = Process(), Job()
    owned = backend.JobProcess(proc, job, 1)

    def fail_termination():
        raise RuntimeError("termination failed")

    job.terminate = fail_termination
    owner = dom_reading.ParserOwner()
    owner._live.add(owned)
    assert owner.close() == 1
    assert proc.kills == 1 and owned.cleanup_confirmed
    assert owned.communicate(b"payload", timeout=1) == (b"", b"")


def test_ack_timeout_has_finite_cleanup_and_cannot_send_payload(monkeypatch):
    proc, job = fake_windows(monkeypatch)
    monkeypatch.setattr(backend, "_acknowledge", lambda *_a: (_ for _ in ()).throw(
        backend.ParserBackendError("parser containment acknowledgement failed")))
    with pytest.raises(backend.ParserBackendError) as raised:
        backend.spawn(["trusted-bootstrap"], {"env": {}}, backend="windows-job", memory_limit=64 << 20,
                      cpu_seconds=1, time_limit=0.01)
    assert raised.value.cleanup_confirmed and job.closed
    assert proc.payloads == [] and proc.kills == 1


def test_posix_unconfirmed_reap_withholds_even_successful_parser_output():
    proc = Process()
    released = []

    def uncertain_wait(timeout=None):
        assert timeout is not None and 0 < timeout <= backend.CLEANUP_S
        raise subprocess.TimeoutExpired(proc.args, timeout)

    proc.wait = uncertain_wait
    with pytest.raises(evidence.EvidenceError, match="cleanup unconfirmed") as raised:
        evidence._parse_owned({}, 1, 64 << 20, spawn=lambda *_a, **_kw: proc, release=released.append)
    assert raised.value._parser_cleanup_confirmed is False
    assert released == [] and proc in backend._QUARANTINED
    assert backend.capability()["available"] is False


def test_windows_cleanup_lock_also_has_a_finite_allowance():
    proc, job = Process(), Job()
    owned = backend.JobProcess(proc, job, 1)
    owned._cleanup_lock.acquire()
    try:
        assert owned.finish(allowance=0.001) is False
        assert owned in backend._QUARANTINED
    finally:
        owned._cleanup_lock.release()
    assert owned.finish()


@pytest.mark.parametrize("stage", ["create", "configure", "initial-query"])
def test_job_factory_failure_refuses_before_any_child_or_payload(monkeypatch, stage):
    def refuse(_memory):
        raise backend.windows_module().JobError("windows parser job " + stage + " failed")

    jobs = backend.windows_module()
    monkeypatch.setattr(jobs, "WindowsJob", refuse)
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_kw: pytest.fail("child created after job refusal"))
    with pytest.raises(backend.ParserBackendError, match="containment setup failed"):
        backend.spawn(["bootstrap"], {"env": {}}, backend="windows-job", memory_limit=64 << 20,
                      cpu_seconds=1, time_limit=1)


def test_spawn_failure_closes_the_already_configured_job(monkeypatch):
    job = Job()
    monkeypatch.setattr(backend, "windows_module", lambda: SimpleNamespace(WindowsJob=lambda _memory: job))

    def refuse(*_a, **_kw):
        raise OSError("private OS detail")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    with pytest.raises(backend.ParserBackendError, match="containment setup failed") as raised:
        backend.spawn(["bootstrap"], {"env": {}}, backend="windows-job", memory_limit=64 << 20,
                      cpu_seconds=1, time_limit=1)
    assert job.closed and raised.value.cleanup_confirmed
    assert "private OS detail" not in str(raised.value)


def test_posix_launch_failure_uses_a_fixed_diagnostic(monkeypatch):
    def refuse(*_a, **_kw):
        raise OSError("private OS detail")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    with pytest.raises(evidence.EvidenceError, match="parser process launch failed") as raised:
        evidence._parse_isolated({}, 1, 64 << 20)
    assert "private OS detail" not in str(raised.value)


@pytest.mark.parametrize("expired_at", ["encoding", "exchange"])
def test_posix_payload_work_cannot_extend_the_original_wall_allowance(monkeypatch, expired_at):
    now = [0.0]
    proc, released = Process(), []
    monkeypatch.setattr(backend, "monotonic", lambda: now[0])
    monkeypatch.setattr(backend, "selected_backend", lambda: "posix-resource")
    encode, communicate = evidence.json.dumps, proc.communicate

    def encoded(value):
        result = encode(value)
        if expired_at == "encoding":
            now[0] = 1.1
        return result

    def exchange(input=None, timeout=None):
        result = communicate(input, timeout=timeout)
        if expired_at == "exchange":
            now[0] = 1.1
        return result

    monkeypatch.setattr(evidence.json, "dumps", encoded)
    proc.communicate = exchange
    result = evidence._parse_owned({"html": "synthetic"}, 1, 64 << 20,
                                  spawn=lambda *_a, **_kw: proc, release=released.append)
    assert result == {"status": "input_too_complex", "limit": "time"}
    assert len(proc.payloads) == (0 if expired_at == "encoding" else 1)
    assert proc.returncode is not None and released == [proc]
    assert all(wait is not None and wait <= backend.CLEANUP_S for wait in proc.waits)


def test_posix_exchange_receives_only_allowance_left_after_encoding(monkeypatch):
    now = [0.0]
    proc, released, timeouts = Process(), [], []
    monkeypatch.setattr(backend, "monotonic", lambda: now[0])
    monkeypatch.setattr(backend, "selected_backend", lambda: "posix-resource")
    encode, communicate = evidence.json.dumps, proc.communicate

    def encoded(value):
        result = encode(value)
        now[0] = 0.4
        return result

    def exchange(input=None, timeout=None):
        timeouts.append(timeout)
        return communicate(input, timeout=timeout)

    monkeypatch.setattr(evidence.json, "dumps", encoded)
    proc.communicate = exchange
    result = evidence._parse_owned({"html": "synthetic"}, 1, 64 << 20,
                                  spawn=lambda *_a, **_kw: proc, release=released.append)
    assert result == {"status": "absent"}
    assert timeouts == [pytest.approx(0.6)] and released == [proc]


class RefusingClose(io.BytesIO):
    def __init__(self):
        super().__init__()
        self.allow = False
        self.calls = 0

    def close(self):
        self.calls += 1
        if not self.allow:
            raise OSError("synthetic pipe close failed")
        super().close()

    def __del__(self):
        io.BytesIO.close(self)


def test_pipe_close_failure_withholds_output_and_retains_exact_ownership_until_retry():
    proc, job = Process(), Job()
    pipe = RefusingClose()
    proc.stdout = pipe
    owned = backend.JobProcess(proc, job, 1)
    owner = dom_reading.ParserOwner()
    owner._live.add(owned)
    with pytest.raises(evidence.EvidenceError, match="cleanup unconfirmed") as raised:
        evidence._parse_owned({}, 1, 64 << 20, spawn=lambda *_a, **_kw: owned, release=owner._release)
    assert raised.value._parser_cleanup_confirmed is False
    assert not pipe.closed and not owned.cleanup_confirmed and not job.closed
    assert owned in owner._live and owned in backend._QUARANTINED
    assert backend.capability()["available"] is False
    assert owned.finish(allowance=0.1) is False and pipe.calls == 2
    pipe.allow = True
    assert owned.finish(allowance=0.1) and pipe.closed and job.closed
    assert owned not in backend._QUARANTINED


def test_pending_pipe_close_is_bounded_and_retry_does_not_duplicate_it():
    entered, go = threading.Event(), threading.Event()

    class HeldClose(io.BytesIO):
        calls = 0

        def close(self):
            self.calls += 1
            entered.set()
            assert go.wait(2)
            super().close()

        def __del__(self):
            io.BytesIO.close(self)

    proc, job = Process(), Job()
    pipe = HeldClose()
    proc.stdout = pipe
    owned = backend.JobProcess(proc, job, 1)
    try:
        started = time.monotonic()
        assert owned.finish(allowance=0.02) is False
        assert time.monotonic() - started < 0.5
        assert entered.is_set() and not owned.cleanup_confirmed and not job.closed
        assert owned.finish(allowance=0.02) is False and pipe.calls == 1
        go.set()
        assert owned._pipe_close_done.wait(1)
        assert owned.finish(allowance=0.2) and pipe.calls == 1
    finally:
        go.set()
        assert owned._pipe_close_done.wait(1)


def test_one_deadline_clips_ack_and_payload_after_setup_launch_and_assignment(monkeypatch):
    now = [0.0]
    proc, job = Process(), Job()
    monkeypatch.setattr(backend, "monotonic", lambda: now[0])

    def configure(_memory):
        now[0] += 0.2
        return job

    def launch(*_a, **_kw):
        now[0] += 0.4
        return proc

    attach = job.attach

    def assign(handle):
        attach(handle)
        now[0] += 0.2

    job.attach = assign
    monkeypatch.setattr(backend, "windows_module", lambda: SimpleNamespace(WindowsJob=configure))
    monkeypatch.setattr(subprocess, "Popen", launch)
    acknowledgements, payload_timeouts = [], []
    monkeypatch.setattr(backend, "_acknowledge", lambda _owned, timeout: acknowledgements.append(timeout))
    communicate = proc.communicate

    def payload(input=None, timeout=None):
        payload_timeouts.append(timeout)
        return communicate(input, timeout=timeout)

    proc.communicate = payload
    owned = backend.spawn(["bootstrap"], {"env": {}}, backend="windows-job", memory_limit=64 << 20,
                          cpu_seconds=11, time_limit=1)
    assert owned.deadline == 1 and owned.cpu_limit == 11
    assert acknowledgements[0] == pytest.approx(0.2)
    owned.communicate(b"payload", timeout=10)
    assert payload_timeouts[0] == pytest.approx(0.2)
    assert owned.finish()


@pytest.mark.parametrize("expired_at", ["configure", "launch", "assign", "ack"])
def test_expired_admission_refuses_payload_and_cleans_exact_handles(monkeypatch, expired_at):
    now = [0.0]
    proc, job = Process(), Job()
    monkeypatch.setattr(backend, "monotonic", lambda: now[0])
    written = []

    class AdmissionSpy(io.BytesIO):
        def write(self, body):
            written.append(body)
            return super().write(body)

    proc.stdin = AdmissionSpy()

    def configure(_memory):
        if expired_at == "configure":
            now[0] = 1.1
        return job

    def launch(*_a, **_kw):
        assert expired_at != "configure", "child launched after setup consumed the deadline"
        if expired_at == "launch":
            now[0] = 1.1
        return proc

    attach = job.attach

    def assign(handle):
        attach(handle)
        if expired_at == "assign":
            now[0] = 1.1

    def acknowledge(_owned, _timeout):
        assert expired_at == "ack", "ACK requested after admission had expired"
        now[0] = 1.1

    job.attach = assign
    monkeypatch.setattr(backend, "windows_module", lambda: SimpleNamespace(WindowsJob=configure))
    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setattr(backend, "_acknowledge", acknowledge)
    with pytest.raises(backend.ParserBackendError) as raised:
        backend.spawn(["bootstrap"], {"env": {}}, backend="windows-job", memory_limit=64 << 20,
                      cpu_seconds=1, time_limit=1)
    assert raised.value.cleanup_confirmed and job.closed and proc.payloads == []
    assert written == ([backend.ADMISSION] if expired_at == "ack" else [])
    if expired_at != "configure":
        assert raised.value.process.poll() is not None and raised.value.process.cleanup_confirmed


def test_original_owner_deadline_and_cpu_policy_survive_prelaunch_time(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(backend, "monotonic", lambda: now[0])
    policy_seen = []
    proc = Process()

    def selected():
        now[0] += 0.1
        return "posix-resource"

    def spawn(_argv, **arguments):
        policy_seen.append(arguments["_parser_policy"])
        now[0] += 0.3  # Includes the owner's lock and launch allowance.
        return proc

    monkeypatch.setattr(backend, "selected_backend", selected)
    assert evidence._parse_owned({}, 10, 64 << 20, spawn=spawn, release=lambda _proc: None)["status"] == "absent"
    assert policy_seen[0]["deadline"] == 10
    assert policy_seen[0]["time_limit"] == 10 and policy_seen[0]["cpu_seconds"] == 11
