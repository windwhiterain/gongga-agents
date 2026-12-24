"""Drive the desktop through an independent device daemon (device ``desktop:main``).

PTC object facade (Windows UIA daemon):

    import computer_use as cu

    d = cu.start()                       # Desktop: client of the desktop:main daemon
    w = d.window("cu-verify")            # Window by hwnd, or unique title fragment
    nodes = w.tree()                     # tree nodes carry durable `id`s
    edit = next(n for n in _flatten(nodes) if n["type"] == "Edit")
    w.set_value(edit["id"], "hello")     # level 4 ValuePattern; sets w.changed/w.changes
    w.invoke(button_id)                  # level 4 InvokePattern; act+verify in one call
    w.shot()                             # window PNG path; coordinates are screenshot-pixels
    w.click(x, y)                        # x,y in screenshot-pixels of the latest w.shot()
    w.click(node["id"])                  # click an element id (center, system mouse)
    d.close()                            # closes the daemon (exact pid); d.disconnect() leaves it

The daemon owns UIA, input hooks, and the write lease. A `Desktop` holds one daemon
client connection; a `Window` holds a window hwnd. `Desktop.close()` terminates the
daemon; `Desktop.disconnect()` only drops this client. Element ids carry a signature
(runtime id, control type, name, path, hwnd, daemon epoch) and are validated lazily:
on mismatch `Refused.data` carries `current` (what is there now) and `candidates`,
never a silent choice.

Module-level functions keep the eight existing names as a superset over the daemon on
Windows (`doctor`, `windows`, `shot`, `tree`, `click`, `type_text`, `key`, `focus`),
returning data instead of exit codes. Module-level `click` defaults to legacy
`coordinate_space="screen"`; `Window.click` and `Desktop.click` default to dsh's
`coordinate_space="screenshot-pixels"`. Non-Windows platforms keep the local `cu`
backend for module-level functions; `cu.py`'s CLI is unchanged.
"""

import asyncio
import json
import os
import sys
import threading

from gongga_device.client import SyncDeviceClient
from gongga_device.errors import DeviceError
from gongga_device.manager import submit_close
from gongga_device.registry import paths_for, public_record, read_record, record_live

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import cu  # ty: ignore[unresolved-import]  # sibling module resolved via HERE on sys.path

from .adapter import ADAPTER_SPEC, DEVICE, ID_PREFIX  # noqa: E402

_IS_WINDOWS = sys.platform == "win32"
_default_desktop = None


class Refused(RuntimeError):
    """Daemon, lease, policy, or stale-id refusal; `.data` holds the machine facts."""

    def __init__(self, message, data=None, code=None):
        super().__init__(message)
        self.data = data or {}
        self.code = code


def _await(coro):
    box = {}

    def runner():
        try:
            box["value"] = asyncio.run(coro)
        except BaseException as exc:
            box["error"] = exc

    thread = threading.Thread(target=runner)
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _refused_from(error):
    data = getattr(error, "data", None) or {}
    code = getattr(error, "code", None)
    message = getattr(error, "message", str(error))
    if data.get("fact"):
        message = data["fact"]
    elif data.get("holder") is not None:
        reason = data.get("reason", "lease_required")
        message = f"{reason}: {message}; holder={json.dumps(data['holder'], ensure_ascii=False)}"
    return Refused(message, data=data, code=code)


async def _wait_record_gone(stopped_pid):
    # The daemon removes its own record inside shutdown cleanup, checked by identity.
    paths = paths_for(DEVICE)
    while True:
        record = read_record(paths)
        if record is None or record.get("pid") != stopped_pid:
            return True
        await asyncio.sleep(0.05)


def _open_exit_handle(pid):
    if not _IS_WINDOWS or not pid:
        return None
    import ctypes
    from ctypes import wintypes as wt

    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    handle = kernel32.OpenProcess(0x00100000 | 0x1000, False, int(pid))
    return handle or None


def _wait_process_exit(handle):
    if handle is None:
        return
    import ctypes
    from ctypes import wintypes as wt

    kernel32 = ctypes.windll.kernel32
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, wt.DWORD]
    kernel32.WaitForSingleObject.restype = wt.DWORD
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    try:
        kernel32.WaitForSingleObject(handle, 0xFFFFFFFF)
    finally:
        kernel32.CloseHandle(handle)


