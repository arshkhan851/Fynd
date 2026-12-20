"""Windows job containment for workers gated on stdin before application imports."""

import ctypes
import os
import time
from ctypes import wintypes


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_int64),
        ("job_time", ctypes.c_int64),
        ("flags", wintypes.DWORD),
        ("minimum_working_set", ctypes.c_size_t),
        ("maximum_working_set", ctypes.c_size_t),
        ("active_processes", wintypes.DWORD),
        ("affinity", ctypes.c_size_t),
        ("priority", wintypes.DWORD),
        ("scheduling_class", wintypes.DWORD),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_uint64)
        for name in ("reads", "writes", "other", "read_bytes", "write_bytes", "other_bytes")
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("basic", _BasicLimits),
        ("io", _IoCounters),
        ("process_memory", ctypes.c_size_t),
        ("job_memory", ctypes.c_size_t),
        ("peak_process_memory", ctypes.c_size_t),
        ("peak_job_memory", ctypes.c_size_t),
    ]


class _BasicAccounting(ctypes.Structure):
    _fields_ = [
        ("total_user_time", ctypes.c_int64),
        ("total_kernel_time", ctypes.c_int64),
        ("this_period_total_user_time", ctypes.c_int64),
        ("this_period_total_kernel_time", ctypes.c_int64),
        ("total_page_fault_count", wintypes.DWORD),
        ("total_processes", wintypes.DWORD),
        ("active_processes", wintypes.DWORD),
        ("total_terminated_processes", wintypes.DWORD),
    ]


class JobTerminationRequestError(OSError):
    """Windows rejected the termination request."""


class JobActiveProcessQueryError(OSError):
    """The active-process count could not be established."""


class JobTerminationDeadlineError(TimeoutError):
    """The Job Object did not reach zero active processes by its deadline."""


class WindowsJob:
    """No breakaway; closing the job kills all members, including descendants."""

    def __init__(self):
        if os.name != "nt":
            raise RuntimeError("Windows job containment requires Windows")
        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateJobObjectW": ([ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
            "SetInformationJobObject": (
                [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD],
                wintypes.BOOL,
            ),
            "OpenProcess": ([wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            "AssignProcessToJobObject": ([wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
            "TerminateJobObject": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
            "QueryInformationJobObject": (
                [
                    wintypes.HANDLE,
                    ctypes.c_int,
                    ctypes.c_void_p,
                    wintypes.DWORD,
                    ctypes.POINTER(wintypes.DWORD),
                ],
                wintypes.BOOL,
            ),
            "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
        }
        for name, (args, result) in signatures.items():
            function = getattr(self.api, name)
            function.argtypes = args
            function.restype = result
        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            raise OSError("cannot create worker job")
        limits = _ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.api.SetInformationJobObject(
            self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            self.close()
            raise OSError("cannot configure worker job")

    def assign(self, pid):
        process = self.api.OpenProcess(0x0100 | 0x0001, False, pid)
        if not process:
            raise OSError("cannot open worker process")
        try:
            if not self.api.AssignProcessToJobObject(self.handle, process):
                raise OSError("cannot contain worker process")
        finally:
            self.api.CloseHandle(process)

    def terminate_and_wait(self, timeout):
        """Terminate every job member and wait until Windows reports none active."""
        deadline = time.monotonic() + timeout
        if not self.handle:
            raise JobActiveProcessQueryError("worker job handle is unavailable")
        termination_requested = False
        while True:
            accounting = _BasicAccounting()
            returned = wintypes.DWORD()
            if not self.api.QueryInformationJobObject(
                self.handle,
                1,  # JobObjectBasicAccountingInformation
                ctypes.byref(accounting),
                ctypes.sizeof(accounting),
                ctypes.byref(returned),
            ):
                raise JobActiveProcessQueryError("cannot verify worker job termination")
            if returned.value != ctypes.sizeof(accounting):
                raise JobActiveProcessQueryError("invalid worker job accounting response length")
            if accounting.active_processes == 0:
                return
            if not termination_requested and not self.api.TerminateJobObject(self.handle, 1):
                raise JobTerminationRequestError("cannot terminate worker job")
            termination_requested = True
            if time.monotonic() >= deadline:
                raise JobTerminationDeadlineError("worker job processes did not exit")
            time.sleep(0.02)

    def close(self):
        if self.handle:
            if not self.api.CloseHandle(self.handle):
                raise OSError("cannot close worker job")
            self.handle = None
