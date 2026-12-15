from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL


class ProcessJobObject:
    """Zero-dependency Windows Job Object wrapper ensuring child trees terminate on close.

    On non-Windows platforms or when Job Object APIs are unavailable/restricted, all operations
    degrade gracefully to no-ops while callers retain `managed_pids.json` / `taskkill` fallbacks.
    Never assign detached self-relaunch helpers to this job.
    """

    def __init__(self) -> None:
        self._handle: int | None = None
        if os.name != "nt":
            return
        try:
            handle = _kernel32.CreateJobObjectW(None, None)
            if not handle:
                err = ctypes.get_last_error()
                logger.debug("CreateJobObjectW failed (winerr=%s); falling back without job object.", err)
                return
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = _kernel32.SetInformationJobObject(
                handle,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                err = ctypes.get_last_error()
                logger.debug("SetInformationJobObject failed (winerr=%s); closing job handle.", err)
                _kernel32.CloseHandle(handle)
                return
            self._handle = int(handle)
        except Exception as exc:
            logger.debug("ProcessJobObject initialization skipped: %s", exc)
            self._handle = None

    @property
    def active(self) -> bool:
        return bool(self._handle)

    def assign_pid(self, pid: int | None) -> bool:
        """Assign an existing child process (by PID) to this job object. Returns True on success."""
        if os.name != "nt" or not self._handle or not pid or int(pid) <= 0:
            return False
        proc_handle = None
        try:
            proc_handle = _kernel32.OpenProcess(
                _PROCESS_SET_QUOTA | _PROCESS_TERMINATE,
                False,
                int(pid),
            )
            if not proc_handle:
                err = ctypes.get_last_error()
                logger.debug("OpenProcess(pid=%s) for job assignment failed (winerr=%s).", pid, err)
                return False
            ok = bool(_kernel32.AssignProcessToJobObject(self._handle, proc_handle))
            if not ok:
                err = ctypes.get_last_error()
                logger.debug("AssignProcessToJobObject(pid=%s) failed (winerr=%s).", pid, err)
            return ok
        except Exception as exc:
            logger.debug("AssignProcessToJobObject(pid=%s) raised: %s", pid, exc)
            return False
        finally:
            if proc_handle:
                try:
                    _kernel32.CloseHandle(proc_handle)
                except Exception:
                    pass

    def close(self) -> None:
        """Close the job handle (killing all processes still assigned to it on Windows)."""
        handle = self._handle
        self._handle = None
        if os.name == "nt" and handle:
            try:
                _kernel32.CloseHandle(handle)
            except Exception as exc:
                logger.debug("CloseHandle(job) failed: %s", exc)
