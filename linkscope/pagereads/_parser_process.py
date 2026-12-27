"""Private parser admission and finite cleanup, selected by actual capability.

Only the trusted bootstrap runs before Job admission. No HTML/JSON body is sent
until its membership/limits acknowledgement. Uncertain cleanup quarantines the
exact owned handles and refuses further admission; it never frees capacity on
an assumption that a child stopped.
"""

from __future__ import annotations

import importlib.util
import math
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

ADMISSION = b"BP-PARSER-ADMIT-1\n"
ACK = b"BP-PARSER-CONTAINED-1\n"
POLL_S = 0.05
CLEANUP_S = 2.0
_QUARANTINED: set[Any] = set()
_QUARANTINE_LOCK = threading.Lock()
_WINDOWS_IMPORT_LOCK = threading.Lock()


def monotonic() -> float:
    return time.monotonic()


class ParserBackendError(RuntimeError):
    def __init__(self, message: str, *, process: Any = None, cleanup_confirmed: bool = True) -> None:
        super().__init__(message)
        self.process = process
        self.cleanup_confirmed = cleanup_confirmed


def windows_module() -> Any:
    with _WINDOWS_IMPORT_LOCK:
        return _windows_module_locked()


def _windows_module_locked() -> Any:
    name = "_bp_windows_parser_job"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name("_windows_parser_job.py"))
        if spec is None or spec.loader is None:
            raise ParserBackendError("windows parser backend unavailable")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(name, None)
            raise
    return sys.modules[name]


def capability() -> dict[str, Any]:
    with _QUARANTINE_LOCK:
        if _QUARANTINED:
            return {"available": False, "backend": None, "reason": "parser cleanup unconfirmed"}
    if os.name == "posix":
        try:
            import resource

            if not callable(resource.setrlimit):
                raise AttributeError
            resource.getrlimit(resource.RLIMIT_AS)
            resource.getrlimit(resource.RLIMIT_CPU)
        except (ImportError, AttributeError, OSError, ValueError):
            return {"available": False, "backend": None, "reason": "POSIX parser limits unavailable"}
        return {"available": True, "backend": "posix-resource", "memory_semantics": "virtual-address-space",
                "cpu_semantics": "RLIMIT_CPU user+kernel"}
    if os.name == "nt":
        try:
            usable = windows_module().capability()
        except (ImportError, OSError, AttributeError, ParserBackendError):
            usable = False
        if usable:
            return {"available": True, "backend": "windows-job", "memory_semantics": "committed-private-memory",
                    "cpu_semantics": "parent watchdog total job user+kernel", "poll_seconds": POLL_S}
    return {"available": False, "backend": None, "reason": "contained parser backend unavailable"}


def selected_backend() -> str:
    found = capability()
    if not found["available"]:
        raise ParserBackendError(found["reason"])
    return found["backend"]


def validate_bounds(time_limit: float, memory_limit: int) -> None:
    if (isinstance(time_limit, bool) or not isinstance(time_limit, (float, int))
            or not math.isfinite(time_limit) or time_limit <= 0
            or isinstance(memory_limit, bool) or not isinstance(memory_limit, int) or memory_limit <= 0):
        raise ParserBackendError("invalid parser resource bounds")


def child_admission(memory_limit: int, stdin: Any, stdout: Any) -> None:
    if stdin.readline(len(ADMISSION) + 1) != ADMISSION:
        raise ParserBackendError("parser admission frame refused")
    windows_module().verify_child(memory_limit)
    stdout.write(ACK)
    stdout.flush()