def _close_daemon():
    paths = paths_for(DEVICE)
    current = read_record(paths)
    pid = current.get("pid") if current else None
    handle = _open_exit_handle(pid)
    try:
        record = submit_close(DEVICE)
        stopped_pid = record.get("pid")
        if record.get("state") == "stopping" and stopped_pid is not None:
            _await(_wait_record_gone(stopped_pid))
            _wait_process_exit(handle)
            handle = None
        else:
            _wait_process_exit(handle)
            handle = None
        return {"device": DEVICE, "state": "stopped", "closedPid": stopped_pid or pid}
    finally:
        if handle is not None:
            _close_handle_only(handle)


def _close_handle_only(handle):
    import ctypes

    ctypes.windll.kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    ctypes.windll.kernel32.CloseHandle(handle)


def _default():
    global _default_desktop
    if _default_desktop is None:
        _default_desktop = start()
    return _default_desktop


def start():
    """Start or attach to the `desktop:main` device daemon and return a `Desktop`."""
    desktop = Desktop()
    desktop._ensure_client()
    return desktop


def status():
    """Report daemon registry facts and retained desktop state without spawning it."""
    paths = paths_for(DEVICE)
    record = read_record(paths)
    live = bool(record_live(record) and record.get("state") == "ready")
    state = {}
    lease = None
    if live:
        try:
            with SyncDeviceClient.open(
                DEVICE, create=False, client_label="cu-status"
            ) as client:
                attached = client.attach()
            state = attached.get("state") or {}
            lease = attached.get("lease")
        except DeviceError:
            live = False
    return {
        "up": live,
        "device": DEVICE,
        "daemon": public_record(record) if record_live(record) else None,
        "lease": lease,
        "state": state if live else None,
    }


def disconnect():
    """Close only the cached module-level daemon connection, leaving the daemon up."""
    global _default_desktop
    if _default_desktop is not None:
        _default_desktop.disconnect()
        _default_desktop = None


def close():
    """Terminate the desktop daemon (exact recorded pid), not any desktop windows."""
    global _default_desktop
    disconnect()
    return _close_daemon()


stop = close


def doctor():
    if not _IS_WINDOWS:
        return cu.doctor()
    return _default()._request("doctor")


def windows():
    if not _IS_WINDOWS:
        return cu.windows()
    return _default()._request("windows")["windows"]


def shot(window=None, scale=1.0, out_path=None):
    if not _IS_WINDOWS:
        return cu.shot(window, scale=scale, out_path=out_path)
    return _default().shot(window=window, scale=scale, out_path=out_path)


def tree(window=None, depth=5, limit=150):
    if not _IS_WINDOWS:
        return cu.tree(window, depth=depth, limit=limit)
    return _default().tree(window=window, depth=depth, limit=limit)


def click(
    x=None,
    y=None,
    double=False,
    right=False,
    window=None,
    id=None,
    coordinate_space="screen",
):
    if not _IS_WINDOWS:
        return cu.click(x, y, double=double, right=right, window=window)
    params = {"double": double, "right": right}
    if id is not None:
        params["id"] = id
    elif isinstance(x, str) and x.startswith(ID_PREFIX):
        params["id"] = x
    elif isinstance(x, dict) and "id" in x:
        params["id"] = x["id"]
    else:
        if x is None or y is None:
            raise Refused("click needs id=... or both x and y")
        params.update({"x": x, "y": y, "coordinateSpace": coordinate_space})
    if window is not None:
        params["window"] = window["hwnd"] if isinstance(window, Window) else window
    return _default()._write("click", params)


def invoke(id):
    """Invoke a durable element id via UIA InvokePattern (level 4, lease required)."""
    return _default().invoke(id)


def set_value(id, text):
    """Set a durable element id via UIA ValuePattern (level 4, lease required)."""
    return _default().set_value(id, text)


setValue = set_value


def type_text(text, window=None):
    if not _IS_WINDOWS:
        return cu.type_text(text, window=window)
    params = {"text": text}
    if window is not None:
        params["window"] = window["hwnd"] if isinstance(window, Window) else window
    return _default()._write("type_text", params)


