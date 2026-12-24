"""Desktop ResourceAdapter: daemon-owned UIA, background-first input, policy and lease gates."""

import asyncio
import contextlib
import ctypes
import logging
import math
import os
import sys
import time

from gongga_device.adapter import ResourceAdapter
from gongga_device.errors import DeviceError
from gongga_device.registry import ensure_private_directory, paths_for

from . import cuwin, wininput
from .cu_errors import ERROR_NAMES, named_error
from .elements import ID_PREFIX, ElementRegistry, diff_maps, public_signature
from .policy import (
    LEVEL_FOCUS,
    LEVEL_NO_INTERRUPTION,
    LEVEL_RESTORE,
    LEVEL_SYSTEM_INPUT,
    InputActivitySampler,
    policy_refusal,
    read_policy,
)

LOGGER = logging.getLogger(__name__)

DEVICE = "desktop:main"
ADAPTER_SPEC = "skills.computer_use.adapter:DesktopAdapter"

WRITE_METHODS = frozenset(
    {
        "invoke",
        "setValue",
        "show",
        "focus",
        "click",
        "key",
        "type_text",
        "paste",
        "drag",
        "scroll",
    }
)
READ_METHODS = frozenset(
    {"windows", "tree", "showDiff", "shot", "getCapabilities", "doctor", "state"}
)

ALIASES = {
    "pressKey": "key",
    "typeText": "type_text",
    "getAccessibilityTree": "tree",
    "getState": "tree",
    "listWindows": "windows",
    "screenshot": "shot",
}

FIXED_LEVELS = {
    "invoke": LEVEL_NO_INTERRUPTION,
    "setValue": LEVEL_NO_INTERRUPTION,
    "show": LEVEL_RESTORE,
    "focus": LEVEL_FOCUS,
}
ROUTE_LEVEL_METHODS = frozenset(
    {"click", "key", "type_text", "paste", "drag", "scroll"}
)

ERR_POLICY_REFUSED = -32041
NOT_READY = -32002
DIFF_RETURN_LIMIT = 50
DEFAULT_DRAG_STEPS = 10
CUWIN_KEY_NAMES = {"control": "ctrl", "escape": "esc", "return": "enter"}