class JobProcess:
    """Popen-compatible private owner handle, plus its exact kernel Job."""

    def __init__(self, proc: Any, job: Any, cpu_seconds: int, *, deadline: float | None = None) -> None:
        self.proc, self.job, self.cpu_limit = proc, job, cpu_seconds
        self.deadline = deadline
        self.termination_reason: str | None = None
        self._cleanup_lock = threading.Lock()
        self.cleanup_confirmed = False
        self._io_events: list[threading.Event] = []
        self._pipe_close_done: threading.Event | None = None
        self._pipe_close_failed = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self.proc, name)

    def poll(self) -> Any:
        return self.proc.poll()

    def kill(self) -> None:
        self.termination_reason = self.termination_reason or "signal"
        self.job.terminate()

    def wait(self, timeout: float | None = None) -> int:
        return self.proc.wait(timeout=timeout)

    def communicate(self, input: bytes | None = None, timeout: float | None = None) -> tuple[bytes, bytes]:
        if timeout is None or not math.isfinite(timeout) or timeout <= 0:
            raise ParserBackendError("finite parser wall bound required")
        if self.cleanup_confirmed and self.termination_reason is not None:
            return b"", b""
        expires = monotonic() + timeout
        if self.deadline is not None:
            expires = min(expires, self.deadline)
        if expires <= monotonic():
            self.termination_reason = "time"
            raise subprocess.TimeoutExpired(self.args, timeout)
        done, outputs = self._start_exchange(input, timeout, expires)
        while True:
            # Total CPU is queried even when I/O just completed, including kernel time.
            if self.job.cpu_seconds() >= self.cpu_limit:
                self.termination_reason = "time"
                raise subprocess.TimeoutExpired(self.args, timeout)
            if done.is_set():
                if isinstance(outputs[0], BaseException):
                    raise outputs[0]
                return outputs[0]
            remaining = expires - monotonic()
            if remaining <= 0:
                self.termination_reason = "time"
                raise subprocess.TimeoutExpired(self.args, timeout)
            done.wait(min(POLL_S, remaining))

    def _start_exchange(self, input: bytes | None, timeout: float,
                        expires: float) -> tuple[threading.Event, list[Any]]:
        done = threading.Event()
        self._io_events.append(done)
        outputs: list[Any] = []

        def exchange() -> None:
            try:
                remaining = expires - monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(self.args, timeout)
                outputs.append(self.proc.communicate(input, timeout=remaining))
            except BaseException as error:
                outputs.append(error)
            finally:
                done.set()

        thread = threading.Thread(target=exchange, name="parser-job-io", daemon=True)
        thread.start()
        return done, outputs

    def _close_pipes(self, expires: float) -> None:
        """One bounded attempt; retries reuse a pending close and skip closed pipes."""
        if self._pipe_close_done is None or (self._pipe_close_done.is_set() and self._pipe_close_failed):
            done = threading.Event()
            self._pipe_close_done = done
            self._pipe_close_failed = False

            def close_pipes() -> None:
                try:
                    for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                        if stream is None:
                            continue
                        try:
                            if not stream.closed:
                                stream.close()
                            if not stream.closed:
                                self._pipe_close_failed = True
                        except Exception:
                            self._pipe_close_failed = True
                finally:
                    done.set()

            threading.Thread(target=close_pipes, name="parser-job-pipe-close", daemon=True).start()
        if (not self._pipe_close_done.wait(max(0.0, expires - monotonic()))
                or self._pipe_close_failed):
            raise ParserBackendError("parser pipe close unconfirmed")

    def finish(self, allowance: float = CLEANUP_S) -> bool:
        """Prove terminal reap and zero members before closing the Job handle."""
        expires = monotonic() + allowance
        if not self._cleanup_lock.acquire(timeout=max(0.0, allowance)):
            with _QUARANTINE_LOCK:
                _QUARANTINED.add(self)
            return False
        try:
            if self.cleanup_confirmed:
                return True
            try:
                self.job.terminate()
            except Exception:
                # Only the exact Popen child is the fallback; no pid/group discovery.
                pass
            try:
                if self.proc.poll() is None:
                    self.proc.kill()
                self.proc.wait(timeout=max(0.001, expires - monotonic()))
                while self.job.accounting().ActiveProcesses:
                    remaining = expires - monotonic()
                    if remaining <= 0:
                        raise ParserBackendError("parser job members remain")
                    time.sleep(min(POLL_S, remaining))
                for done in self._io_events:
                    if not done.wait(max(0.0, expires - monotonic())):
                        raise ParserBackendError("parser pipe cleanup unconfirmed")
                self._close_pipes(expires)
                self.job.close()
            except Exception:
                with _QUARANTINE_LOCK:
                    _QUARANTINED.add(self)
                return False
            self.cleanup_confirmed = True
            with _QUARANTINE_LOCK:
                _QUARANTINED.discard(self)
            return True
        finally:
            self._cleanup_lock.release()


