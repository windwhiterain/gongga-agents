"""Durable UIA element signatures, lazy validation, and tree/path diffing for the desktop daemon."""

import base64
import json

from gongga_device.errors import DeviceError

from . import cuwin
from .cu_errors import ERR_CODES, named_error

ID_PREFIX = "el1_"
CANDIDATE_LIMIT = 12
CANDIDATE_MAX_VISITS = 500
CANDIDATE_SEARCH_DEPTH = 8


def public_signature(sig):
    return {
        "hwnd": sig["w"],
        "runtimeId": sig["r"],
        "type": sig["c"],
        "name": sig["n"],
        "automationId": sig.get("a", ""),
        "path": sig["p"],
    }


class ElementRegistry:
    """Decodes signed element ids and validates them lazily against live UIA state."""

    def __init__(self):
        self.uia = None
        self.mod = None
        self.true_cond = None
        self.epoch = 0

    def bind(self, uia, mod, true_cond, epoch):
        self.uia = uia
        self.mod = mod
        self.true_cond = true_cond
        self.epoch = epoch

    def clear(self):
        self.uia = None
        self.mod = None
        self.true_cond = None

    def _require_uia(self):
        # Invariant: bind() runs in adapter start() before any element query; a query
        # without it is a protocol violation, never a silent empty answer.
        if self.uia is None:
            raise DeviceError(
                "the element registry is not bound to a UIA client", -32002
            )
        return self.uia

    def _require_mod(self):
        if self.mod is None:
            raise DeviceError(
                "the element registry is not bound to the UIA typelib", -32002
            )
        return self.mod

    def encode_id(self, hwnd, runtime_id, ctype_name, name, path, automation_id=""):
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

    def decode_id(self, value):
        if not isinstance(value, str) or not value.startswith(ID_PREFIX):
            raise DeviceError(
                f"expected a durable element id starting with {ID_PREFIX!r}", -32602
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
        mod = self._require_mod()
        try:
            ptr = el.GetCurrentPattern(mod.UIA_ValuePatternId)
            if not ptr:
                return None
            vp = ptr.QueryInterface(mod.IUIAutomationValuePattern)
            if el.CurrentIsPassword:
                return None
            value = vp.CurrentValue
            return value if isinstance(value, str) else None
        except Exception:
            return None

    def describe(self, el, hwnd, path):
        try:
            ctype_id = int(el.CurrentControlType)
        except Exception as error:
            raise DeviceError(
                f"UIA element is no longer available: {error}",
                ERR_CODES["STALE_SNAPSHOT"],
                data={
                    "name": "STALE_SNAPSHOT",
                    "fact": f"UIA element became unavailable: {error}",
                },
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
            "id": self.encode_id(hwnd, rid, ctype, name, path, auto_id),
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

    def build_tree(self, root, hwnd, depth, limit):
        """Walk with one pass; return (nodes, truncated, count, flat_by_path)."""
        count = [0]
        truncated = [False]
        flat = {}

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
                info = self.describe(child, hwnd, child_path)
                flat[child_path] = info
                info["children"] = visit(child, child_path, level + 1)
                nodes.append(info)
            return nodes

        nodes = visit(root, (), 1)
        for entry in flat.values():
            entry.pop("children", None)
        return nodes, truncated[0], count[0], flat

    def flat_map(self, hwnd, depth=6, limit=400):
        uia = self._require_uia()
        try:
            root = uia.ElementFromHandle(hwnd)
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
                    entry = self.describe(child, hwnd, child_path)
                except DeviceError:
                    continue
                found[child_path] = entry
                visit(child, child_path, level + 1)

        visit(root, (), 1)
        return found

    def _candidates(self, hwnd, sig):
        uia = self._require_uia()
        try:
            root = uia.ElementFromHandle(hwnd)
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
            if level > CANDIDATE_SEARCH_DEPTH or visits[0] >= CANDIDATE_MAX_VISITS:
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
                    matches.append(self.describe(child, hwnd, child_path))
                visit(child, child_path, level + 1)

        visit(root, (), 1)
        matches.sort(key=score)
        return matches[:CANDIDATE_LIMIT]

    def resolve_element(self, id_value):
        sig = self.decode_id(id_value)
        if sig["e"] != self.epoch:
            raise named_error(
                "STALE_SNAPSHOT",
                "element id belongs to an earlier device daemon epoch; reselect window and read tree()",
                {
                    "reason": "epoch_changed",
                    "previousName": "STALE_ID",
                    "target": public_signature(sig),
                    "current": None,
                    "candidates": [],
                },
            )
        win = None
        windows_now = cuwin.list_windows()
        for row in windows_now:
            if row["hwnd"] == sig["w"]:
                win = row
                break
        if win is None:
            raise named_error(
                "WINDOW_CHANGED",
                f"window hwnd {sig['w']} for this element id is no longer open on this desktop",
                {
                    "reason": "window_gone",
                    "target": public_signature(sig),
                    "current": None,
                    "candidates": windows_now,
                },
            )
        root = self._require_uia().ElementFromHandle(win["hwnd"])
        el = root
        walked = []
        broken = False
        for index in sig["p"]:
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
                current = self.describe(el, win["hwnd"], walked)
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
            raise named_error(
                "STALE_SNAPSHOT",
                fact,
                {
                    "reason": reason,
                    "previousName": "STALE_ID",
                    "target": public_signature(sig),
                    "current": current,
                    "candidates": self._candidates(win["hwnd"], sig),
                },
            )
        return el, sig, win


def diff_maps(before, after, return_limit=50):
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
        "added": added[:return_limit],
        "removed": removed[:return_limit],
        "changed": changed[:return_limit],
    }
    if any(counts[k] > return_limit for k in counts):
        result["truncated"] = True
    return result
