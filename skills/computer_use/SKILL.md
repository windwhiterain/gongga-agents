---
name: computer_use
description: Drive the Windows desktop through an independent desktop:main UIA device daemon — durable element ids, UIA invoke/setValue (level 4), lease-protected input, machine policy gates, window screenshots, and event subscriptions. Use when a task needs native GUI state or input that a CLI or API cannot do. Windows UIA daemon verified; macOS/Linux keep their local backends for module functions only.
---

# computer_use

Prefer a CLI, API, or config file whenever one can do the job. Use this skill when only the GUI can.
For web pages, prefer the `browser` skill (DOM snapshot/refs/text) over clicking desktop pixels.

On Windows, the desktop is owned by an **independent system daemon** (`device = "desktop:main"`,
adapter `skills.computer_use.adapter:DesktopAdapter`), not by your session or PTC kernel.
The daemon holds the UIA client, the low-level input hooks, the write lease, and the single
input writer. Sessions and harnesses are clients. Registry and addressable screenshots live
under `%LOCALAPPDATA%/gongga/devices/<sha256(desktop:main)>/` (outside any repo or home).
Screenshots never go into temp directories and `close()` never touches desktop windows.

## PTC object facade (preferred on Windows)

```python
import computer_use as cu

d = cu.start()                          # attach or spawn the desktop:main daemon -> Desktop
w = d.window("cu-scratch")              # by hwnd or unique title fragment (ambiguous -> Refused with candidates)

nodes = w.tree()                        # nested nodes: id, type, name, automationId, runtimeId, rect, value?
edit = next(n for n in nodes if n["type"] == "Edit")

w.set_value(edit["id"], "hello")        # level 4 ValuePattern.SetValue; sets w.changed, w.changes, w.last
assert w.last["verifiedValue"]          # ValuePattern read-back equals requested text

button = next(n for n in nodes if n["name"] == "Save")
w.invoke(button["id"])                  # level 4 InvokePattern.Invoke (never silently falls back to mouse click)

shot_path = w.shot()                    # PNG path; w.last_shot has coordinateSpace="screenshot-pixels"
w.click(node_id)                        # click center of element (system mouse, level 1)
w.click(120, 40)                        # x,y in pixels of the LATEST w.shot() of this window (screenshot-pixels)
w.type_text("abc")                      # Unicode SendInput (level 1); w.key("ctrl+s") (level 1)
w.focus()                               # foreground focus (level 2)

d.release_lease()                       # optional; lease is also released on disconnect
d.disconnect()                          # close ONLY this client connection; daemon keeps running
d.close()                               # close daemon (waits for exact pid exit); desktop windows stay open
```

`start` returns a `Desktop` object, which is not JSON. Use it in PTC (`run_code`); command calls
(`run_skill` with a `schema.json` function name) work for the module-level functions below.

### Returns and errors

- Write methods on `Window` (`invoke`, `set_value`/`setValue`, `click`, `type_text`, `key`, `focus`)
  return `self` and set `w.changed`, `w.changes` (the tree diff), and `w.last` (full result dict).
  Reads (`tree`, `shot`) do not overwrite `changed`/`changes`.
- **Act + verify**: every write returns `dispatched: true`, `changed` (bool), and `diff`
  (`{"counts": {...}, "added": [...], "removed": [...], "changed": [{"before", "after", "fields"}]}`).
  `changed: false` carries a `hint`: the action was dispatched, but the accessibility tree had not
  changed when read back (an app can process a click on its message loop after the call returns).
  Confirm with a fresh `w.tree()` or `w.shot()` before assuming an effect.