def key(combo, window=None):
    if not _IS_WINDOWS:
        return cu.key(combo, window=window)
    params = {"combo": combo}
    if window is not None:
        params["window"] = window["hwnd"] if isinstance(window, Window) else window
    return _default()._write("key", params)


def focus(window):
    if not _IS_WINDOWS:
        return cu.focus(window)
    if isinstance(window, Window):
        window = window.hwnd
    return _default()._write("focus", {"window": window})


class Desktop:
    """One client connection to the `desktop:main` device daemon."""

    def __init__(self):
        self.device = DEVICE
        self._client = None
        self._lease_token = None
        self.changed = False
        self.changes = None
        self.last = None

    def __repr__(self):
        return f"Desktop(device={self.device!r}, connected={self._client is not None})"

    def _ensure_client(self):
        if self._client is None:
            try:
                self._client = SyncDeviceClient.open(
                    DEVICE,
                    adapter=ADAPTER_SPEC,
                    client_label="computer-use-facade",
                    create=True,
                )
            except DeviceError as exc:
                raise _refused_from(exc) from None
        return self._client

    @property
    def daemon_pid(self):
        client = self._ensure_client()
        return client.hello.get("pid") if client.hello else None

    def _request(self, method, params=None, lease_token=None):
        client = self._ensure_client()
        try:
            return client.request(method, params or {}, lease_token=lease_token)
        except DeviceError as exc:
            raise _refused_from(exc) from None

    def _write(self, method, params=None):
        self._ensure_client()
        if self._lease_token is None:
            result = self.acquire_lease()
            if not result.get("granted"):
                holder = result.get("holder")
                message = result.get("message") or "lease refused"
                raise Refused(
                    f"{result.get('reason', 'lease_held')}: {message}; "
                    f"holder={json.dumps(holder, ensure_ascii=False)}",
                    data=result,
                )
            self._lease_token = result["token"]
        try:
            answer = self._request(method, params, lease_token=self._lease_token)
        except Refused as exc:
            if exc.code == -32030:
                self._lease_token = None
            raise
        self.last = answer
        self.changed = (
            bool(answer.get("changed")) if isinstance(answer, dict) else False
        )
        self.changes = answer.get("diff") if isinstance(answer, dict) else None
        return answer

    def attach(self):
        client = self._ensure_client()
        try:
            return client.attach()
        except DeviceError as exc:
            raise _refused_from(exc) from None

    def acquire_lease(self, metadata=None):
        client = self._ensure_client()
        try:
            result = client.acquire_lease(
                metadata or {"pid": os.getpid(), "facade": "computer_use"}
            )
        except DeviceError as exc:
            raise _refused_from(exc) from None
        if result.get("granted"):
            self._lease_token = result["token"]
        return result

    def release_lease(self):
        if self._client is None:
            return {"released": False, "reason": "not_connected"}
        try:
            result = self._client.release_lease(self._lease_token)
        except DeviceError as exc:
            raise _refused_from(exc) from None
        self._lease_token = None
        return result

    def subscribe(self, events):
        return self._ensure_client().subscribe(events)

    def next_event(self):
        return self._ensure_client().next_event()

    def disconnect(self):
        if self._client is not None:
            self._client.close()
            self._client = None
        self._lease_token = None

    def close(self):
        """Disconnect and terminate the desktop daemon (exact pid)."""
        self.disconnect()
        return _close_daemon()

    stop = close

    def windows(self):
        return [Window(self, row) for row in self._request("windows")["windows"]]

    def window(self, spec):
        if isinstance(spec, Window):
            return spec
        wins = self.windows()
        if isinstance(spec, dict) and "hwnd" in spec:
            spec = spec["hwnd"]
        if isinstance(spec, int) or (isinstance(spec, str) and spec.isdigit()):
            hwnd = int(spec)
            hits = [w for w in wins if w.hwnd == hwnd]
        else:
            needle = str(spec).lower()
            hits = [w for w in wins if needle in w.title.lower()]
        if len(hits) == 1:
            return hits[0]
        raise Refused(
            f"expected exactly one window for {spec!r}, found {len(hits)}",
            data={
                "candidates": [
                    {"hwnd": w.hwnd, "title": w.title} for w in (hits or wins)
                ]
            },
        )

    def tree(self, window=None, depth=5, limit=150):
        spec = window.hwnd if isinstance(window, Window) else window
        return self._request("tree", {"window": spec, "depth": depth, "limit": limit})[
            "nodes"
        ]

    def invoke(self, id):
        answer = self._write("invoke", {"id": id})
        return answer

    def set_value(self, id, text):
        return self._write("setValue", {"id": id, "text": text})

    setValue = set_value

    def click(
        self,
        target=None,
        y=None,
        *,
        id=None,
        x=None,
        double=False,
        right=False,
        window=None,
        coordinate_space="screenshot-pixels",
    ):
        params = {"double": double, "right": right}
        if id is None and isinstance(target, str) and target.startswith(ID_PREFIX):
            id = target
        elif id is None and isinstance(target, dict) and "id" in target:
            id = target["id"]
        elif (
            id is None
            and isinstance(target, (int, float))
            and y is not None
            and x is None
        ):
            x = target
        if id is not None:
            params["id"] = id
        else:
            if x is None or y is None:
                raise Refused("click needs an element id or x and y")
            params.update({"x": x, "y": y, "coordinateSpace": coordinate_space})
        if window is not None:
            params["window"] = window.hwnd if isinstance(window, Window) else window
        return self._write("click", params)

    def shot(self, window=None, scale=1.0, out_path=None):
        spec = window.hwnd if isinstance(window, Window) else window
        answer = self._request(
            "shot", {"window": spec, "scale": scale, "out_path": out_path}
        )
        return answer["image"]


