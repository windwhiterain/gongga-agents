"""Machine-level disruption policy and physical-input activity facts for the desktop daemon.

Policy file (JSON), read by the daemon from `GONGGA_DESKTOP_POLICY` or, by default,
`%LOCALAPPDATA%/gongga/desktop-policy.json` (`~/.config/gongga/desktop-policy.json` on
non-Windows). Shape:

    {
      "allowed_levels": [1, 2, 3, 4],
      "level_idle_ms": {"1": 3000, "2": 2000, "3": 1000, "4": 0}
    }

Levels follow the trained four levels: 4 = no interruption (UIA pattern), 3 =
background window restore, 2 = foreground focus, 1 = system mouse/keyboard input.
A missing file uses the defaults above; a present but malformed file fails closed
(every gated write is refused naming the invalid policy file) rather than silently
loosening policy.

Input facts separate physical user activity from injected daemon input: a dedicated
low-level keyboard/mouse hook thread records `time` only for events WITHOUT the
injected flag, while `GetLastInputInfo` gives raw session last-input for comparison.
"""

import ctypes
import json
import os
import sys
import threading
from ctypes import wintypes as wt
from pathlib import Path
from typing import Any

from gongga_device.errors import DeviceError
from gongga_device.registry import registry_root

POLICY_ENV = "GONGGA_DESKTOP_POLICY"

LEVEL_NO_INTERRUPTION = 4
LEVEL_RESTORE = 3
LEVEL_FOCUS = 2
LEVEL_SYSTEM_INPUT = 1

DEFAULT_POLICY: dict[str, Any] = {
    "allowed_levels": [1, 2, 3, 4],
    "level_idle_ms": {"1": 3000, "2": 2000, "3": 1000, "4": 0},
}


def policy_file_path():
    override = os.environ.get(POLICY_ENV)
    if override:
        return Path(override).expanduser()
    return registry_root().parent / "desktop-policy.json"


def _normalize_policy(raw):
    if not isinstance(raw, dict):
        raise ValueError("policy root must be a JSON object")
    unknown = set(raw) - {"allowed_levels", "level_idle_ms"}
    if unknown:
        raise ValueError(f"unknown policy keys: {sorted(unknown)}")
    levels = raw.get("allowed_levels", DEFAULT_POLICY["allowed_levels"])
    if not isinstance(levels, list) or not all(
        not isinstance(item, bool) and isinstance(item, int) and item in (1, 2, 3, 4)
        for item in levels
    ):
        raise ValueError("allowed_levels must be a list of integers from 1 to 4")
    idle = raw.get("level_idle_ms", {})
    if not isinstance(idle, dict):
        raise ValueError("level_idle_ms must be an object keyed by level '1'..'4'")
    merged_idle = dict(DEFAULT_POLICY["level_idle_ms"])
    for key, value in idle.items():
        if str(key) not in ("1", "2", "3", "4"):
            raise ValueError(f"level_idle_ms has unknown level key {key!r}")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"level_idle_ms[{key!r}] must be a non-negative integer")
        merged_idle[str(key)] = value
    return {
        "allowed_levels": sorted(set(levels), reverse=True),
        "level_idle_ms": merged_idle,
    }


def read_policy():
    """Return (normalized policy, source label, path string); fail closed on bad JSON."""
    path = policy_file_path()
    if not path.exists():
        return _normalize_policy({}), "defaults (no policy file)", str(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        policy = _normalize_policy(raw)
    except (OSError, ValueError) as error:
        policy = {
            "allowed_levels": [],
            "level_idle_ms": dict(DEFAULT_POLICY["level_idle_ms"]),
            "error": str(error),
        }
        return policy, f"INVALID policy file refused: {error}", str(path)
    return policy, "policy file", str(path)


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wt.DWORD),
        ("scanCode", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        (
            "dwExtraInfo",
            ctypes.c_ulonglong if ctypes.sizeof(ctypes.c_void_p) == 8 else wt.DWORD,
        ),
    ]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wt.POINT),
        ("mouseData", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        (
            "dwExtraInfo",
            ctypes.c_ulonglong if ctypes.sizeof(ctypes.c_void_p) == 8 else wt.DWORD,
        ),
    ]