def _acknowledge(owned: JobProcess, timeout: float) -> None:
    found: list[Any] = []
    done = threading.Event()
    owned._io_events.append(done)

    def read_ack() -> None:
        try:
            found.append(owned.stdout.readline(len(ACK) + 1))
        except BaseException as error:
            found.append(error)
        finally:
            done.set()

    threading.Thread(target=read_ack, name="parser-job-admission", daemon=True).start()
    if not done.wait(timeout) or found[0] != ACK:
        raise ParserBackendError("parser containment acknowledgement failed")


def _admission_remaining(expires: float) -> float:
    remaining = expires - monotonic()
    if remaining <= 0:
        raise ParserBackendError("parser admission wall bound expired")
    return remaining


def _create_windows_job(memory_limit: int) -> Any:
    try:
        return windows_module().WindowsJob(memory_limit)
    except Exception as error:
        cleaned = getattr(error, "cleanup_confirmed", True)
        if not cleaned:
            with _QUARANTINE_LOCK:
                _QUARANTINED.add(error.job)
        raise ParserBackendError("parser containment setup failed", cleanup_confirmed=cleaned) from error


def spawn(argv: Any, arguments: dict[str, Any], *, backend: str, memory_limit: int,
          cpu_seconds: int, time_limit: float, deadline: float | None = None) -> Any:
    started = monotonic()
    validate_bounds(time_limit, memory_limit)
    if deadline is not None and (isinstance(deadline, bool) or not isinstance(deadline, (int, float))
                                 or not math.isfinite(deadline)):
        raise ParserBackendError("invalid parser admission deadline")
    expires = started + time_limit if deadline is None else min(deadline, started + time_limit)
    _admission_remaining(expires)
    if isinstance(cpu_seconds, bool) or not isinstance(cpu_seconds, int) or cpu_seconds <= 0:
        raise ParserBackendError("invalid parser CPU bound")
    arguments = {**arguments, "shell": False}
    if backend == "posix-resource":
        try:
            return subprocess.Popen(argv, **arguments)
        except Exception as error:
            raise ParserBackendError("parser process launch failed") from error
    if backend != "windows-job":
        raise ParserBackendError("contained parser backend unavailable")
    job = _create_windows_job(memory_limit)
    owned = None
    try:
        # Job creation/configuration and this Popen/assignment/ack sequence are
        # called while ParserOwner holds its launch lock.
        _admission_remaining(expires)
        proc = subprocess.Popen(argv, **arguments)
        owned = JobProcess(proc, job, cpu_seconds, deadline=expires)
        _admission_remaining(expires)
        job.attach(proc._handle)  # CPython's captured process handle, never a reopened pid.
        _admission_remaining(expires)
        proc.stdin.write(ADMISSION)
        proc.stdin.flush()
        _acknowledge(owned, _admission_remaining(expires))
        _admission_remaining(expires)
        return owned
    except BaseException as error:
        if owned is None:
            try:
                job.close()
            except Exception:
                with _QUARANTINE_LOCK:
                    _QUARANTINED.add(job)
                raise ParserBackendError("parser setup cleanup unconfirmed",
                                         cleanup_confirmed=False) from error
            raise ParserBackendError("parser containment setup failed") from error
        cleaned = owned.finish()
        raise ParserBackendError("parser containment setup failed" if cleaned else "parser cleanup unconfirmed",
                                 process=owned, cleanup_confirmed=cleaned) from error


def finish(proc: Any, allowance: float = CLEANUP_S) -> bool:
    if isinstance(proc, JobProcess):
        return proc.finish(allowance)
    try:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=allowance)
    except Exception:
        with _QUARANTINE_LOCK:
            _QUARANTINED.add(proc)
        return False
    return True
