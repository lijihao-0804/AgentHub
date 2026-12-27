"""Child-only resource ceilings. Failure to install them stops the parser."""

import math
import os

_MEMORY_BYTES = 1024**3


def limit_child(timeout: float) -> None:
    seconds = max(1, math.ceil(timeout))
    if os.name == "nt":
        _windows_job(seconds)
        return

    import resource

    for kind, value in ((resource.RLIMIT_CPU, seconds), (resource.RLIMIT_AS, _MEMORY_BYTES)):
        # Never weaken tighter inherited service limits.
        bounds = resource.getrlimit(kind)
        limit = min([value, *(n for n in bounds if n != resource.RLIM_INFINITY)])
        resource.setrlimit(kind, (limit, limit))


def _windows_job(seconds: int) -> None:
    # Create the job inside the child before importing any document library.
    # Only the child owns this non-inheritable handle. Keep it open until exit.
    import ctypes as c
    from ctypes import wintypes as w

    class Basic(c.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", c.c_int64),
            ("PerJobUserTimeLimit", c.c_int64),
            ("LimitFlags", w.DWORD),
            ("MinimumWorkingSetSize", c.c_size_t),
            ("MaximumWorkingSetSize", c.c_size_t),
            ("ActiveProcessLimit", w.DWORD),
            ("Affinity", c.c_size_t),
            ("PriorityClass", w.DWORD),
            ("SchedulingClass", w.DWORD),
        ]

    class Extended(c.Structure):
        _fields_ = [
            ("BasicLimitInformation", Basic),
            ("IoInfo", c.c_uint64 * 6),
            ("ProcessMemoryLimit", c.c_size_t),
            ("JobMemoryLimit", c.c_size_t),
            ("PeakProcessMemoryUsed", c.c_size_t),
            ("PeakJobMemoryUsed", c.c_size_t),
        ]

    api = c.WinDLL("kernel32", use_last_error=True)
    create = api.CreateJobObjectW
    create.argtypes, create.restype = [c.c_void_p, w.LPCWSTR], w.HANDLE
    configure = api.SetInformationJobObject
    configure.argtypes = [w.HANDLE, c.c_int, c.POINTER(Extended), w.DWORD]
    configure.restype = w.BOOL
    assign = api.AssignProcessToJobObject
    assign.argtypes, assign.restype = [w.HANDLE, w.HANDLE], w.BOOL
    api.GetCurrentProcess.restype = w.HANDLE
    limits = Extended()
    # JOB_TIME | JOB_MEMORY | KILL_ON_JOB_CLOSE, time in 100 ns units.
    limits.BasicLimitInformation.LimitFlags = 0x04 | 0x200 | 0x2000
    limits.BasicLimitInformation.PerJobUserTimeLimit = seconds * 10_000_000
    limits.JobMemoryLimit = _MEMORY_BYTES
    job = create(None, None)
    if (
        not job
        or not configure(job, 9, c.byref(limits), c.sizeof(limits))
        or not assign(job, api.GetCurrentProcess())
    ):
        raise c.WinError(c.get_last_error())
