"""Private native Windows parser containment, using only exact owned handles.

Job memory limits count committed/private memory, not POSIX virtual address
space. CPU accounting includes both user and kernel time; CPU flags alone are
not used as an enforcement claim. The parent polls accounting every 50 ms.
"""

from __future__ import annotations

import ctypes
import os
import threading
from typing import Any

DWORD = ctypes.c_uint32
HANDLE = ctypes.c_void_p
SIZE_T = ctypes.c_size_t
LARGE_INTEGER = ctypes.c_int64
KILL_ON_JOB_CLOSE = 0x2000
PROCESS_MEMORY = 0x100
JOB_MEMORY = 0x200
ACTIVE_PROCESS = 0x8
BREAKAWAY = 0x800 | 0x1000
REQUIRED_FLAGS = KILL_ON_JOB_CLOSE | PROCESS_MEMORY | JOB_MEMORY | ACTIVE_PROCESS
EXTENDED_LIMITS = 9
BASIC_ACCOUNTING = 1
_UNCONFIRMED_JOBS: set[Any] = set()


class BasicLimits(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", LARGE_INTEGER), ("PerJobUserTimeLimit", LARGE_INTEGER),
                ("LimitFlags", DWORD), ("MinimumWorkingSetSize", SIZE_T), ("MaximumWorkingSetSize", SIZE_T),
                ("ActiveProcessLimit", DWORD), ("Affinity", SIZE_T), ("PriorityClass", DWORD),
                ("SchedulingClass", DWORD)]


class IOCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in ("ReadOperationCount", "WriteOperationCount",
                "OtherOperationCount", "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class ExtendedLimits(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", BasicLimits), ("IoInfo", IOCounters),
                ("ProcessMemoryLimit", SIZE_T), ("JobMemoryLimit", SIZE_T),
                ("PeakProcessMemoryUsed", SIZE_T), ("PeakJobMemoryUsed", SIZE_T)]


class Accounting(ctypes.Structure):
    _fields_ = [("TotalUserTime", LARGE_INTEGER), ("TotalKernelTime", LARGE_INTEGER),
                ("ThisPeriodTotalUserTime", LARGE_INTEGER), ("ThisPeriodTotalKernelTime", LARGE_INTEGER),
                ("TotalPageFaultCount", DWORD), ("TotalProcesses", DWORD), ("ActiveProcesses", DWORD),
                ("TotalTerminatedProcesses", DWORD)]


class JobError(RuntimeError):
    """A fixed containment diagnostic, containing no page text or OS paths."""


def kernel_api() -> Any:
    if os.name != "nt":
        raise JobError("windows parser job unavailable")
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    signatures = {
        "CreateJobObjectW": ([ctypes.c_void_p, ctypes.c_wchar_p], HANDLE),
        "SetInformationJobObject": ([HANDLE, ctypes.c_int, ctypes.c_void_p, DWORD], ctypes.c_int),
        "QueryInformationJobObject": ([HANDLE, ctypes.c_int, ctypes.c_void_p, DWORD,
                                       ctypes.POINTER(DWORD)], ctypes.c_int),
        "AssignProcessToJobObject": ([HANDLE, HANDLE], ctypes.c_int),
        "IsProcessInJob": ([HANDLE, HANDLE, ctypes.POINTER(ctypes.c_int)], ctypes.c_int),
        "TerminateJobObject": ([HANDLE, DWORD], ctypes.c_int),
        "CloseHandle": ([HANDLE], ctypes.c_int),
        "GetCurrentProcess": ([], HANDLE),
    }
    for name, (args, result) in signatures.items():
        function = getattr(api, name)
        function.argtypes, function.restype = args, result
    return api


def _query(api: Any, handle: Any, kind: int, structure: Any) -> Any:
    result = structure()
    if not api.QueryInformationJobObject(handle, kind, ctypes.byref(result), ctypes.sizeof(result), None):
        raise JobError("windows parser job query failed")
    return result