class InputActivitySampler:
    """Samples physical user input ticks via non-injected LL keyboard/mouse hooks."""

    def __init__(self):
        self._thread = None
        self._thread_id = 0
        self._ready = threading.Event()
        self._error = None
        self._last_user_tick = 0
        self._hook_installed = False

    def start(self):
        if sys.platform != "win32":
            raise DeviceError("input activity hooks are implemented on Windows only")
        self._thread = threading.Thread(
            target=self._run, name="cu-input-sampler", daemon=True
        )
        self._thread.start()
        self._ready.wait()
        if self._error is not None:
            raise DeviceError(f"cannot sample user input activity: {self._error}")
        if not self._hook_installed:
            raise DeviceError("input activity hooks failed to install")

    def _run(self):
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        try:
            user32.SetWindowsHookExW.argtypes = [
                ctypes.c_int,
                ctypes.c_void_p,
                ctypes.c_void_p,
                wt.DWORD,
            ]
            user32.SetWindowsHookExW.restype = ctypes.c_void_p
            user32.CallNextHookEx.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                wt.WPARAM,
                wt.LPARAM,
            ]
            user32.CallNextHookEx.restype = ctypes.c_long
            user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
            user32.UnhookWindowsHookEx.restype = ctypes.c_int
            user32.GetMessageW.argtypes = [
                ctypes.POINTER(wt.MSG),
                ctypes.c_void_p,
                wt.UINT,
                wt.UINT,
            ]
            user32.GetMessageW.restype = ctypes.c_int
            user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
            user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
            user32.PostThreadMessageW.argtypes = [
                wt.DWORD,
                wt.UINT,
                wt.WPARAM,
                wt.LPARAM,
            ]
            user32.PostThreadMessageW.restype = wt.BOOL
            kernel32.GetTickCount.restype = wt.DWORD

            lii = LASTINPUTINFO()
            lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
            user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
            if user32.GetLastInputInfo(ctypes.byref(lii)):
                self._last_user_tick = lii.dwTime

            self._thread_id = kernel32.GetCurrentThreadId()
            hook_type = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_int, wt.WPARAM, wt.LPARAM
            )

            def on_key(ncode, wparam, lparam):
                try:
                    if ncode >= 0 and wparam in (0x0100, 0x0104):
                        struct = ctypes.cast(
                            lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)
                        ).contents
                        if not (struct.flags & 0x10):
                            self._last_user_tick = struct.time
                except Exception:
                    pass
                return user32.CallNextHookEx(None, ncode, wparam, lparam)

            def on_mouse(ncode, wparam, lparam):
                try:
                    if ncode >= 0 and wparam in (0x0201, 0x0204, 0x0207, 0x020B):
                        struct = ctypes.cast(
                            lparam, ctypes.POINTER(MSLLHOOKSTRUCT)
                        ).contents
                        if not (struct.flags & 0x01):
                            self._last_user_tick = struct.time
                except Exception:
                    pass
                return user32.CallNextHookEx(None, ncode, wparam, lparam)

            # Keep ctypes callback objects referenced until UnhookWindowsHookEx.
            self._kb_cb = hook_type(on_key)
            self._ms_cb = hook_type(on_mouse)
            hkb = user32.SetWindowsHookExW(13, self._kb_cb, None, 0)
            hms = user32.SetWindowsHookExW(14, self._ms_cb, None, 0)
            self._hook_installed = bool(hkb and hms)
            self._hooks = (hkb, hms)
            self._ready.set()
            msg = wt.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
            if hkb:
                user32.UnhookWindowsHookEx(hkb)
            if hms:
                user32.UnhookWindowsHookEx(hms)
            self._hook_installed = False
        except Exception as error:
            self._error = str(error)
            self._ready.set()

    def facts(self):
        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        kernel32.GetTickCount.restype = wt.DWORD
        now_tick = kernel32.GetTickCount()
        lii = LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
        user32.GetLastInputInfo(ctypes.byref(lii))
        return {
            "user_idle_ms": (now_tick - self._last_user_tick) & 0xFFFFFFFF,
            "system_idle_ms": (now_tick - lii.dwTime) & 0xFFFFFFFF,
            "last_user_input_tick": self._last_user_tick,
            "hook_installed": self._hook_installed,
            "fact_source": "non-injected WH_KEYBOARD_LL/WH_MOUSE_LL timestamps; system from GetLastInputInfo",
        }

    def stop(self):
        if self._thread is None:
            return
        thread = self._thread
        self._thread = None
        if self._thread_id:
            user32 = ctypes.windll.user32
            user32.PostThreadMessageW.argtypes = [
                wt.DWORD,
                wt.UINT,
                wt.WPARAM,
                wt.LPARAM,
            ]
            user32.PostThreadMessageW(self._thread_id, 0x0012, 0, 0)
        if thread.is_alive() and thread is not threading.current_thread():
            thread.join()
        self._thread_id = 0
        self._hooks = None
        self._kb_cb = None
        self._ms_cb = None


def policy_refusal(level, policy, source, path, facts):
    """Return the refusing-fact dict if `level` is refused by policy, else None."""
    allowed = policy["allowed_levels"]
    required_idle = policy["level_idle_ms"][str(level)]
    base = {
        "name": "POLICY_REFUSED",
        "policyName": "POLICY_REFUSED",
        "level": level,
        "allowed_levels": list(allowed),
        "required_idle_ms": required_idle,
        "user_idle_ms": facts["user_idle_ms"],
        "system_idle_ms": facts["system_idle_ms"],
        "policy_source": source,
        "policy_path": path,
    }
    if "error" in policy:
        fact = (
            f"machine policy file {path} is invalid ({policy['error']}); "
            "level {level} refused fail-closed"
        ).format(level=level)
        return {**base, "reason": "invalid_policy", "fact": fact}
    if level not in allowed:
        fact = (
            f"machine policy allows only levels {allowed}; level {level} refused "
            f"(user input {facts['user_idle_ms']} ms ago)"
        )
        return {**base, "reason": "level_not_allowed", "fact": fact}
    if facts["user_idle_ms"] < required_idle:
        fact = (
            f"user keyboard/mouse input {facts['user_idle_ms']} ms ago; "
            f"level {level} requires {required_idle} ms idle"
        )
        return {
            **base,
            "name": "USER_ACTIVE",
            "policyName": "POLICY_REFUSED",
            "reason": "user_active",
            "fact": fact,
        }
    return None