- Refusals raise `computer_use.Refused` with `.code` and `.data` (the daemon's structured facts):
  - `code == -32030`: lease required. Another client holds the write lease; `data["holder"]` names
    it (`owner_client_id`, `owner_label`, `metadata`, `acquired_at`). Reads stay free.
  - `code == -32041` (`name == "POLICY_REFUSED"`): machine policy or input-activity gate refused.
    `data["fact"]` is the refusing fact (for example, `"user keyboard/mouse input 3734 ms ago; level 1
    requires 1000000000 ms idle"` or `"machine policy allows only levels [4]; level 1 refused"`).
  - `code == -32042` (`name == "STALE_ID"`): the durable id no longer matches. **No element was acted
    on.** `data["current"]` is what sits at the old path now (with its own fresh id), and
    `data["candidates"]` lists matching controls now in the window (fresh ids). Pick explicitly.
  - Window gone: `code == -32044` (`WINDOW_NOT_FOUND` / `WINDOW_CHANGED`) with `data["candidates"]`
    listing current top-level windows. Ambiguous title fragments also refuse with candidates.
  - `PATTERN_UNSUPPORTED` (`-32043`): `invoke` found no InvokePattern or `setValue` found no
    ValuePattern. Never replaced silently by click or keystrokes — choose `click(id)` or type explicitly.

## Durable element ids

An id (`el1_<base64url-json>`) carries its signature, not a session lookup row:

```json
{"e": 1798098013182, "w": 30937420, "r": [42, 15995636], "c": "Edit", "n": "", "a": "field1", "p": [0]}
```

- `e` = daemon epoch (`start` timestamp ms), `w` = top-level window `hwnd`, `r` = UIA `GetRuntimeId`,
  `c` = control type name, `n` = UIA `CurrentName`, `a` = `AutomationId`, `p` = child-index path from
  that window's root (recursive `FindAll(Children)` order, matching `tree` paths).
- Ids are **validated lazily on use**: the daemon walks `p` from the window root and checks runtime
  id, control type, and name. Mismatch returns `STALE_ID` with `current` + `candidates` — a tree
  re-read never invalidates other ids wholesale. Ids from an older daemon epoch refuse explicitly.
- `w.tree()` returns nodes carrying these ids; pass a node dict directly to `w.click(node)` or
  `node["id"]` to `w.invoke(id)` / `w.set_value(id, text)`. `Desktop.invoke`/`Desktop.set_value`
  also work directly from an id without a `Window` object.

## Lease, disruption levels, and machine policy

One client connection holds the desktop write lease at a time; it is visible to every client of
every harness (`attach` result `lease`, `hello`, lease events). Facade writes auto-acquire the
lease if needed. You can also call `d.acquire_lease(metadata)` / `d.release_lease()` explicitly.

Four levels keep the trained dsh numbers (least disruptive first):

| Level | Meaning | Methods in this increment |
|---|---|---|
| 4 | No interruption: no focus change, no system mouse/keyboard | `invoke`, `setValue` |
| 3 | Background window restore without taking focus | (not exposed yet) |
| 2 | Foreground focus (takes focus from current window) | `focus` (`click(id)` also focuses its window first) |
| 1 | System mouse or keyboard input | `click` (system mouse), `type_text`, `key` |

The daemon samples physical user activity with `WH_KEYBOARD_LL`/`WH_MOUSE_LL` hooks and only
records ticks of **non-injected** events, so its own `SendInput`/`mouse_event` never masquerades as
user activity (`user_idle_ms` vs `system_idle_ms` from `GetLastInputInfo` in `snapshot`/`attach`).

Machine policy file: `%LOCALAPPDATA%/gongga/desktop-policy.json`, or the file named by environment
variable `GONGGA_DESKTOP_POLICY`. The daemon re-reads it on each write. Shape:

```json
{
  "allowed_levels": [1, 2, 3, 4],
  "level_idle_ms": {"1": 3000, "2": 2000, "3": 1000, "4": 0}
}
```

Defaults when the file is absent: all four levels allowed, with level 1 requiring 3000 ms user idle,
level 2 2000 ms, level 3 1000 ms, level 4 0 ms. A present but invalid JSON/shape **fails closed**
(all gated writes refused with `POLICY_REFUSED`, `reason: "invalid_policy"`), never silently loosened.
Policy facts never come from client claims.

## Events and subscriptions

The daemon subscribes to UIA window opened/closed events and UIA focus changed events and broadcasts:

- `"window_opened"` -> `data.window` (top-level window fact: hwnd, pid, title, rect). Derived from
  reconciling top-level windows so duplicate per-descendant UIA notifications never flood you.
- `"window_closed"` -> `data.window` (the last known window fact for the closed hwnd).
- `"focus_changed"` -> `data.window` (top-level window of the focused element when known),
  `data.foreground` (Win32 foreground window at emit time), and `data.element` (`nativeHwnd`,
  `topLevelHwnd`, `name`, `type`).

In PTC: `d.subscribe(["window_opened", "window_closed", "focus_changed"])` then `d.next_event()`.
From another process or harness: `python -m gongga_device.cli subscribe --device desktop:main window_opened window_closed focus_changed`
(or `AsyncDeviceClient.subscribe`). `"*"` subscribes to all daemon events including `lease` and
`shutdown`.

## Module-level functions (superset; command-call schema)

On Windows these talk to the daemon through a cached default `Desktop` connection. On macOS and
Linux they keep delegating to the local `cu` backend (`cu.py` CLI is unchanged).

| Function | Result |
|---|---|
| `doctor()` | dict `{"ok", "checks", "policy", "daemonPid"}` (starts daemon on Windows if not running) |
| `status()` | registry facts + retained daemon state + lease; never spawns a daemon |
| `windows()` | list of window dicts (`hwnd`, `id` string, `pid`, `title`, `x`, `y`, `w`, `h`, `foreground`) |
| `shot(window=None, scale=1.0, out_path=None)` | PNG path string; daemon result also carries `coordinateSpace: "screenshot-pixels"`, `src`, `imageRef` |
| `tree(window=None, depth=5, limit=150)` | nested node list with durable `id`s |
| `click(x=None, y=None, ..., id=None, coordinate_space="screen")` | result dict; module default is legacy screen pixels, pass `coordinate_space="screenshot-pixels"` for shot pixels |
| `invoke(id)` / `set_value(id, text)` | level 4 result dict (`setValue` alias also present) |
| `type_text(text, window=None)` / `key(combo, window=None)` / `focus(window)` | result dicts |
| `close()` / `stop()` | terminate the daemon (waits for exact process exit); returns `{"state": "stopped", "closedPid": ...}` |

`window` accepts an `hwnd` int/numeric string, or a unique case-insensitive title fragment.
`key` supports `ctrl` (also `control`), `shift`, `alt`, `win`, `f1`–`f24`, `enter` (also `return`),
`tab`, `esc` (also `escape`), `space`, `backspace`, `delete`, `up/down/left/right`, `home/end`,
`pageup/pagedown`, `insert`, `printscreen`, `capslock`, or a single character, joined with `+`.
`cuwin.py` backend code is still Windows-verified; `cumac.py`/`culinux.py` remain non-Windows local
backends only (macOS untested; Linux X11 tested historically, Wayland cannot receive injected input
or foreign trees by design).

## Coordinates and screenshots

- `cuwin.py` calls `SetProcessDPIAware()` so UIA rectangles, Win32 rects, and screen pixels agree.
- `shot` captures **one window** (default: foreground window; `window="screen"` captures the whole
  screen) and returns/stores `coordinateSpace: "screenshot-pixels"`. Its mapping is `src`
  (`[origin_x, origin_y, src_w, src_h]`) and `scale`: `screen = origin + image_point / scale`.
- In `Window.click(x, y)` / `Desktop.click(x, y)` (`coordinate_space="screenshot-pixels"`), the daemon
  applies that mapping for you from the latest `shot` of that window. Calling it before any `shot`
  of that window refuses with `SCREENSHOT_REQUIRED` rather than guessing an origin.

## Security boundaries — this is the user's real desktop, not a sandbox

- **Type only into a window you opened for the task.** Open your own temporary window or scratch
  file; never type into or modify a document the user is editing.
- **Close what you opened**, not the user's windows. `Desktop.close()` closes the daemon only, so
  close your own test windows yourself too (leave no stray windows behind).
- Confirm destructive actions (delete, overwrite-save, install) from a screenshot of the button
  before acting. `dispatched: true` is not proof an action completed.
- **Screenshots capture secrets too** (API keys, passwords, private messages). They are uploaded
  and stored in the conversation once attached and cannot be recalled. Narrow with `window`, avoid
  full-screen shots, and do not screenshot a window displaying a secret just to read it.
- Screenshots are referenced with `@image(<absolute path>)` — parentheses required, no spaces and no
  `)` in the path. Daemon default shot paths satisfy both and include `"imageRef"` ready to use.
  Printing `@image(...)` is not proof you saw the image; if the model has no image modality it is skipped.
- **A virtual desktop is not isolation.** Multiple virtual desktops in one login session share the
  same input queue, foreground state, and input hooks; switching to one changes what is on the user's
  screen. Real isolation requires no window, or a separate login session/machine.
- `type_text`/`key`/`click` verify `GetForegroundWindow()` really moved when targeting a window and
  refuse if focus did not move, so keystrokes never silently land in whatever the user is looking at.

## Known UIA/backend pitfalls (do not reintroduce)

| Pitfall | Cause | What this code does |
|---|---|---|
| `RootElement.FindAll` hangs ~210 s from Python COM | UIA core waits on a non-answering top-level provider; .NET's managed wrapper hides it | Top-level windows always via `EnumWindows` (`list_windows`); UIA queries only `ElementFromHandle(hwnd)` and recursive `FindAll(Children)` |
| `IUIAutomationTreeWalker` `GetFirstChild` `AttributeError` | comtypes generates it as an untyped pointer | Never use walker; recursive `FindAll(2, true_cond)` |
| `SendInput` returns full count but nothing types | PowerShell struct field copy bug / x64 union offset wrong | ctypes `INPUT` with anonymous union (`sizeof` 40 on x64, checked in `doctor`) |
| Daemon `comtypes` missing under PTC venv | PTC/uv Python venv lacks comtypes while daemon spawns with caller `sys.executable` | `cuwin._ensure_comtypes` locates an installed pure-Python comtypes on the machine (same Windows machine); fails explicitly if none exists |
| UIA window-open/close callbacks arrive duplicated or before HWND teardown | `WindowClosed` fires per descendant and `TreeScope_Subtree` includes children | UIA events only trigger coalesced top-level window reconciliation; broadcasts are exact window-set diffs |
| Hook callbacks crash on 64-bit `LPARAM` | ctypes defaults to 32-bit `c_int` without `argtypes` | `CallNextHookEx`, `PostMessageW`, `SetWindowsHookExW` all declare `argtypes`/`restype` explicitly |
| DWM ghost windows (`Windows 输入体验`, other virtual desktops) | UWP cloaked windows appear in `EnumWindows` | `list_windows` filters `DWMWA_CLOAKED` and invisible/untitled windows |