class Window:
    """One top-level window on the desktop, addressed by hwnd; writes return `self`."""

    def __init__(self, desktop, info):
        self._desktop = desktop
        self.hwnd = int(info["hwnd"])
        self.id = str(self.hwnd)
        self.title = info.get("title", "")
        self.pid = info.get("pid", 0)
        self.rect = [
            info.get("x", 0),
            info.get("y", 0),
            info.get("w", 0),
            info.get("h", 0),
        ]
        self.changed = False
        self.changes = None
        self.last = None
        self.last_shot = None

    def __repr__(self):
        return f"Window(hwnd={self.hwnd}, title={self.title!r})"

    def _call(self, method, params=None, write=True):
        params = dict(params or {})
        params["window"] = self.hwnd
        answer = (
            self._desktop._write(method, params)
            if write
            else self._desktop._request(method, params)
        )
        if write:
            self.last = answer
            self.changed = bool(answer.get("changed"))
            self.changes = answer.get("diff")
        return answer

    def tree(self, depth=5, limit=150):
        return self._call("tree", {"depth": depth, "limit": limit}, write=False)[
            "nodes"
        ]

    def invoke(self, id):
        self._call("invoke", {"id": id})
        return self

    def set_value(self, id, text):
        self._call("setValue", {"id": id, "text": text})
        return self

    setValue = set_value

    def click(
        self,
        target=None,
        y=None,
        *,
        id=None,
        x=None,
        double=False,
        right=False,
        coordinate_space="screenshot-pixels",
    ):
        params = {"double": double, "right": right}
        if id is None and isinstance(target, str) and target.startswith(ID_PREFIX):
            id = target
        elif id is None and isinstance(target, dict) and "id" in target:
            id = target["id"]
        elif (
            id is None
            and isinstance(target, (int, float))
            and y is not None
            and x is None
        ):
            x = target
        if id is not None:
            params["id"] = id
        else:
            if x is None or y is None:
                raise Refused("click needs an element id or x and y")
            params.update({"x": x, "y": y, "coordinateSpace": coordinate_space})
        self._call("click", params)
        return self

    def type_text(self, text):
        self._call("type_text", {"text": text})
        return self

    def key(self, combo):
        self._call("key", {"combo": combo})
        return self

    def focus(self):
        self._call("focus", {"window": self.hwnd})
        return self

    def shot(self, scale=1.0, out_path=None):
        answer = self._call("shot", {"scale": scale, "out_path": out_path}, write=False)
        self.last_shot = answer
        return answer["image"]
