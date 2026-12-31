# SPDX-License-Identifier: MIT OR Apache-2.0
"""What Windows does differently: finding programs, and ending a step together with what it started."""
import ctypes
import errno
import os
import subprocess
import time
from ctypes import wintypes

CREATE_SUSPENDED = 4
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.CreateJobObjectW.restype = wintypes.HANDLE
kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
kernel32.QueryInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p)
kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
ntdll = ctypes.WinDLL("ntdll")
ntdll.NtResumeProcess.argtypes = (wintypes.HANDLE,)


class Accounting(ctypes.Structure):
    """JOBOBJECT_BASIC_ACCOUNTING_INFORMATION."""

    _fields_ = [("times", ctypes.c_int64 * 4), ("faults", wintypes.DWORD), ("total", wintypes.DWORD),
                ("active", wintypes.DWORD), ("terminated", wintypes.DWORD)]


def program(name):
    """The file to start for `name`, from the folders on PATH.

    Windows itself looks in the current folder first, which can be the repository under study.
    Git for Windows brings `sh` but does not put it on PATH, so it is also looked for beside git.
    """
    if os.path.dirname(name):
        return name
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        file = os.path.join(folder.strip('"'), name + ".exe")
        if os.path.isabs(file) and os.path.isfile(file):
            return file
    if name == "sh":
        folder = os.path.dirname(program("git"))
        while folder != os.path.dirname(folder):
            file = os.path.join(folder, "bin", "sh.exe")
            if os.path.isfile(file):
                return file
            folder = os.path.dirname(folder)
    raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), name)


def start(argv, **options):
    """(process, function that ends it and everything it has started). The process is put in a job
    before it runs, so nothing that it starts is outside."""
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    proc = None
    try:
        proc = subprocess.Popen([program(argv[0]), *argv[1:]], creationflags=CREATE_SUSPENDED, **options)
        if not kernel32.AssignProcessToJobObject(job, int(proc._handle)):
            raise ctypes.WinError(ctypes.get_last_error())
        if ntdll.NtResumeProcess(int(proc._handle)):
            raise OSError(errno.EPERM, "Windows did not let it run")
    except BaseException:
        if proc:
            proc.kill()
            proc.wait()
        kernel32.CloseHandle(job)
        raise

    def end():
        """End the job and wait until its processes are gone: until then their files cannot be deleted."""
        nonlocal job
        if job is None:
            return
        kernel32.TerminateJobObject(job, 1)
        state, limit = Accounting(active=1), time.monotonic() + 5
        while state.active and time.monotonic() < limit:
            if not kernel32.QueryInformationJobObject(job, 1, ctypes.byref(state), ctypes.sizeof(state), None):
                break
            time.sleep(0.01)
        job, done = None, job
        kernel32.CloseHandle(done)

    return proc, end
