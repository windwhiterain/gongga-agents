"""Desktop ResourceAdapter: one daemon-owned UIA connection, durable element ids, policy gate."""

import asyncio
import base64
import contextlib
import ctypes
import json
import logging
import math
import os
import sys
import time
from typing import Any

from gongga_device.adapter import EventEmitter, ResourceAdapter
from gongga_device.errors import DeviceError
from gongga_device.registry import ensure_private_directory, paths_for

from . import cuwin
from .policy import (
    LEVEL_FOCUS,
    LEVEL_NO_INTERRUPTION,
    LEVEL_SYSTEM_INPUT,
    InputActivitySampler,
    policy_refusal,
    read_policy,
)

LOGGER = logging.getLogger(__name__)

DEVICE = "desktop:main"
ADAPTER_SPEC = "skills.computer_use.adapter:DesktopAdapter"
ID_PREFIX = "el1_"

WRITE_METHODS = frozenset({"invoke", "setValue", "click", "type_text", "key", "focus"})
READ_METHODS = frozenset({"windows", "tree", "shot", "doctor", "state"})

METHOD_LEVELS = {
    "invoke": LEVEL_NO_INTERRUPTION,
    "setValue": LEVEL_NO_INTERRUPTION,
    "focus": LEVEL_FOCUS,
    "click": LEVEL_SYSTEM_INPUT,
    "type_text": LEVEL_SYSTEM_INPUT,
    "key": LEVEL_SYSTEM_INPUT,
}

ERR_POLICY_REFUSED = -32041
ERR_STALE_ID = -32042
ERR_PATTERN_UNSUPPORTED = -32043
ERR_WINDOW_NOT_FOUND = -32044
ERR_FOREGROUND_REQUIRED = -32045
ERR_WINDOW_OBSCURED = -32046
ERR_SCREENSHOT_REQUIRED = -32047
ERR_INPUT_DROPPED = -32048

CANDIDATE_LIMIT = 12
CANDIDATE_MAX_VISITS = 500
DIFF_RETURN_LIMIT = 50
KEY_ALIASES = {"control": "ctrl", "escape": "esc", "return": "enter"}


def _public_signature(sig):
    return {
        "hwnd": sig["w"],
        "runtimeId": sig["r"],
        "type": sig["c"],
        "name": sig["n"],
        "automationId": sig.get("a", ""),
        "path": sig["p"],
    }


def _make_uia_handlers(mod, on_window_event, on_focus_event):
    from comtypes import COMObject  # ty: ignore[unresolved-import]  # Windows COM dependency resolved at runtime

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