class DesktopAdapter(ResourceAdapter):
    """Owns UIA and input hooks on the interactive desktop; reads free, writes lease-gated."""

    def __init__(self):
        self.emit = None
        self.loop = None
        self.uia = None
        self.mod = None
        self.root = None
        self.true_cond = None
        self.epoch = 0
        self.windows_cache = {}
        self.last_shots = {}
        self.last_tree_maps = {}
        self.last_tree_ids = {}
        self._tree_seq = 0
        self.elements = ElementRegistry()
        self.sampler = InputActivitySampler()
        self._event_handlers = ()
        self._tasks = set()
        self._reconcile_queued = False
        self._shot_seq = 0
        self._closed = False
        self._handlers = {
            "invoke": self._verb_invoke,
            "setValue": self._verb_setValue,
            "show": self._verb_show,
            "focus": self._verb_focus,
            "click": self._verb_click,
            "key": self._verb_key,
            "type_text": self._verb_type_text,
            "paste": self._verb_paste,
            "drag": self._verb_drag,
            "scroll": self._verb_scroll,
            "windows": self._verb_windows,
            "tree": self._verb_tree,
            "showDiff": self._verb_showDiff,
            "shot": self._verb_shot,
            "getCapabilities": self._verb_getCapabilities,
            "doctor": self._verb_doctor,
            "state": self._verb_state,
        }

    # --- lifecycle and events ---

    async def start(self, emit):
        if sys.platform != "win32":
            raise DeviceError(
                "the desktop:main UIA daemon is implemented on Windows only"
            )
        self.emit = emit
        self.loop = asyncio.get_running_loop()
        self.epoch = int(time.time() * 1000)
        self.sampler.start()
        self.mod = cuwin.uia_module()
        self.uia = cuwin._uia()
        self.root = self.uia.GetRootElement()
        self.true_cond = self.uia.CreateTrueCondition()
        self.elements.bind(self.uia, self.mod, self.true_cond, self.epoch)
        self.windows_cache = {w["hwnd"]: w for w in cuwin.list_windows()}
        self._event_handlers = _make_uia_handlers(
            self.mod, self._on_window_event, self._on_focus_event
        )
        event_handler, focus_handler = self._event_handlers
        # TreeScope_Subtree: close notifications fire per descendant, so broadcasts come
        # from reconciling top-level windows, never raw UIA callbacks.
        self.uia.AddAutomationEventHandler(
            self.mod.UIA_Window_WindowOpenedEventId, self.root, 7, None, event_handler
        )
        self.uia.AddAutomationEventHandler(
            self.mod.UIA_Window_WindowClosedEventId, self.root, 7, None, event_handler
        )
        self.uia.AddFocusChangedEventHandler(None, focus_handler)

    def _schedule(self, coroutine):
        if self._closed or self.loop is None:
            coroutine.close()
            return
        task = self.loop.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _require_emit(self):
        # Invariant: the daemon dispatches only after start(emit) completed, so an
        # unstarted emitter is a protocol violation, never a silent no-op.
        if self.emit is None:
            raise DeviceError("the desktop adapter emitter is not started", NOT_READY)
        return self.emit

    def _require_uia(self):
        if self.uia is None:
            raise DeviceError("the desktop UIA client is not started", NOT_READY)
        return self.uia

    def _require_mod(self):
        if self.mod is None:
            raise DeviceError(
                "the desktop UIA typelib module is not started", NOT_READY
            )
        return self.mod

    def _on_window_event(self, event_id):
        if self._reconcile_queued or self.loop is None:
            return
        self._reconcile_queued = True
        self.loop.call_soon_threadsafe(self._flush_reconcile_threadsafe)

    def _flush_reconcile_threadsafe(self):
        if self._closed:
            self._reconcile_queued = False
            return
        self._schedule(self._reconcile_windows())

    async def _reconcile_windows(self):
        try:
            emit = self._require_emit()
            await asyncio.sleep(0)
            current = {w["hwnd"]: w for w in cuwin.list_windows()}
            previous = self.windows_cache
            self.windows_cache = current
            for hwnd, row in current.items():
                if hwnd not in previous:
                    await emit("window_opened", {"window": row})
            for hwnd, row in previous.items():
                if hwnd not in current:
                    await emit("window_closed", {"window": row})
        finally:
            self._reconcile_queued = False

    def _on_focus_event(self, element_info):
        if self.loop is None:
            return
        self.loop.call_soon_threadsafe(
            lambda: self._schedule(self._emit_focus(element_info))
        )

    async def _emit_focus(self, element_info):
        if self._closed or self.uia is None:
            return
        emit = self._require_emit()
        foreground = cuwin.foreground()
        focused = None
        for row in cuwin.list_windows():
            if row["hwnd"] == element_info.get("topLevelHwnd"):
                focused = row
                break
        if focused is None:
            focused = foreground
        self.windows_cache[foreground["hwnd"]] = foreground
        await emit(
            "focus_changed",
            {"window": focused, "foreground": foreground, "element": element_info},
        )

    async def close(self):
        if self._closed:
            return
        self._closed = True
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
        self._tasks.clear()
        if self.uia is not None:
            with contextlib.suppress(Exception):
                self.uia.RemoveAllEventHandlers()
        self._event_handlers = ()
        self.root = None
        self.true_cond = None
        self.uia = None
        self.elements.clear()
        self.sampler.stop()

    # --- ResourceAdapter contract ---

    @staticmethod
    def _canonical(method):
        canonical = ALIASES.get(method, method)
        if canonical in WRITE_METHODS or canonical in READ_METHODS:
            return canonical
        raise DeviceError(f"unknown desktop method: {method}", -32601)

    def requires_lease(self, method, params):
        canonical = self._canonical(method)
        if canonical in WRITE_METHODS:
            return True
        return False

    def _method_level(self, canonical, params):
        if "useSystemInput" in params and not isinstance(
            params["useSystemInput"], bool
        ):
            raise DeviceError("useSystemInput must be a boolean", -32602)
        if "relative" in params and not isinstance(params["relative"], bool):
            raise DeviceError("relative must be a boolean", -32602)
        if canonical in FIXED_LEVELS:
            return FIXED_LEVELS[canonical]
        if canonical in ROUTE_LEVEL_METHODS:
            return (
                LEVEL_SYSTEM_INPUT
                if params.get("useSystemInput") is True
                else LEVEL_NO_INTERRUPTION
            )
        raise DeviceError(f"method has no disruption level: {canonical}", -32601)

    def snapshot(self):
        windows = cuwin.list_windows()
        self.windows_cache = {w["hwnd"]: w for w in windows}
        foreground = int(cuwin.user32.GetForegroundWindow())
        return {
            "device": DEVICE,
            "platform": sys.platform,
            "epoch": self.epoch,
            "pid": os.getpid(),
            "windows": windows,
            "foreground": foreground,
            "input": self.sampler.facts(),
            "policy": self._policy_view(),
            "levels": self._levels_doc(),
            "errorNames": list(ERROR_NAMES),
            "events": ["window_opened", "window_closed", "focus_changed"],
        }

    async def handle(self, method, params, context):
        params = params or {}
        canonical = self._canonical(method)
        self.requires_lease(canonical, params)
        if canonical in WRITE_METHODS:
            self._enforce_policy(self._method_level(canonical, params), context)
        return self._handlers[canonical](params)

    def _enforce_policy(self, level, context):
        policy, source, path = read_policy()
        facts = self.sampler.facts()
        refusal = policy_refusal(level, policy, source, path, facts)
        if refusal is not None:
            extra = dict(refusal)
            extra["lease"] = context.lease
            name = extra.pop("name", "POLICY_REFUSED")
            fact = extra.pop("fact", "policy refused action")
            raise named_error(name, fact, extra, code=ERR_POLICY_REFUSED)

    def _policy_view(self):
        policy, source, path = read_policy()
        return {
            "allowed_levels": policy["allowed_levels"],
            "level_idle_ms": policy["level_idle_ms"],
            "source": source,
            "path": path,
        }

    @staticmethod
    def _levels_doc():
        return {
            "fixed": dict(FIXED_LEVELS),
            "routeDependent": {
                "methods": sorted(ROUTE_LEVEL_METHODS),
                "background": LEVEL_NO_INTERRUPTION,
                "useSystemInputTrue": LEVEL_SYSTEM_INPUT,
            },
        }

    # --- window and geometry helpers ---

    def _resolve_window(self, spec):
        windows = cuwin.list_windows()
        self.windows_cache = {w["hwnd"]: w for w in windows}
        if isinstance(spec, dict) and "hwnd" in spec:
            spec = spec["hwnd"]
        elif isinstance(spec, str) and spec.startswith(ID_PREFIX):
            spec = self.elements.decode_id(spec)["w"]
        if spec is None:
            fg = int(cuwin.user32.GetForegroundWindow())
            for row in windows:
                if row["hwnd"] == fg:
                    return row
            raise named_error(
                "WINDOW_CHANGED",
                "foreground window is not a visible titled window on this desktop",
                {"candidates": windows},
            )
        if isinstance(spec, int) or (isinstance(spec, str) and spec.isdigit()):
            hwnd = int(spec)
            for row in windows:
                if row["hwnd"] == hwnd:
                    return row
            raise named_error(
                "WINDOW_CHANGED",
                f"window hwnd {hwnd} is not a visible top-level window now",
                {"hwnd": hwnd, "candidates": windows},
            )
        text = str(spec).lower()
        hits = [w for w in windows if text in w["title"].lower()]
        if len(hits) == 1:
            return hits[0]
        if not hits:
            raise named_error(
                "WINDOW_CHANGED",
                f"no top-level window title contains {spec!r}",
                {"candidates": windows},
            )
        raise named_error(
            "WINDOW_NOT_FOUND",
            f"window {spec!r} is ambiguous ({len(hits)} matches); pass an hwnd",
            {"candidates": hits},
        )

    @staticmethod
    def _fg():
        return int(cuwin.user32.GetForegroundWindow())

    def _focus_win(self, win):
        hwnd = int(win["hwnd"])
        user32 = cuwin.user32
        if not cuwin.force_foreground(hwnd):
            raise named_error(
                "FOREGROUND_REQUIRED",
                f"SetForegroundWindow did not move focus to hwnd {hwnd} ({win['title']!r})",
                {"window": win, "foreground": int(user32.GetForegroundWindow())},
            )

    def _check_session_unlocked(self):
        fact = wininput.session_lock_fact()
        if fact["locked"]:
            raise named_error(
                "SESSION_LOCKED",
                fact["fact"],
                {"desktopName": fact["desktopName"], "session": fact},
            )

    @staticmethod
    def _check_optional_hold(params):
        hold = params.get("holdMs")
        if hold is not None and (
            isinstance(hold, bool) or not isinstance(hold, int) or hold < 0
        ):
            raise DeviceError("holdMs must be a non-negative integer", -32602)
        return hold

    @staticmethod
    def _check_button_and_count(params):
        button = params.get("mouseButton")
        if button is None:
            button = "right" if params.get("right") else "left"
        if button not in wininput.BUTTON_SPEC:
            raise DeviceError(
                f"mouseButton must be left, right, or middle, got {button!r}", -32602
            )
        count = params.get("clickCount", 2 if params.get("double") else 1)
        if isinstance(count, bool) or count not in (1, 2):
            raise DeviceError("clickCount must be 1 or 2", -32602)
        return button, count

    def _point_from_params(self, params, win):
        """Return (screen_x, screen_y, coordinate_space_label, relative_pair)."""
        hwnd = win["hwnd"]
        if params.get("relative") is True:
            try:
                sx, sy, _, _ = wininput.relative_point(
                    hwnd, params.get("x"), params.get("y")
                )
            except ValueError as error:
                raise DeviceError(str(error), -32602) from error
            except LookupError as error:
                raise named_error(
                    "WINDOW_CHANGED", str(error), {"window": hwnd}
                ) from error
            return sx, sy, "relative", [params["x"], params["y"]]

        x, y = params.get("x"), params.get("y")
        for label, value in (("x", x), ("y", y)):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                raise DeviceError(f"coordinate {label} must be a finite number", -32602)
        space = params.get("coordinateSpace", "screenshot-pixels")
        if space == "screenshot-pixels":
            last = self.last_shots.get(hwnd)
            if last is None:
                raise named_error(
                    "SCREENSHOT_REQUIRED",
                    f"screenshot-pixels click needs a shot of window hwnd {hwnd} first; call shot(window=...) or pass relative=True",
                    {"window": hwnd, "windowTitle": win.get("title")},
                )
            src, scale = last["src"], last["scale"]
            return (
                round(src[0] + x / scale),
                round(src[1] + y / scale),
                "screenshot-pixels",
                None,
            )
        if space == "screen":
            return int(round(x)), int(round(y)), "screen", None
        raise DeviceError(f"unknown coordinateSpace {space!r}", -32602)

    def _require_client_point(self, win, sx, sy):
        hwnd = win["hwnd"]
        local = wininput.screen_to_client(hwnd, sx, sy)
        width, height = wininput.client_rect_size(hwnd)
        if (
            local is None
            or width <= 0
            or height <= 0
            or not (0 <= local[0] < width and 0 <= local[1] < height)
        ):
            raise named_error(
                "WINDOW_OBSCURED",
                f"screen point ({sx},{sy}) is outside the client area of window hwnd {hwnd} ({win['title']!r})",
                {
                    "window": hwnd,
                    "screenPoint": [sx, sy],
                    "clientPoint": list(local) if local else None,
                    "clientSize": [width, height],
                },
            )
        return local

    def _element_id_param(self, params, required=True):
        value = params.get("id") or params.get("elementId")
        if value is None and not required:
            return None
        if not isinstance(value, str) or not value:
            raise DeviceError(
                "element id must be a non-empty string in 'id' or 'elementId'", -32602
            )
        return value

    def _verified(
        self, hwnd, before, extra=None, foreground_changed=False, hint=None, after=None
    ):
        if after is None:
            after = self.elements.flat_map(hwnd)
        if after is None:
            return {
                "changed": True,
                "windowClosed": True,
                "dispatched": True,
                "window": {"hwnd": hwnd},
                **(extra or {}),
            }
        diff = diff_maps(before, after, DIFF_RETURN_LIMIT)
        changed = (
            bool(
                diff["counts"]["added"]
                or diff["counts"]["removed"]
                or diff["counts"]["changed"]
            )
            or foreground_changed
        )
        answer = {**(extra or {}), "changed": changed, "diff": diff, "dispatched": True}
        if not changed:
            answer["hint"] = hint or (
                "action dispatched but the accessibility tree showed no change; confirm with shot() or tree()"
            )
        return answer

    # --- UIA level 4 verbs ---

    def _verb_invoke(self, params):
        mod = self._require_mod()
        element_id = self._element_id_param(params)
        el, sig, win = self.elements.resolve_element(element_id)
        ptr = el.GetCurrentPattern(mod.UIA_InvokePatternId)
        if not ptr:
            current = self.elements.describe(el, win["hwnd"], sig["p"])
            raise named_error(
                "PATTERN_UNSUPPORTED",
                f"element {current['type']} {current['name']!r} does not support InvokePattern; invoke never falls back to click",
                {"pattern": "Invoke", "current": current},
            )
        before = self.elements.flat_map(win["hwnd"])
        ptr.QueryInterface(mod.IUIAutomationInvokePattern).Invoke()
        return self._verified(
            win["hwnd"],
            before,
            {
                "id": element_id,
                "level": 4,
                "route": "uia-invoke",
                "useSystemInput": False,
                "invoked": {"type": sig["c"], "name": sig["n"]},
            },
        )

    def _verb_setValue(self, params):
        element_id = self._element_id_param(params)
        text = params.get("text") if "text" in params else params.get("value")
        if not isinstance(text, str):
            raise DeviceError("setValue text (or value) must be a string", -32602)
        el, sig, win = self.elements.resolve_element(element_id)
        before_map = self.elements.flat_map(win["hwnd"])
        value_info = self._apply_value_pattern(el, win, sig, text)
        return self._verified(
            win["hwnd"],
            before_map,
            {
                "id": element_id,
                "level": 4,
                "route": "uia-value",
                "useSystemInput": False,
                **value_info,
            },
        )

    def _apply_value_pattern(self, el, win, sig, text):
        mod = self._require_mod()
        ptr = el.GetCurrentPattern(mod.UIA_ValuePatternId)
        if not ptr:
            current = self.elements.describe(el, win["hwnd"], sig["p"])
            raise named_error(
                "PATTERN_UNSUPPORTED",
                f"element {current['type']} {current['name']!r} does not support ValuePattern; setValue never falls back to keystrokes",
                {"pattern": "Value", "current": current},
            )
        vp = ptr.QueryInterface(mod.IUIAutomationValuePattern)
        try:
            vp.SetValue(text)
            actual = vp.CurrentValue
        except Exception as error:
            raise named_error(
                "SET_VALUE_FAILED",
                f"ValuePattern.SetValue failed on {sig['c']} {sig['n']!r}: {error}",
                {"target": public_signature(sig), "error": str(error)},
            ) from error
        return {"value": actual, "verifiedValue": actual == text}

    # --- level 3 and level 2 window verbs ---

    def _verb_show(self, params):
        win = self._resolve_window(params.get("window"))
        hwnd = win["hwnd"]
        before_map = self.elements.flat_map(hwnd)
        user32 = cuwin.user32
        was_minimized = bool(user32.IsIconic(hwnd))
        fg_before = self._fg()
        called = wininput.restore_window_no_activate(hwnd)
        is_iconic_after = bool(user32.IsIconic(hwnd))
        fg_after = self._fg()
        restored = not is_iconic_after
        foreground_changed = fg_before != fg_after
        extra = {
            "level": 3,
            "route": "show-noactivate",
            "useSystemInput": False,
            "window": win,
            "called": called,
            "wasMinimized": was_minimized,
            "restored": restored and was_minimized,
            "isIconicAfter": is_iconic_after,
            "foregroundBefore": fg_before,
            "foregroundAfter": fg_after,
            "foregroundChanged": foreground_changed,
            "osFact": (
                "SW_SHOWNOACTIVATE requests restore without activation, but Windows window manager can still activate on restore; foregroundChanged reports measured GetForegroundWindow before/after"
                if was_minimized
                else "window was not minimized before show()"
            ),
        }
        return self._verified(
            hwnd, before_map, extra, foreground_changed=restored and was_minimized
        )

    def _verb_focus(self, params):
        if params.get("window") is None:
            raise DeviceError("focus requires window", -32602)
        win = self._resolve_window(params.get("window"))
        before = self.elements.flat_map(win["hwnd"])
        fg_before = self._fg()
        self._focus_win(win)
        fg_after = self._fg()
        return self._verified(
            win["hwnd"],
            before,
            {
                "focused": fg_after == win["hwnd"],
                "foreground": fg_after,
                "foregroundBefore": fg_before,
                "foregroundAfter": fg_after,
                "foregroundChanged": fg_before != fg_after,
                "level": 2,
                "route": "focus-foreground",
                "window": win["hwnd"],
            },
            foreground_changed=fg_before != fg_after,
        )

    # --- background-first pointer verbs (level 4, or level 1 with useSystemInput) ---

    def _click_points(self, params):
        element_id = self._element_id_param(params, required=False)
        if element_id is not None:
            el, sig, win = self.elements.resolve_element(element_id)
            rect = None
            try:
                box = el.CurrentBoundingRectangle
                rect = [
                    int(box.left),
                    int(box.top),
                    int(box.right - box.left),
                    int(box.bottom - box.top),
                ]
            except Exception as error:
                raise named_error(
                    "STALE_SNAPSHOT",
                    f"element rectangle unavailable: {error}",
                    {"target": public_signature(sig)},
                ) from error
            if rect is None or rect[2] <= 0 or rect[3] <= 0:
                raise named_error(
                    "WINDOW_OBSCURED",
                    f"element {sig['c']} {sig['n']!r} has no visible rectangle to click",
                    {"rect": rect, "window": win["hwnd"]},
                )
            sx, sy = rect[0] + rect[2] // 2, rect[1] + rect[3] // 2
            element_hwnd = int(el.CurrentNativeWindowHandle or 0)
            return element_id, win, sx, sy, "element-rect", None, element_hwnd

        win = self._resolve_window(params.get("window"))
        sx, sy, space, relpair = self._point_from_params(params, win)
        self._require_client_point(win, sx, sy)
        return None, win, sx, sy, space, relpair, 0

    def _verb_click(self, params):
        button, click_count = self._check_button_and_count(params)
        hold_ms = self._check_optional_hold(params)
        use_system = params.get("useSystemInput") is True
        element_id, win, sx, sy, space, relpair, element_hwnd = self._click_points(
            params
        )

        if use_system:
            self._check_session_unlocked()
            if wininput.user32.IsIconic(win["hwnd"]):
                raise named_error(
                    "WINDOW_OBSCURED",
                    f"window hwnd {win['hwnd']} is minimized; call show() or focus() before system mouse click",
                    {"window": win["hwnd"], "minimized": True},
                )
            fg_before = self._fg()
            self._focus_win(win)
            if element_id is not None:
                el, sig, _ = self.elements.resolve_element(element_id)
                box = el.CurrentBoundingRectangle
                sx, sy = (
                    int(box.left + (box.right - box.left) // 2),
                    int(box.top + (box.bottom - box.top) // 2),
                )
            covering = wininput.window_from_point_root(sx, sy)
            if covering != win["hwnd"]:
                raise named_error(
                    "WINDOW_OBSCURED",
                    f"another window (hwnd {covering}) covers target point ({sx},{sy}) even after focusing hwnd {win['hwnd']}",
                    {
                        "window": win["hwnd"],
                        "coveringWindow": covering,
                        "screenPoint": [sx, sy],
                    },
                )
            before = self.elements.flat_map(win["hwnd"])
            wininput.system_mouse_click(sx, sy, button, click_count, hold_ms)
            fg_after = self._fg()
            return self._verified(
                win["hwnd"],
                before,
                {
                    "id": element_id,
                    "level": 1,
                    "route": "system-input",
                    "useSystemInput": True,
                    "mouseButton": button,
                    "clickCount": click_count,
                    "point": {"screen": [sx, sy]},
                    "coordinateSpace": space,
                    "relative": relpair,
                    "foregroundBefore": fg_before,
                    "foregroundAfter": fg_after,
                    "foregroundUnchanged": fg_before == fg_after,
                    "limitations": wininput.SYSTEM_INPUT_NOTES,
                },
            )

        recipient = wininput.mouse_recipient_for_element(
            win["hwnd"], element_hwnd, sx, sy
        )
        if recipient is None or not wininput.is_window(recipient):
            raise named_error(
                "WINDOW_OBSCURED",
                f"could not resolve a background mouse recipient HWND at screen point ({sx},{sy}) inside window {win['hwnd']}",
                {
                    "window": win["hwnd"],
                    "screenPoint": [sx, sy],
                    "hint": "pass useSystemInput: true for explicit foreground system input",
                },
            )
        client_pt = wininput.screen_to_client(recipient, sx, sy)
        if client_pt is None:
            raise named_error(
                "WINDOW_CHANGED",
                f"recipient hwnd {recipient} left window {win['hwnd']}",
                {"recipientHwnd": recipient},
            )
        before = self.elements.flat_map(win["hwnd"])
        fg_before = self._fg()
        posted, sent, last_err = wininput.post_click(
            recipient, client_pt[0], client_pt[1], button, click_count, hold_ms
        )
        fg_after = self._fg()
        if posted != sent:
            raise named_error(
                "FOREGROUND_REQUIRED",
                f"PostMessage click to hwnd {recipient} failed ({posted}/{sent} messages posted, Win32 error {last_err}); background click was NOT replaced by foreground input",
                {
                    "reason": "postmessage_failed",
                    "posted": posted,
                    "sent": sent,
                    "lastError": last_err,
                    "route": "background-postmessage",
                    "hint": "pass useSystemInput: true for explicit foreground system input",
                },
            )
        return self._verified(
            win["hwnd"],
            before,
            {
                "id": element_id,
                "level": 4,
                "route": "background-postmessage",
                "useSystemInput": False,
                "posted": True,
                "sentMessages": sent,
                "recipientHwnd": recipient,
                "mouseButton": button,
                "clickCount": click_count,
                "point": {"screen": [sx, sy], "client": list(client_pt)},
                "coordinateSpace": space,
                "relative": relpair,
                "foregroundBefore": fg_before,
                "foregroundAfter": fg_after,
                "foregroundUnchanged": fg_before == fg_after,
                "limitations": wininput.BACKGROUND_INPUT_NOTES,
            },
            hint=(
                "PostMessage click was queued without changing foreground. Stock WinForms buttons and "
                "EnableMouseInPointer frameworks (UWP/WPF/WinUI) can ignore posted mouse messages; if diff is "
                "empty, pass useSystemInput: true explicitly (level 1, policy gated) or invoke(id) on buttons."
            ),
        )

    # --- keyboard and text verbs ---

    def _key_spec(self, params):
        combo = params.get("combo")
        key = params.get("key")
        modifiers = params.get("modifiers")
        if combo is None and isinstance(key, str) and "+" in key and not modifiers:
            combo, key = key, None
        try:
            mod_vks, key_vk, extended = wininput.parse_key_spec(
                combo=combo, key=key, modifiers=modifiers
            )
        except ValueError as error:
            raise DeviceError(str(error), -32602) from error
        mod_names = {0x11: "ctrl", 0x10: "shift", 0x12: "alt", 0x5B: "win"}
        raw_key_name = (
            str(key if key is not None else str(combo).split("+")[-1]).strip().lower()
        )
        raw_key_name = CUWIN_KEY_NAMES.get(raw_key_name, raw_key_name)
        normalized = "+".join([mod_names[vk] for vk in mod_vks] + [raw_key_name])
        return mod_vks, key_vk, extended, normalized

    def _verb_key(self, params):
        mod_vks, key_vk, extended, normalized = self._key_spec(params)
        hold_ms = self._check_optional_hold(params)
        use_system = params.get("useSystemInput") is True
        element_id = self._element_id_param(params, required=False)
        el = None
        if element_id is not None:
            el, _, win = self.elements.resolve_element(element_id)
        else:
            win = self._resolve_window(params.get("window"))

        if use_system:
            self._check_session_unlocked()
            fg_before = self._fg()
            self._focus_win(win)
            before = self.elements.flat_map(win["hwnd"])
            try:
                sent = cuwin.send_keys(normalized)
            except ValueError as error:
                raise DeviceError(str(error), -32602) from error
            expected = (len(mod_vks) + 1) * 2
            if sent != expected:
                raise named_error(
                    "INPUT_DROPPED",
                    f"SendInput dropped key events for {normalized} (delivered {sent} of {expected})",
                    {"sent": sent, "expected": expected, "window": win["hwnd"]},
                )
            return self._verified(
                win["hwnd"],
                before,
                {
                    "combo": normalized,
                    "sent": sent,
                    "level": 1,
                    "route": "system-input",
                    "useSystemInput": True,
                    "foregroundBefore": fg_before,
                    "foregroundAfter": self._fg(),
                    "limitations": wininput.SYSTEM_INPUT_NOTES,
                },
            )

        if mod_vks:
            raise named_error(
                "FOREGROUND_REQUIRED",
                f"PostMessage modifier chord {normalized!r} is unreliable on Windows because posted messages do not update keyboard-state snapshots; refusing to risk inserting the bare key instead of the chord",
                {
                    "reason": "background_modifier_chord",
                    "combo": normalized,
                    "window": win["hwnd"],
                    "hint": "pass useSystemInput: true (level 1, policy gated) for modifier chords, or use paste()/setValue for text",
                },
            )
        if wininput.is_uwp_window(win["hwnd"]):
            raise named_error(
                "FOREGROUND_REQUIRED",
                f"UWP window hwnd {win['hwnd']} (class {wininput.window_class(win['hwnd'])!r}) does not support PostMessage background keyboard (AttachThreadInput unavailable); nothing was posted",
                {
                    "reason": "uwp-background-keyboard",
                    "window": win["hwnd"],
                    "windowClass": wininput.window_class(win["hwnd"]),
                    "hint": "pass useSystemInput: true for explicit foreground system input",
                },
            )
        recipient = (
            int(el.CurrentNativeWindowHandle or 0) if el is not None else 0
        ) or wininput.focused_hwnd(win["hwnd"])
        if not wininput.is_window(recipient):
            raise named_error(
                "WINDOW_CHANGED",
                f"keyboard recipient hwnd {recipient} is no longer a window",
                {"recipientHwnd": recipient},
            )
        before = self.elements.flat_map(win["hwnd"])
        fg_before = self._fg()
        posted, sent, last_err = wininput.post_key_combo(
            recipient, mod_vks, key_vk, extended, hold_ms
        )
        fg_after = self._fg()
        if posted != sent:
            raise named_error(
                "FOREGROUND_REQUIRED",
                f"PostMessage keyboard to hwnd {recipient} failed ({posted}/{sent} messages posted, Win32 error {last_err}); not replaced by foreground input",
                {
                    "reason": "postmessage_failed",
                    "posted": posted,
                    "sent": sent,
                    "lastError": last_err,
                    "route": "background-postmessage",
                    "hint": "pass useSystemInput: true for explicit foreground system input",
                },
            )
        return self._verified(
            win["hwnd"],
            before,
            {
                "combo": normalized,
                "keyVk": key_vk,
                "level": 4,
                "route": "background-postmessage",
                "useSystemInput": False,
                "posted": True,
                "sentMessages": sent,
                "recipientHwnd": recipient,
                "modifiersReliable": True,
                "foregroundBefore": fg_before,
                "foregroundAfter": fg_after,
                "foregroundUnchanged": fg_before == fg_after,
                "limitations": wininput.BACKGROUND_INPUT_NOTES,
            },
            hint=(
                "PostMessage WM_KEYDOWN/UP was queued without changing foreground; posted messages do not update "
                "keyboard-state snapshots, so modifier chords are unreliable. Pass useSystemInput: true explicitly "
                "(level 1, policy gated) if the fresh tree shows no effect."
            ),
        )

    def _verb_type_text(self, params):
        text = params.get("text")
        if not isinstance(text, str):
            raise DeviceError("type_text text must be a string", -32602)
        use_system = params.get("useSystemInput") is True
        element_id = self._element_id_param(params, required=False)
        el = None
        if element_id is not None:
            el, sig, win = self.elements.resolve_element(element_id)
        else:
            win = self._resolve_window(params.get("window"))

        if use_system:
            self._check_session_unlocked()
            fg_before = self._fg()
            self._focus_win(win)
            before = self.elements.flat_map(win["hwnd"])
            sent = cuwin.type_text(text)
            expected = len(text.encode("utf-16-le", errors="surrogatepass")) // 2 * 2
            if sent != expected:
                raise named_error(
                    "INPUT_DROPPED",
                    f"SendInput dropped keyboard events (delivered {sent} of {expected})",
                    {"sent": sent, "expected": expected, "window": win["hwnd"]},
                )
            return self._verified(
                win["hwnd"],
                before,
                {
                    "chars": len(text),
                    "sent": sent,
                    "level": 1,
                    "route": "system-input",
                    "useSystemInput": True,
                    "foregroundBefore": fg_before,
                    "foregroundAfter": self._fg(),
                    "window": win["hwnd"],
                },
            )

        if el is not None and not use_system:
            mod = self._require_mod()
            ptr = el.GetCurrentPattern(mod.UIA_ValuePatternId)
            if ptr:
                vp = ptr.QueryInterface(mod.IUIAutomationValuePattern)
                if not vp.CurrentIsReadOnly:
                    before_map = self.elements.flat_map(win["hwnd"])
                    fg_before = self._fg()
                    base_text = vp.CurrentValue or ""
                    vp.SetValue(base_text + text)
                    actual = vp.CurrentValue
                    fg_after = self._fg()
                    return self._verified(
                        win["hwnd"],
                        before_map,
                        {
                            "level": 4,
                            "route": "uia-value-append",
                            "useSystemInput": False,
                            "value": actual,
                            "verifiedValue": actual == base_text + text,
                            "foregroundBefore": fg_before,
                            "foregroundAfter": fg_after,
                            "foregroundUnchanged": fg_before == fg_after,
                        },
                    )

        recipient = (
            int(el.CurrentNativeWindowHandle or 0) if el is not None else 0
        ) or wininput.focused_hwnd(win["hwnd"])
        if not wininput.is_window(recipient):
            raise named_error(
                "WINDOW_CHANGED",
                f"WM_CHAR recipient hwnd {recipient} is no longer a window",
                {"recipientHwnd": recipient},
            )
        before_map = self.elements.flat_map(win["hwnd"])
        fg_before = self._fg()
        posted, units, last_err = wininput.post_char_units(recipient, text)
        fg_after = self._fg()
        if posted != units:
            raise named_error(
                "FOREGROUND_REQUIRED",
                f"PostMessage WM_CHAR to hwnd {recipient} failed ({posted}/{units} UTF-16 units posted, Win32 error {last_err}); not replaced by foreground typing",
                {
                    "reason": "postmessage_failed",
                    "posted": posted,
                    "units": units,
                    "lastError": last_err,
                    "route": "wm-char",
                    "hint": "pass useSystemInput: true for explicit foreground system input",
                },
            )
        return self._verified(
            win["hwnd"],
            before_map,
            {
                "chars": len(text),
                "units": units,
                "level": 4,
                "route": "wm-char",
                "useSystemInput": False,
                "posted": True,
                "recipientHwnd": recipient,
                "foregroundBefore": fg_before,
                "foregroundAfter": fg_after,
                "foregroundUnchanged": fg_before == fg_after,
            },
            hint=(
                "WM_CHAR units were posted to the target window's focus HWND without changing foreground, but the "
                "value/tree did not change. Use setValue on an Edit id, or pass useSystemInput: true explicitly."
            ),
        )

    def _paste_consumed(self, hwnd, text):
        after_map = self.elements.flat_map(hwnd)
        values = [
            entry.get("value")
            for entry in (after_map or {}).values()
            if isinstance(entry.get("value"), str)
        ]
        return (
            after_map,
            values,
            bool(after_map is not None and any(text in value for value in values)),
        )

    def _verb_paste(self, params):
        text = params.get("text")
        if not isinstance(text, str) or not text or "\0" in text:
            raise DeviceError(
                "paste text must be a non-empty string without NUL characters", -32602
            )
        fmt = params.get("format", "text")
        if fmt != "text":
            raise DeviceError(
                f"paste format {fmt!r} unsupported; only 'text' clipboard paste is implemented",
                -32602,
            )
        use_system = params.get("useSystemInput") is True

        ok_clip, clip_err = wininput.set_clipboard_text(text)
        if not ok_clip:
            raise named_error(
                "CLIPBOARD_FAILED",
                f"could not write text to system clipboard (Win32 error {clip_err})",
                {"lastError": clip_err},
            )

        element_id = self._element_id_param(params, required=False)
        el = None
        if element_id is not None:
            el, _, win = self.elements.resolve_element(element_id)
        else:
            win = self._resolve_window(params.get("window"))

        if use_system:
            self._check_session_unlocked()
            fg_before = self._fg()
            self._focus_win(win)
            before_map = self.elements.flat_map(win["hwnd"])
            cuwin.send_keys("ctrl+v")
            after_map, _, consumed = self._paste_consumed(win["hwnd"], text)
            if not consumed:
                raise named_error(
                    "PASTE_NOT_CONSUMED",
                    f"clipboard set and foreground Ctrl+V sent to window {win['hwnd']}, but pasted text was not found in UIA values of the window",
                    {
                        "route": "system-input-paste",
                        "window": win["hwnd"],
                        "clipboardOverwritten": True,
                        "hint": "inspect the target field or selection before retrying",
                    },
                )
            return self._verified(
                win["hwnd"],
                before_map,
                {
                    "route": "system-input-paste",
                    "level": 1,
                    "useSystemInput": True,
                    "verifiedPaste": True,
                    "clipboardOverwritten": True,
                    "foregroundBefore": fg_before,
                    "foregroundAfter": self._fg(),
                    "window": win["hwnd"],
                },
                after=after_map,
            )

        recipient = (
            int(el.CurrentNativeWindowHandle or 0) if el is not None else 0
        ) or wininput.focused_hwnd(win["hwnd"])
        if not wininput.is_window(recipient):
            raise named_error(
                "WINDOW_CHANGED",
                f"paste recipient hwnd {recipient} is no longer a window",
                {"recipientHwnd": recipient},
            )
        before_map = self.elements.flat_map(win["hwnd"])
        fg_before = self._fg()
        class_name = wininput.window_class(recipient)
        ok_send, route, last_err = wininput.send_paste_message(recipient, class_name)
        after_map, values_now, consumed = self._paste_consumed(win["hwnd"], text)
        fg_after = self._fg()
        if not consumed:
            raise named_error(
                "PASTE_NOT_CONSUMED",
                f"clipboard paste ({route}, message sent ok={ok_send}, Win32 error {last_err}) to hwnd {recipient} (class {class_name!r}) was not reflected in window UIA values",
                {
                    "route": route,
                    "messageSentOk": ok_send,
                    "lastError": last_err,
                    "recipientHwnd": recipient,
                    "recipientClass": class_name,
                    "valuesNow": values_now[:10],
                    "clipboardOverwritten": True,
                    "foregroundBefore": fg_before,
                    "foregroundAfter": fg_after,
                    "foregroundUnchanged": fg_before == fg_after,
                    "hint": "target ignored background clipboard paste; retry explicitly with useSystemInput: true for foreground Ctrl+V",
                },
            )
        return self._verified(
            win["hwnd"],
            before_map,
            {
                "route": route,
                "level": 4,
                "useSystemInput": False,
                "verifiedPaste": True,
                "clipboardOverwritten": True,
                "recipientHwnd": recipient,
                "recipientClass": class_name,
                "foregroundBefore": fg_before,
                "foregroundAfter": fg_after,
                "foregroundUnchanged": fg_before == fg_after,
                "osLimitNote": wininput.OS_VERIFIED_NOTES[1],
            },
            after=after_map,
        )

    # --- drag and scroll ---

    def _verb_drag(self, params):
        button = params.get("mouseButton", "left")
        if button != "left":
            raise DeviceError("drag currently supports mouseButton='left' only", -32602)
        hold_ms = self._check_optional_hold(params)
        steps = params.get("steps", DEFAULT_DRAG_STEPS)
        if isinstance(steps, bool) or not isinstance(steps, int) or steps < 1:
            raise DeviceError("steps must be a positive integer", -32602)
        use_system = params.get("useSystemInput") is True
        win = self._resolve_window(params.get("window"))
        required_coords = [params.get(k) for k in ("fromX", "fromY", "toX", "toY")]
        if any(v is None for v in required_coords):
            raise DeviceError("drag requires fromX, fromY, toX, toY", -32602)
        from_sx, from_sy, space, from_rel = self._point_from_params(
            {
                "x": required_coords[0],
                "y": required_coords[1],
                "relative": params.get("relative"),
                "coordinateSpace": params.get("coordinateSpace") or "screenshot-pixels",
            },
            win,
        )
        to_sx, to_sy, _, to_rel = self._point_from_params(
            {
                "x": required_coords[2],
                "y": required_coords[3],
                "relative": params.get("relative"),
                "coordinateSpace": params.get("coordinateSpace") or "screenshot-pixels",
            },
            win,
        )
        self._require_client_point(win, from_sx, from_sy)
        self._require_client_point(win, to_sx, to_sy)

        if use_system:
            self._check_session_unlocked()
            fg_before = self._fg()
            self._focus_win(win)
            before_map = self.elements.flat_map(win["hwnd"])
            wininput.system_drag_screen(
                [(from_sx, from_sy), (to_sx, to_sy)], steps, hold_ms
            )
            return self._verified(
                win["hwnd"],
                before_map,
                {
                    "level": 1,
                    "route": "system-input",
                    "useSystemInput": True,
                    "fromScreen": [from_sx, from_sy],
                    "toScreen": [to_sx, to_sy],
                    "steps": steps,
                    "coordinateSpace": space,
                    "foregroundBefore": fg_before,
                    "foregroundAfter": self._fg(),
                    "foregroundUnchanged": fg_before == self._fg(),
                    "limitations": wininput.SYSTEM_INPUT_NOTES,
                },
            )

        recipient = wininput.mouse_recipient(win["hwnd"], from_sx, from_sy)
        if recipient is None or not wininput.is_window(recipient):
            raise named_error(
                "WINDOW_OBSCURED",
                f"no background mouse recipient at drag start ({from_sx},{from_sy}) in window {win['hwnd']}",
                {"hint": "pass useSystemInput: true for explicit foreground drag"},
            )
        c_start = wininput.screen_to_client(recipient, from_sx, from_sy)
        c_end = wininput.screen_to_client(recipient, to_sx, to_sy)
        if c_start is None or c_end is None:
            raise named_error(
                "WINDOW_CHANGED",
                f"ScreenToClient failed on drag recipient hwnd {recipient}",
                {"recipientHwnd": recipient},
            )
        before_map = self.elements.flat_map(win["hwnd"])
        fg_before = self._fg()
        posted, sent, last_err = wininput.post_drag(
            recipient, [c_start, c_end], steps, hold_ms
        )
        fg_after = self._fg()
        if posted != sent:
            raise named_error(
                "FOREGROUND_REQUIRED",
                f"PostMessage drag to hwnd {recipient} failed ({posted}/{sent} messages, Win32 error {last_err}); not replaced by foreground input",
                {
                    "reason": "postmessage_failed",
                    "posted": posted,
                    "sent": sent,
                    "lastError": last_err,
                    "route": "background-postmessage",
                    "hint": "pass useSystemInput: true for explicit foreground drag",
                },
            )
        return self._verified(
            win["hwnd"],
            before_map,
            {
                "level": 4,
                "route": "background-postmessage",
                "useSystemInput": False,
                "posted": True,
                "sentMessages": sent,
                "steps": steps,
                "recipientHwnd": recipient,
                "fromScreen": [from_sx, from_sy],
                "toScreen": [to_sx, to_sy],
                "coordinateSpace": space,
                "relative": [from_rel, to_rel] if from_rel is not None else None,
                "foregroundBefore": fg_before,
                "foregroundAfter": fg_after,
                "foregroundUnchanged": fg_before == fg_after,
                "limitations": wininput.BACKGROUND_INPUT_NOTES,
            },
            hint="PostMessage drag sequence queued without focus change; frameworks reading physical cursor or capture state may ignore it — pass useSystemInput: true explicitly if diff is empty.",
        )

    def _verb_scroll(self, params):
        delta_y = params.get("deltaLinesY", params.get("delta", 0))
        delta_x = params.get("deltaLinesX", 0)
        for label, value in (("deltaLinesY", delta_y), ("deltaLinesX", delta_x)):
            if isinstance(value, bool) or not isinstance(value, int):
                raise DeviceError(f"{label} must be an integer number of lines", -32602)
        if delta_y == 0 and delta_x == 0:
            raise DeviceError(
                "scroll requires a non-zero deltaLinesY or deltaLinesX", -32602
            )
        use_system = params.get("useSystemInput") is True
        win = self._resolve_window(params.get("window"))
        if params.get("relative") is True or (
            params.get("x") is not None and params.get("y") is not None
        ):
            sx, sy, space, relpair = self._point_from_params(params, win)
            self._require_client_point(win, sx, sy)
        else:
            width, height = wininput.client_rect_size(win["hwnd"])
            center = wininput.client_to_screen(win["hwnd"], width // 2, height // 2)
            if center is None:
                raise named_error(
                    "WINDOW_CHANGED",
                    f"ClientToScreen failed for window hwnd {win['hwnd']}",
                    {"window": win["hwnd"]},
                )
            sx, sy = center
            space, relpair = "window-center", None

        if use_system:
            self._check_session_unlocked()
            fg_before = self._fg()
            self._focus_win(win)
            before_map = self.elements.flat_map(win["hwnd"])
            wininput.system_scroll_screen(sx, sy, delta_y, delta_x)
            return self._verified(
                win["hwnd"],
                before_map,
                {
                    "level": 1,
                    "route": "system-input",
                    "useSystemInput": True,
                    "deltaLinesY": delta_y,
                    "deltaLinesX": delta_x,
                    "point": {"screen": [sx, sy]},
                    "coordinateSpace": space,
                    "foregroundBefore": fg_before,
                    "foregroundAfter": self._fg(),
                    "foregroundUnchanged": fg_before == self._fg(),
                },
            )

        recipient = wininput.mouse_recipient(win["hwnd"], sx, sy) or win["hwnd"]
        if not wininput.is_window(recipient):
            raise named_error(
                "WINDOW_CHANGED",
                f"scroll recipient hwnd {recipient} is no longer a window",
                {"recipientHwnd": recipient},
            )
        before_map = self.elements.flat_map(win["hwnd"])
        fg_before = self._fg()
        posted, sent, last_err = wininput.post_scroll(
            recipient, sx, sy, delta_y, delta_x
        )
        fg_after = self._fg()
        if posted != sent:
            raise named_error(
                "FOREGROUND_REQUIRED",
                f"PostMessage scroll to hwnd {recipient} failed ({posted}/{sent} messages, Win32 error {last_err}); not replaced by foreground input",
                {
                    "reason": "postmessage_failed",
                    "posted": posted,
                    "sent": sent,
                    "lastError": last_err,
                    "route": "background-postmessage",
                    "hint": "pass useSystemInput: true for explicit foreground scroll",
                },
            )
        return self._verified(
            win["hwnd"],
            before_map,
            {
                "level": 4,
                "route": "background-postmessage",
                "useSystemInput": False,
                "posted": True,
                "sentMessages": sent,
                "deltaLinesY": delta_y,
                "deltaLinesX": delta_x,
                "recipientHwnd": recipient,
                "point": {"screen": [sx, sy]},
                "coordinateSpace": space,
                "relative": relpair,
                "foregroundBefore": fg_before,
                "foregroundAfter": fg_after,
                "foregroundUnchanged": fg_before == fg_after,
                "limitations": wininput.BACKGROUND_INPUT_NOTES,
            },
            hint="WM_MOUSEWHEEL was posted without focus change; UIA tree diff may not reflect scroll position — confirm with shot() or pass useSystemInput: true.",
        )

    # --- read methods ---

    def _verb_windows(self, params):
        windows = cuwin.list_windows()
        self.windows_cache = {w["hwnd"]: w for w in windows}
        foreground = self._fg()
        for row in windows:
            row["id"] = str(row["hwnd"])
            row["foreground"] = row["hwnd"] == foreground
        return {"windows": windows, "foreground": foreground}

    def _tree_limits(self, params, default_depth=5, default_limit=150):
        depth = params.get("maxDepth", params.get("depth", default_depth))
        limit = params.get("maxElements", params.get("limit", default_limit))
        if isinstance(depth, bool) or not isinstance(depth, int) or depth < 1:
            raise DeviceError("tree depth must be a positive integer", -32602)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise DeviceError("tree limit must be a positive integer", -32602)
        return depth, limit

    def _verb_tree(self, params):
        uia = self._require_uia()
        win = self._resolve_window(params.get("window"))
        depth, limit = self._tree_limits(params)
        if params.get("showDiff") is True:
            return self._tree_diff_since_last(win, depth, limit)
        root = uia.ElementFromHandle(win["hwnd"])
        nodes, truncated, count, flat = self.elements.build_tree(
            root, win["hwnd"], depth, limit
        )
        self._tree_seq += 1
        snap_id = f"{self.epoch}-{self._tree_seq}"
        self.last_tree_maps[win["hwnd"]] = flat
        self.last_tree_ids[win["hwnd"]] = snap_id
        return {
            "window": win,
            "nodes": nodes,
            "truncated": truncated,
            "count": count,
            "snapshotId": snap_id,
            "showDiff": False,
        }

    def _tree_diff_since_last(self, win, depth, limit):
        hwnd = win["hwnd"]
        after = self.elements.flat_map(hwnd, depth=depth, limit=limit)
        if after is None:
            raise named_error(
                "WINDOW_CHANGED",
                f"window hwnd {hwnd} disappeared during tree read",
                {"window": hwnd},
            )
        before = self.last_tree_maps.get(hwnd)
        base_snap = self.last_tree_ids.get(hwnd)
        diff = diff_maps(before or {}, after, DIFF_RETURN_LIMIT)
        self._tree_seq += 1
        new_snap = f"{self.epoch}-{self._tree_seq}"
        self.last_tree_maps[hwnd] = after
        self.last_tree_ids[hwnd] = new_snap
        return {
            "window": win,
            "baseSnapshotId": base_snap,
            "snapshotId": new_snap,
            "hasBaseline": before is not None,
            "changed": any(diff["counts"].values()),
            "diff": diff,
            "showDiff": True,
        }

    def _verb_showDiff(self, params):
        win = self._resolve_window(params.get("window"))
        depth, limit = self._tree_limits(params, default_depth=6, default_limit=400)
        return self._tree_diff_since_last(win, depth, limit)

    def _verb_shot(self, params):
        spec = params.get("window")
        scale = params.get("scale", 1.0)
        if (
            isinstance(scale, bool)
            or not isinstance(scale, (int, float))
            or not math.isfinite(scale)
            or scale <= 0
        ):
            raise DeviceError("shot scale must be a positive finite number", -32602)
        full_screen = spec == "screen" or spec == 0
        win = None if full_screen else self._resolve_window(spec)
        hwnd = win["hwnd"] if win is not None else 0
        shot_dir = paths_for(DEVICE).directory / "shots"
        ensure_private_directory(shot_dir)
        self._shot_seq += 1
        out_path = params.get("out_path")
        path = (
            str(out_path)
            if out_path
            else str(shot_dir / f"{self.epoch}-{self._shot_seq:05d}-hwnd{hwnd}.png")
        )
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        info = cuwin.capture(path, window=win, scale=float(scale))
        src = [int(v) for v in info["src"]]
        last = {
            "image": path,
            "path": path,
            "coordinateSpace": "screenshot-pixels",
            "width": int(info["w"]),
            "height": int(info["h"]),
            "src": src,
            "scale": float(scale),
            "window": win,
        }
        if hwnd:
            self.last_shots[hwnd] = last
        safe_ref = (
            f"@image({path})"
            if not any(c.isspace() for c in path) and ")" not in path
            else None
        )
        return {**last, "imageRef": safe_ref}

    def _verb_getCapabilities(self, params):
        return {
            "device": DEVICE,
            "platform": "windows",
            "methods": sorted(WRITE_METHODS | READ_METHODS | set(ALIASES)),
            "levels": self._levels_doc(),
            "coordinateSpaces": {
                "screenshot-pixels": "pixels of the latest shot() of that window (requires prior shot; SCREENSHOT_REQUIRED otherwise)",
                "screen": "absolute physical screen pixels",
                "relative": "pass relative=true with integer x,y in 0..999 thousandths of the window client width/height",
            },
            "supportedModifiers": ["ctrl", "alt", "shift", "win"],
            "modifierAlias": "control is an alias for ctrl",
            "errorNames": list(ERROR_NAMES),
            "backgroundInputNotes": wininput.BACKGROUND_INPUT_NOTES,
            "systemInputNotes": wininput.SYSTEM_INPUT_NOTES,
            "osVerifiedNotes": list(wininput.OS_VERIFIED_NOTES),
            "policy": self._policy_view(),
            "input": self.sampler.facts(),
        }

    def _verb_doctor(self, params):
        user32 = cuwin.user32
        size = ctypes.sizeof(cuwin.INPUT)
        want = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
        facts = self.sampler.facts()
        session = wininput.session_lock_fact()
        checks = [
            {
                "check": "DPI-aware screen size",
                "ok": user32.GetSystemMetrics(0) > 0,
                "detail": f"{user32.GetSystemMetrics(0)}x{user32.GetSystemMetrics(1)}",
            },
            {
                "check": "INPUT struct size",
                "ok": size == want,
                "detail": f"{size} bytes (expected {want})",
            },
            {
                "check": "UIA client connection",
                "ok": self.uia is not None,
                "detail": "connected",
            },
            {
                "check": "non-injected input activity hooks",
                "ok": facts["hook_installed"],
                "detail": facts,
            },
        ]
        return {
            "ok": all(c["ok"] for c in checks),
            "checks": checks,
            "session": session,
            "policy": self._policy_view(),
            "daemonPid": os.getpid(),
        }

    def _verb_state(self, params):
        return self.snapshot()


def _make_uia_handlers(mod, on_window_event, on_focus_event):
    # Invariant: comtypes is assembled at runtime (cuwin._ensure_comtypes may load a
    # site-packages copy from outside this venv), so static import resolution cannot see it.
    from comtypes import COMObject  # ty: ignore[unresolved-import]

    class EventHandler(COMObject):
        _com_interfaces_ = [mod.IUIAutomationEventHandler]

        def HandleAutomationEvent(self, sender, eventId):
            with contextlib.suppress(Exception):
                on_window_event(eventId)
            return 0

    class FocusHandler(COMObject):
        _com_interfaces_ = [mod.IUIAutomationFocusChangedEventHandler]

        def HandleFocusChangedEvent(self, sender):
            info = {}
            with contextlib.suppress(Exception):
                hwnd = int(sender.CurrentNativeWindowHandle or 0)
                root_hwnd = int(cuwin.user32.GetAncestor(hwnd, 2)) if hwnd else 0
                info = {
                    "nativeHwnd": hwnd,
                    "topLevelHwnd": root_hwnd or hwnd,
                    "name": sender.CurrentName or "",
                    "type": cuwin.CONTROL_TYPES.get(
                        int(sender.CurrentControlType), "Unknown"
                    ),
                }
            with contextlib.suppress(Exception):
                on_focus_event(info)
            return 0

    return EventHandler(), FocusHandler()
