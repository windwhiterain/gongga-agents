"""Process identity checks used by the registry and exact-pid shutdown."""

import datetime
import os
import signal
import subprocess
import sys
import time


def _windows_process_started_at(pid):
    if sys.platform != "win32":
        return None
    import ctypes.wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    open_process = kernel32.OpenProcess
    open_process.argtypes = [
        ctypes.wintypes.DWORD,
        ctypes.wintypes.BOOL,
        ctypes.wintypes.DWORD,
    ]
    open_process.restype = ctypes.wintypes.HANDLE
    get_process_times = kernel32.GetProcessTimes
    get_process_times.argtypes = [
        ctypes.wintypes.HANDLE,
        ctypes.POINTER(ctypes.wintypes.FILETIME),
        ctypes.POINTER(ctypes.wintypes.FILETIME),
        ctypes.POINTER(ctypes.wintypes.FILETIME),
        ctypes.POINTER(ctypes.wintypes.FILETIME),
    ]
    get_process_times.restype = ctypes.wintypes.BOOL
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [ctypes.wintypes.HANDLE]
    close_handle.restype = ctypes.wintypes.BOOL
    get_exit_code = kernel32.GetExitCodeProcess
    get_exit_code.argtypes = [
        ctypes.wintypes.HANDLE,
        ctypes.POINTER(ctypes.wintypes.DWORD),
    ]
    get_exit_code.restype = ctypes.wintypes.BOOL

    handle = open_process(0x1000, False, pid)
    if not handle:
        return None
    try:
        # Invariant: a process whose parent still holds its handle is a zombie after it
        # exits; OpenProcess/GetProcessTimes still succeed for it. STILL_ACTIVE (259) is
        # the only exit code that means running, so an exited zombie reads as gone.
        exit_code = ctypes.wintypes.DWORD()
        if get_exit_code(handle, ctypes.byref(exit_code)) and exit_code.value != 259:
            return None
        creation = ctypes.wintypes.FILETIME()
        exit_time = ctypes.wintypes.FILETIME()
        kernel = ctypes.wintypes.FILETIME()
        user = ctypes.wintypes.FILETIME()
        if not get_process_times(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel),
            ctypes.byref(user),
        ):
            return None
        filetime = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        return (filetime - 116444736000000000) // 10000
    finally:
        close_handle(handle)


def _linux_process_started_at(pid):
    if not sys.platform.startswith("linux"):
        return None
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as stream:
            stat = stream.read()
        fields = stat[stat.rfind(")") + 2 :].split()
        start_ticks = int(fields[19])
        with open("/proc/stat", "r", encoding="utf-8") as stream:
            for line in stream:
                if line.startswith("btime "):
                    boot_seconds = int(line.split()[1])
                    return boot_seconds * 1000 + start_ticks * 1000 // os.sysconf(
                        "SC_CLK_TCK"
                    )
    except (OSError, ValueError, IndexError):
        return None
    return None


def _posix_process_started_at(pid):
    try:
        result = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            check=True,
            capture_output=True,
            text=True,
        )
        value = " ".join(result.stdout.split())
        if not value:
            return None
        parsed = datetime.datetime.strptime(value, "%a %b %d %H:%M:%S %Y")
        return int(parsed.timestamp() * 1000)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def process_started_at(pid):
    """Return the process start time in Unix milliseconds, or None if gone."""
    if pid is None or pid <= 0:
        return None
    if sys.platform == "win32":
        # Invariant: Windows identity is fully decided by OpenProcess + GetExitCodeProcess
        # (a handle-open zombie reads as gone). os.kill(pid, 0) on a dead Windows pid can
        # raise SystemError, so it is never used here.
        return _windows_process_started_at(pid)
    started = _linux_process_started_at(pid)
    if started is not None:
        return started
    started = _posix_process_started_at(pid)
    if started is not None:
        return started
    try:
        os.kill(pid, 0)
    except (OSError, OverflowError, SystemError):
        return None
    # An identity without a start time is never safe to use for shutdown.
    return None


def process_alive(pid, started_at):
    """Whether pid still denotes the recorded process, not a reused pid."""
    if pid is None or started_at is None:
        return False
    current = process_started_at(pid)
    return current is not None and current == started_at


def terminate_process(pid, started_at):
    """Terminate exactly the recorded process, returning whether it was signalled."""
    if not process_alive(pid, started_at):
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return False
    except OSError:
        try:
            os.kill(pid, getattr(signal, "SIGKILL"))
        except OSError:
            return False
    return True


def sleep_briefly():
    time.sleep(0.05)