class DesktopAdapter(ResourceAdapter):
    """Owns UIA on the interactive desktop; reads are free and writes require the lease."""

    def __init__(self):
        self.emit: EventEmitter | None = None
        self.loop = None
        self.uia: Any = None
        self.mod: Any = None
        self.root = None
        self.true_cond = None
        self.epoch = 0
        self.windows_cache = {}
        self.last_shots = {}
        self.sampler = InputActivitySampler()
        self._event_handlers = ()
        self._tasks = set()
        self._reconcile_queued = False
        self._shot_seq = 0
        self._closed = False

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
        self.windows_cache = {w["hwnd"]: w for w in cuwin.list_windows()}
        self._event_handlers = _make_uia_handlers(
            self.mod, self._on_window_event, self._on_focus_event
        )
        event_handler, focus_handler = self._event_handlers
        # TreeScope_Subtree: window close notifications also fire per descendant, so
        # broadcasts are derived by reconciling top-level windows, never raw callbacks.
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
            await asyncio.sleep(0)
            emit = self.emit
            if emit is None:
                return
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
        emit = self.emit
        if self._closed or self.uia is None or emit is None:
            return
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
            {
                "window": focused,
                "foreground": foreground,
                "element": element_info,
            },
        )

    def _input_facts(self):
        return self.sampler.facts()

    def _policy_view(self):
        policy, source, path = read_policy()
        return {
            "allowed_levels": policy["allowed_levels"],
            "level_idle_ms": policy["level_idle_ms"],
            "source": source,
            "path": path,
        }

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
            "input": self._input_facts(),
            "policy": self._policy_view(),
            "levels": dict(METHOD_LEVELS),
            "events": ["window_opened", "window_closed", "focus_changed"],
        }

    def requires_lease(self, method, params):
        if method in WRITE_METHODS:
            return True
        if method in READ_METHODS:
            return False
        raise DeviceError(f"unknown desktop method: {method}", -32601)

    async def handle(self, method, params, context):
        params = params or {}
        self.requires_lease(method, params)
        if method == "windows":
            return self._windows_answer()
        if method == "state":
            return self.snapshot()
        if method == "doctor":
            return self._doctor()
        if method == "tree":
            return self._tree(params)
        if method == "shot":
            return self._shot(params)

        level = METHOD_LEVELS[method]
        self._enforce_policy(level, context)
        if method == "invoke":
            return self._invoke(params)
        if method == "setValue":
            return self._set_value(params)
        if method == "click":
            return self._click(params)
        if method == "type_text":
            return self._type_text(params)
        if method == "key":
            return self._key(params)
        if method == "focus":
            return self._focus(params)
        raise DeviceError(f"unknown desktop method: {method}", -32601)

    def _enforce_policy(self, level, context):
        policy, source, path = read_policy()
        facts = self._input_facts()
        refusal = policy_refusal(level, policy, source, path, facts)
        if refusal is not None:
            refusal["lease"] = context.lease
            raise DeviceError(refusal["fact"], ERR_POLICY_REFUSED, data=refusal)

    def _windows_answer(self):
        windows = cuwin.list_windows()
        self.windows_cache = {w["hwnd"]: w for w in windows}
        foreground = int(cuwin.user32.GetForegroundWindow())
        for row in windows:
            row["id"] = str(row["hwnd"])
            row["foreground"] = row["hwnd"] == foreground
        return {"windows": windows, "foreground": foreground}

    def _resolve_window(self, spec):
        windows = cuwin.list_windows()
        self.windows_cache = {w["hwnd"]: w for w in windows}
        if isinstance(spec, dict) and "hwnd" in spec:
            spec = spec["hwnd"]
        elif isinstance(spec, str) and spec.startswith("el1_"):
            spec = self._decode_id(spec)["w"]
        if spec is None:
            fg = int(cuwin.user32.GetForegroundWindow())
            for row in windows:
                if row["hwnd"] == fg:
                    return row
            raise DeviceError(
                "foreground window is not a visible titled window on this desktop",
                ERR_WINDOW_NOT_FOUND,
                data={"name": "WINDOW_NOT_FOUND", "candidates": windows},
            )
        if isinstance(spec, int) or (isinstance(spec, str) and spec.isdigit()):
            hwnd = int(spec)
            for row in windows:
                if row["hwnd"] == hwnd:
                    return row
            raise DeviceError(
                f"window hwnd {hwnd} is not a visible top-level window",
                ERR_WINDOW_NOT_FOUND,
                data={
                    "name": "WINDOW_NOT_FOUND",
                    "fact": f"hwnd {hwnd} is not a visible top-level window now",
                    "candidates": windows,
                },
            )
        text = str(spec).lower()
        hits = [w for w in windows if text in w["title"].lower()]
        if len(hits) == 1:
            return hits[0]
        if not hits:
            raise DeviceError(
                f"no top-level window title contains {spec!r}",
                ERR_WINDOW_NOT_FOUND,
                data={
                    "name": "WINDOW_NOT_FOUND",
                    "fact": f"no window title contains {spec!r}",
                    "candidates": windows,
                },
            )
        raise DeviceError(
            f"window {spec!r} is ambiguous ({len(hits)} matches); pass an hwnd",
            ERR_WINDOW_NOT_FOUND,
            data={
                "name": "WINDOW_NOT_FOUND",
                "fact": f"window {spec!r} matches {len(hits)} windows; pass hwnd",
                "candidates": hits,
            },
        )

    def _element_rect(self, el):
        try:
            box = el.CurrentBoundingRectangle
            rect = [
                int(box.left),
                int(box.top),
                int(box.right - box.left),
                int(box.bottom - box.top),
            ]
        except Exception:
            return None
        if rect[2] <= 0 and rect[3] <= 0 and rect[0] == 0 and rect[1] == 0:
            return None
        return rect

    def _element_value(self, el, ctype_id):
        if ctype_id not in (50004, 50003):
            return None
        try:
            ptr = el.GetCurrentPattern(self.mod.UIA_ValuePatternId)
            if not ptr:
                return None
            vp = ptr.QueryInterface(self.mod.IUIAutomationValuePattern)
            if el.CurrentIsPassword:
                return None
            value = vp.CurrentValue
            return value if isinstance(value, str) else None
        except Exception:
            return None

    def _encode_id(self, hwnd, runtime_id, ctype_name, name, path, automation_id=""):
        payload = {
            "e": self.epoch,
            "w": int(hwnd),
            "r": [int(x) for x in runtime_id],
            "c": ctype_name,
            "n": name,
            "a": automation_id or "",
            "p": [int(x) for x in path],
        }
        raw = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode(
            "ascii"
        )
        token = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        return ID_PREFIX + token

    def _decode_id(self, value):
        if not isinstance(value, str) or not value.startswith(ID_PREFIX):
            raise DeviceError(
                f"expected a durable element id starting with {ID_PREFIX!r}",
                -32602,
            )
        token = value[len(ID_PREFIX) :]
        token += "=" * (-len(token) % 4)
        try:
            payload = json.loads(base64.urlsafe_b64decode(token.encode("ascii")))
        except Exception as error:
            raise DeviceError(
                f"malformed durable element id: {error}", -32602
            ) from error
        if not isinstance(payload, dict) or not all(
            key in payload for key in ("e", "w", "r", "c", "n", "p")
        ):
            raise DeviceError("malformed durable element id payload", -32602)
        return payload

    def _describe(self, el, hwnd, path):
        try:
            ctype_id = int(el.CurrentControlType)
        except Exception as error:
            raise DeviceError(
                f"UIA element is no longer available: {error}",
                ERR_STALE_ID,
                data={"name": "STALE_ID", "fact": "UIA element became unavailable"},
            ) from error
        ctype = cuwin.CONTROL_TYPES.get(ctype_id, "Unknown")
        try:
            name = el.CurrentName or ""
        except Exception:
            name = ""
        try:
            auto_id = el.CurrentAutomationId or ""
        except Exception:
            auto_id = ""
        try:
            rid = [int(x) for x in el.GetRuntimeId()]
        except Exception:
            rid = []
        entry = {
            "id": self._encode_id(hwnd, rid, ctype, name, path, auto_id),
            "type": ctype,
            "name": name,
            "automationId": auto_id,
            "runtimeId": rid,
            "rect": self._element_rect(el),
            "path": [int(x) for x in path],
        }
        value = self._element_value(el, ctype_id)
        if value is not None:
            entry["value"] = value
        return entry

    def _build_tree(self, root, hwnd, depth, limit):
        count = [0]
        truncated = [False]

        def visit(el, path, level):
            if level > depth:
                return []
            children = el.FindAll(cuwin.TREE_CHILDREN, self.true_cond)
            nodes = []
            for index in range(children.Length):
                if count[0] >= limit:
                    truncated[0] = True
                    break
                child = children.GetElement(index)
                child_path = path + (index,)
                count[0] += 1
                info = self._describe(child, hwnd, child_path)
                info["children"] = visit(child, child_path, level + 1)
                nodes.append(info)
            return nodes

        nodes = visit(root, (), 1)
        return nodes, truncated[0], count[0]

    def _tree(self, params):
        win = self._resolve_window(params.get("window"))
        depth = params.get("depth", 5)
        limit = params.get("limit", 150)
        if isinstance(depth, bool) or not isinstance(depth, int) or depth < 1:
            raise DeviceError("tree depth must be a positive integer", -32602)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise DeviceError("tree limit must be a positive integer", -32602)
        root = self.uia.ElementFromHandle(win["hwnd"])
        nodes, truncated, count = self._build_tree(root, win["hwnd"], depth, limit)
        return {
            "window": win,
            "nodes": nodes,
            "truncated": truncated,
            "count": count,
        }

    def _flat_map(self, hwnd, depth=6, limit=400):
        try:
            root = self.uia.ElementFromHandle(hwnd)
        except Exception:
            return None
        found = {}

        def visit(el, path, level):
            if level > depth or len(found) >= limit:
                return
            try:
                children = el.FindAll(cuwin.TREE_CHILDREN, self.true_cond)
            except Exception:
                return
            for index in range(children.Length):
                if len(found) >= limit:
                    break
                child = children.GetElement(index)
                child_path = path + (index,)
                try:
                    entry = self._describe(child, hwnd, child_path)
                except DeviceError:
                    continue
                found.setdefault(child_path, entry)
                visit(child, child_path, level + 1)

        visit(root, (), 1)
        return found

    def _candidates(self, hwnd, sig):
        try:
            root = self.uia.ElementFromHandle(hwnd)
        except Exception:
            return []
        matches = []
        visits = [0]

        def score(entry):
            points = 0
            if sig["n"] and entry["name"] == sig["n"]:
                points += 4
            if sig.get("a") and entry["automationId"] == sig["a"]:
                points += 2
            return -points

        def visit(el, path, level):
            if level > 8 or visits[0] >= CANDIDATE_MAX_VISITS:
                return
            try:
                children = el.FindAll(cuwin.TREE_CHILDREN, self.true_cond)
            except Exception:
                return
            for index in range(children.Length):
                if (
                    visits[0] >= CANDIDATE_MAX_VISITS
                    or len(matches) >= CANDIDATE_LIMIT * 4
                ):
                    return
                child = children.GetElement(index)
                child_path = path + (index,)
                visits[0] += 1
                try:
                    ctype = cuwin.CONTROL_TYPES.get(
                        int(child.CurrentControlType), "Unknown"
                    )
                    name = child.CurrentName or ""
                except Exception:
                    continue
                if ctype == sig["c"] and (not sig["n"] or name == sig["n"]):
                    matches.append(self._describe(child, hwnd, child_path))
                visit(child, child_path, level + 1)

        visit(root, (), 1)
        matches.sort(key=score)
        return matches[:CANDIDATE_LIMIT]

    def _stale(self, win, sig, current, reason, fact):
        candidates = self._candidates(win["hwnd"], sig) if current is not False else []
        raise DeviceError(
            fact,
            ERR_STALE_ID,
            data={
                "name": "STALE_ID",
                "reason": reason,
                "fact": fact,
                "target": _public_signature(sig),
                "current": current,
                "candidates": candidates,
            },
        )

    def _resolve_element(self, id_value):
        sig = self._decode_id(id_value)
        if sig["e"] != self.epoch:
            raise DeviceError(
                "device daemon epoch changed; reselect the window and read tree() again",
                ERR_STALE_ID,
                data={
                    "name": "STALE_ID",
                    "reason": "epoch_changed",
                    "fact": "element id belongs to an earlier device daemon epoch",
                    "target": _public_signature(sig),
                    "current": None,
                    "candidates": [],
                },
            )
        win = None
        for row in cuwin.list_windows():
            if row["hwnd"] == sig["w"]:
                win = row
                break
        if win is None:
            raise DeviceError(
                "the window for this element id is no longer on this desktop",
                ERR_WINDOW_NOT_FOUND,
                data={
                    "name": "WINDOW_CHANGED",
                    "fact": f"window hwnd {sig['w']} is gone; target window is no longer open",
                    "target": _public_signature(sig),
                    "current": None,
                    "candidates": [],
                },
            )
        root = self.uia.ElementFromHandle(win["hwnd"])
        el = root
        walked = []
        broken = False
        for depth, index in enumerate(sig["p"], start=1):
            try:
                children = el.FindAll(cuwin.TREE_CHILDREN, self.true_cond)
            except Exception:
                broken = True
                break
            if index < 0 or index >= children.Length:
                broken = True
                break
            try:
                el = children.GetElement(index)
            except Exception:
                broken = True
                break
            walked.append(index)

        current = None
        mismatch = broken
        reason = "path_missing"
        if not broken:
            try:
                now_rid = [int(x) for x in el.GetRuntimeId()]
                now_ctype = cuwin.CONTROL_TYPES.get(
                    int(el.CurrentControlType), "Unknown"
                )
                now_name = el.CurrentName or ""
            except Exception:
                mismatch = True
                reason = "element_unavailable"
            else:
                current = self._describe(el, win["hwnd"], walked)
                if now_rid != [int(x) for x in sig["r"]]:
                    mismatch = True
                    reason = "runtime_id_changed"
                elif now_ctype != sig["c"] or now_name != sig["n"]:
                    mismatch = True
                    reason = "type_or_name_changed"
        if mismatch:
            now_desc = (
                f"{current['type']} {current['name']!r} at path {walked}"
                if current is not None
                else f"no element at original path (walked {len(walked)} of {len(sig['p'])} steps)"
            )
            fact = (
                f"element id no longer matches ({reason}): target was "
                f"{sig['c']} {sig['n']!r} at path {sig['p']}; position now holds {now_desc}; "
                "candidates listed, none chosen"
            )
            self._stale(win, sig, current, reason, fact)
        return el, sig, win

    def _diff(self, before, after):
        added, removed, changed = [], [], []
        if before is None or after is None:
            return {
                "counts": {"added": 0, "removed": 0, "changed": 0},
                "added": [],
                "removed": [],
                "changed": [],
            }
        before_keys = set(before)
        after_keys = set(after)
        for key in before_keys - after_keys:
            removed.append(before[key])
        for key in after_keys - before_keys:
            added.append(after[key])
        for key in before_keys & after_keys:
            b, a = before[key], after[key]
            fields = [
                field
                for field in ("type", "name", "value", "rect", "runtimeId")
                if b.get(field) != a.get(field)
            ]
            if fields:
                changed.append({"before": b, "after": a, "fields": fields})
        counts = {"added": len(added), "removed": len(removed), "changed": len(changed)}
        result = {
            "counts": counts,
            "added": added[:DIFF_RETURN_LIMIT],
            "removed": removed[:DIFF_RETURN_LIMIT],
            "changed": changed[:DIFF_RETURN_LIMIT],
        }
        if any(counts[k] > DIFF_RETURN_LIMIT for k in counts):
            result["truncated"] = True
        return result

    def _verified(self, hwnd, before, extra=None, foreground_changed=False):
        after = self._flat_map(hwnd)
        if after is None:
            return {
                "changed": True,
                "windowClosed": True,
                "dispatched": True,
                "window": {"hwnd": hwnd},
                **(extra or {}),
            }
        diff = self._diff(before, after)
        changed = (
            bool(
                diff["counts"]["added"]
                or diff["counts"]["removed"]
                or diff["counts"]["changed"]
            )
            or foreground_changed
        )
        answer = {
            "changed": changed,
            "diff": diff,
            "dispatched": True,
            **(extra or {}),
        }
        if not changed:
            answer["hint"] = (
                "action dispatched but the accessibility tree showed no change; "
                "confirm with shot() or tree() before assuming the effect happened"
            )
        return answer

    def _focus_win(self, win):
        hwnd = int(win["hwnd"])
        user32 = cuwin.user32
        before_fg = int(user32.GetForegroundWindow())
        if not cuwin.force_foreground(hwnd):
            raise DeviceError(
                f"could not bring window {hwnd} {win['title']!r} to the foreground",
                ERR_FOREGROUND_REQUIRED,
                data={
                    "name": "FOREGROUND_REQUIRED",
                    "fact": f"SetForegroundWindow did not move focus to hwnd {hwnd} ({win['title']!r})",
                    "window": win,
                    "foreground": int(user32.GetForegroundWindow()),
                },
            )
        return before_fg != hwnd

    def _invoke(self, params):
        element_id = params.get("id")
        el, sig, win = self._resolve_element(element_id)
        ptr = el.GetCurrentPattern(self.mod.UIA_InvokePatternId)
        if not ptr:
            current = self._describe(el, win["hwnd"], sig["p"])
            raise DeviceError(
                f"{current['type']} {current['name']!r} does not support InvokePattern",
                ERR_PATTERN_UNSUPPORTED,
                data={
                    "name": "PATTERN_UNSUPPORTED",
                    "pattern": "Invoke",
                    "fact": f"element {current['type']} {current['name']!r} has no InvokePattern; invoke is never replaced by a silent click",
                    "current": current,
                },
            )
        before = self._flat_map(win["hwnd"])
        ptr.QueryInterface(self.mod.IUIAutomationInvokePattern).Invoke()
        return self._verified(
            win["hwnd"],
            before,
            {"id": element_id, "invoked": {"type": sig["c"], "name": sig["n"]}},
        )

    def _set_value(self, params):
        element_id = params.get("id")
        text = params.get("text")
        if not isinstance(text, str):
            raise DeviceError("setValue text must be a string", -32602)
        el, sig, win = self._resolve_element(element_id)
        ptr = el.GetCurrentPattern(self.mod.UIA_ValuePatternId)
        if not ptr:
            current = self._describe(el, win["hwnd"], sig["p"])
            raise DeviceError(
                f"{current['type']} {current['name']!r} does not support ValuePattern",
                ERR_PATTERN_UNSUPPORTED,
                data={
                    "name": "PATTERN_UNSUPPORTED",
                    "pattern": "Value",
                    "fact": f"element {current['type']} {current['name']!r} has no ValuePattern; setValue is never replaced by keystrokes",
                    "current": current,
                },
            )
        before = self._flat_map(win["hwnd"])
        vp = ptr.QueryInterface(self.mod.IUIAutomationValuePattern)
        try:
            vp.SetValue(text)
            actual = vp.CurrentValue
        except Exception as error:
            raise DeviceError(
                f"ValuePattern.SetValue failed on {sig['c']} {sig['n']!r}: {error}",
                ERR_PATTERN_UNSUPPORTED,
                data={
                    "name": "SET_VALUE_FAILED",
                    "fact": str(error),
                    "target": _public_signature(sig),
                },
            ) from error
        return self._verified(
            win["hwnd"],
            before,
            {
                "id": element_id,
                "value": actual,
                "verifiedValue": actual == text,
            },
        )

    def _click(self, params):
        element_id = params.get("id")
        coordinate_space = params.get("coordinateSpace", "screenshot-pixels")
        if element_id is not None:
            if coordinate_space not in ("screen", "screenshot-pixels"):
                raise DeviceError("unknown coordinateSpace", -32602)
            el, sig, win = self._resolve_element(element_id)
            before = self._flat_map(win["hwnd"])
            self._focus_win(win)
            try:
                box = el.CurrentBoundingRectangle
            except Exception as error:
                raise DeviceError(
                    "element became unavailable before click",
                    ERR_STALE_ID,
                    data={"name": "STALE_ID", "fact": str(error)},
                ) from error
            left, top, width, height = (
                int(box.left),
                int(box.top),
                int(box.right - box.left),
                int(box.bottom - box.top),
            )
            if width <= 0 or height <= 0:
                raise DeviceError(
                    f"element {sig['c']} {sig['n']!r} has no visible rectangle to click",
                    ERR_WINDOW_OBSCURED,
                    data={
                        "name": "WINDOW_OBSCURED",
                        "fact": "element bounding rectangle is empty",
                        "rect": [left, top, width, height],
                    },
                )
            x, y = left + width // 2, top + height // 2
            cuwin.click(
                x,
                y,
                double=bool(params.get("double", False)),
                right=bool(params.get("right", False)),
            )
            return self._verified(
                win["hwnd"],
                before,
                {
                    "id": element_id,
                    "clicked": {"x": x, "y": y},
                    "screen": {"x": x, "y": y},
                    "coordinateSpace": "screen",
                    "window": win["hwnd"],
                },
            )

        x, y = params.get("x"), params.get("y")
        for label, value in (("x", x), ("y", y)):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                raise DeviceError(f"click {label} must be a finite number", -32602)
        if coordinate_space not in ("screen", "screenshot-pixels"):
            raise DeviceError(
                f"coordinateSpace must be 'screenshot-pixels' or 'screen', got {coordinate_space!r}",
                -32602,
            )
        if coordinate_space == "screenshot-pixels":
            win = self._resolve_window(params.get("window"))
            last = self.last_shots.get(win["hwnd"])
            if last is None:
                raise DeviceError(
                    f"screenshot-pixels click on window {win['hwnd']} needs shot() of that window first",
                    ERR_SCREENSHOT_REQUIRED,
                    data={
                        "name": "SCREENSHOT_REQUIRED",
                        "fact": f"no screenshot recorded yet for hwnd {win['hwnd']}; call shot(window=...) first to establish screenshot-pixels",
                        "window": win,
                    },
                )
            src = last["src"]
            scale = last["scale"]
            sx, sy = round(src[0] + x / scale), round(src[1] + y / scale)
        else:
            win = (
                self._resolve_window(params["window"])
                if params.get("window") is not None
                else None
            )
            sx, sy = int(round(x)), int(round(y))
        before = self._flat_map(win["hwnd"]) if win is not None else None
        foreground_changed = False
        if win is not None and (
            params.get("window") is not None or coordinate_space == "screenshot-pixels"
        ):
            foreground_changed = self._focus_win(win)
        cuwin.click(
            sx,
            sy,
            double=bool(params.get("double", False)),
            right=bool(params.get("right", False)),
        )
        if win is None:
            return {
                "changed": None,
                "dispatched": True,
                "clicked": {"x": sx, "y": sy},
                "coordinateSpace": "screen",
                "requested": {"x": x, "y": y, "coordinateSpace": coordinate_space},
            }
        return self._verified(
            win["hwnd"],
            before,
            {
                "clicked": {"x": sx, "y": sy},
                "requested": {"x": x, "y": y, "coordinateSpace": coordinate_space},
                "coordinateSpace": "screen",
                "window": win["hwnd"],
            },
            foreground_changed=foreground_changed,
        )

    def _type_text(self, params):
        text = params.get("text")
        if not isinstance(text, str):
            raise DeviceError("type_text text must be a string", -32602)
        win = self._resolve_window(params.get("window"))
        before = self._flat_map(win["hwnd"])
        foreground_changed = self._focus_win(win)
        sent = cuwin.type_text(text)
        expected = len(text) * 2
        if sent != expected:
            raise DeviceError(
                f"SendInput dropped keyboard events (delivered {sent} of {expected})",
                ERR_INPUT_DROPPED,
                data={
                    "name": "INPUT_DROPPED",
                    "sent": sent,
                    "expected": expected,
                    "window": win["hwnd"],
                },
            )
        return self._verified(
            win["hwnd"],
            before,
            {"chars": len(text), "sent": sent, "window": win["hwnd"]},
            foreground_changed=foreground_changed,
        )

    def _key(self, params):
        combo = params.get("combo")
        if not isinstance(combo, str) or not combo.strip():
            raise DeviceError(
                "key combo must be a non-empty string such as 'ctrl+l'", -32602
            )
        parts = [KEY_ALIASES.get(p, p) for p in combo.lower().split("+") if p]
        normalized = "+".join(parts)
        win = self._resolve_window(params.get("window"))
        before = self._flat_map(win["hwnd"])
        foreground_changed = self._focus_win(win)
        try:
            sent = cuwin.send_keys(normalized)
        except ValueError as error:
            raise DeviceError(str(error), -32602) from error
        expected = len(parts) * 2
        if sent != expected:
            raise DeviceError(
                f"SendInput dropped key events (delivered {sent} of {expected})",
                ERR_INPUT_DROPPED,
                data={
                    "name": "INPUT_DROPPED",
                    "sent": sent,
                    "expected": expected,
                    "window": win["hwnd"],
                },
            )
        return self._verified(
            win["hwnd"],
            before,
            {"combo": normalized, "sent": sent, "window": win["hwnd"]},
            foreground_changed=foreground_changed,
        )

    def _focus(self, params):
        if params.get("window") is None:
            raise DeviceError("focus requires window", -32602)
        win = self._resolve_window(params.get("window"))
        before = self._flat_map(win["hwnd"])
        foreground_changed = self._focus_win(win)
        now_fg = int(cuwin.user32.GetForegroundWindow())
        return self._verified(
            win["hwnd"],
            before,
            {
                "focused": now_fg == win["hwnd"],
                "foreground": now_fg,
                "window": win["hwnd"],
            },
            foreground_changed=foreground_changed,
        )

    def _shot(self, params):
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
            if any(c.isspace() for c in path) is False and ")" not in path
            else None
        )
        return {
            **last,
            "path": path,
            "imageRef": safe_ref,
        }

    def _doctor(self):
        user32 = cuwin.user32
        size = ctypes.sizeof(cuwin.INPUT)
        want = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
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
                "ok": self._input_facts()["hook_installed"],
                "detail": self._input_facts(),
            },
        ]
        return {
            "ok": all(c["ok"] for c in checks),
            "checks": checks,
            "policy": self._policy_view(),
            "daemonPid": os.getpid(),
        }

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
        self.sampler.stop()
