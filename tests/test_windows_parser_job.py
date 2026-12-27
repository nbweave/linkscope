"""Adversarial kernel API contract tests; native behavior is tested separately."""

from __future__ import annotations

import ctypes

import pytest

from linkscope.pagereads import evidence

jobs = evidence._process_backend().windows_module()


class Kernel:
    def __init__(self, failure: str | None = None) -> None:
        self.failure = failure
        self.limits = jobs.ExtendedLimits()
        self.active = 0
        self.calls: list[tuple] = []

    def CreateJobObjectW(self, security, name):
        self.calls.append(("create", security, name))
        return 0 if self.failure == "create" else 91

    def SetInformationJobObject(self, handle, kind, pointer, size):
        self.calls.append(("set", handle))
        ctypes.memmove(ctypes.byref(self.limits), pointer, size)
        return self.failure != "set"

    def QueryInformationJobObject(self, handle, kind, pointer, size, returned):
        self.calls.append(("query", handle, kind))
        if self.failure == "query":
            return 0
        if kind == jobs.EXTENDED_LIMITS:
            limits = jobs.ExtendedLimits.from_buffer_copy(self.limits)
            if self.failure == "limits":
                limits.BasicLimitInformation.LimitFlags |= jobs.BREAKAWAY
            ctypes.memmove(pointer, ctypes.byref(limits), size)
        else:
            accounting = jobs.Accounting()
            accounting.ActiveProcesses = self.active
            accounting.TotalUserTime = 4_000_000
            accounting.TotalKernelTime = 7_000_000
            ctypes.memmove(pointer, ctypes.byref(accounting), size)
        return 1

    def AssignProcessToJobObject(self, handle, process):
        self.calls.append(("assign", handle, process))
        self.active = 1
        return self.failure != "assign"

    def IsProcessInJob(self, process, handle, pointer):
        self.calls.append(("member", process, handle))
        ctypes.cast(pointer, ctypes.POINTER(ctypes.c_int))[0] = self.failure != "not-member"
        return self.failure != "member-query"

    def GetCurrentProcess(self):
        return 99

    def TerminateJobObject(self, handle, exitcode):
        self.calls.append(("terminate", handle, exitcode))
        self.active = 0
        return self.failure != "terminate"

    def CloseHandle(self, handle):
        self.calls.append(("close", handle))
        return self.failure != "close"


@pytest.mark.parametrize("failure", ["create", "set", "query", "limits"])
def test_setup_kernel_failure_refuses_and_closes_only_the_created_job(failure):
    kernel = Kernel(failure)
    with pytest.raises(jobs.JobError):
        jobs.WindowsJob(64 << 20, api=kernel)
    assert kernel.calls[0] == ("create", None, None)
    assert ("close", 91) in kernel.calls if failure != "create" else len(kernel.calls) == 1


@pytest.mark.parametrize("failure", ["assign", "member-query", "not-member", "query", "limits"])
def test_attachment_requires_exact_handle_membership_and_limits(failure):
    kernel = Kernel()
    job = jobs.WindowsJob(64 << 20, api=kernel)
    kernel.failure = failure
    with pytest.raises(jobs.JobError):
        job.attach(12345)
    assert ("assign", 91, 12345) in kernel.calls
    job.close()


def test_required_memory_no_breakaway_one_process_and_total_cpu():
    kernel = Kernel()
    job = jobs.WindowsJob(64 << 20, api=kernel)
    job.attach(12345)
    assert kernel.limits.BasicLimitInformation.LimitFlags == jobs.REQUIRED_FLAGS
    assert kernel.limits.BasicLimitInformation.ActiveProcessLimit == 1
    assert kernel.limits.ProcessMemoryLimit == kernel.limits.JobMemoryLimit == 64 << 20
    assert job.cpu_seconds() == 1.1  # Kernel time alone crosses a one-second watchdog threshold.
    job.terminate()
    assert job.accounting().ActiveProcesses == 0
    job.close()
    assert job.handle is None


@pytest.mark.parametrize("failure", ["not-member", "member-query", "query", "limits"])
def test_child_cannot_acknowledge_an_unverified_job(monkeypatch, failure):
    kernel = Kernel()
    job = jobs.WindowsJob(64 << 20, api=kernel)
    kernel.failure = failure
    monkeypatch.setattr(jobs, "kernel_api", lambda: kernel)
    with pytest.raises(jobs.JobError):
        jobs.verify_child(64 << 20)
    kernel.failure = None
    job.close()


def test_windows_extended_limit_layout_matches_native_x64():
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(jobs.ExtendedLimits) == 144