def _verify_limits(api: Any, handle: Any, memory_limit: int) -> None:
    limits = _query(api, handle, EXTENDED_LIMITS, ExtendedLimits)
    basic = limits.BasicLimitInformation
    if (basic.LimitFlags & REQUIRED_FLAGS != REQUIRED_FLAGS or basic.LimitFlags & BREAKAWAY
            or basic.ActiveProcessLimit != 1 or limits.ProcessMemoryLimit != memory_limit
            or limits.JobMemoryLimit != memory_limit):
        raise JobError("windows parser job limits unverified")


class WindowsJob:
    """An unnamed, noninherited Job. The caller owns its exact process handle."""

    def __init__(self, memory_limit: int, *, api: Any = None) -> None:
        self.api = kernel_api() if api is None else api
        self._lock = threading.RLock()
        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            raise JobError("windows parser job create failed")
        self.memory_limit = memory_limit
        try:
            limits = ExtendedLimits()
            limits.BasicLimitInformation.LimitFlags = REQUIRED_FLAGS
            limits.BasicLimitInformation.ActiveProcessLimit = 1
            limits.ProcessMemoryLimit = limits.JobMemoryLimit = memory_limit
            if not self.api.SetInformationJobObject(self.handle, EXTENDED_LIMITS, ctypes.byref(limits),
                                                    ctypes.sizeof(limits)):
                raise JobError("windows parser job configure failed")
            _verify_limits(self.api, self.handle, memory_limit)
        except BaseException:
            try:
                self.close()
            except JobError as error:
                error.job = self
                error.cleanup_confirmed = False
                raise
            raise

    def attach(self, process_handle: Any) -> None:
        with self._lock:
            if not self.api.AssignProcessToJobObject(self.handle, process_handle):
                raise JobError("windows parser job assign failed")
            member = ctypes.c_int()
            if (not self.api.IsProcessInJob(process_handle, self.handle, ctypes.byref(member))
                    or not member.value):
                raise JobError("windows parser job membership unverified")
            _verify_limits(self.api, self.handle, self.memory_limit)
            if self.accounting().ActiveProcesses != 1:
                raise JobError("windows parser job ownership unverified")

    def accounting(self) -> Accounting:
        with self._lock:
            if not self.handle:
                raise JobError("windows parser job already closed")
            return _query(self.api, self.handle, BASIC_ACCOUNTING, Accounting)

    def cpu_seconds(self) -> float:
        accounting = self.accounting()
        return (accounting.TotalUserTime + accounting.TotalKernelTime) / 10_000_000

    def terminate(self) -> None:
        with self._lock:
            if self.handle and not self.api.TerminateJobObject(self.handle, 1):
                raise JobError("windows parser job termination failed")

    def close(self) -> None:
        with self._lock:
            if self.handle:
                if not self.api.CloseHandle(self.handle):
                    _UNCONFIRMED_JOBS.add(self)
                    raise JobError("windows parser job close failed")
                self.handle = None
                _UNCONFIRMED_JOBS.discard(self)


def verify_child(memory_limit: int) -> None:
    """Called before reading an untrusted body; a Job handle is never inherited."""
    api = kernel_api()
    member = ctypes.c_int()
    if not api.IsProcessInJob(api.GetCurrentProcess(), None, ctypes.byref(member)) or not member.value:
        raise JobError("windows parser child uncontained")
    _verify_limits(api, None, memory_limit)


def capability() -> bool:
    """Check configure/query support; each launch still must prove assignment."""
    if _UNCONFIRMED_JOBS:
        return False
    job = None
    usable = False
    try:
        job = WindowsJob(1 << 30)
        job.accounting()
        usable = True
    except (OSError, AttributeError, JobError):
        pass
    finally:
        if job is not None:
            try:
                job.close()
            except JobError:
                usable = False
    return usable
