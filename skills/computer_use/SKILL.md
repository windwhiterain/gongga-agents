---
name: computer_use
description: Drive the Windows desktop through the desktop:main UIA device daemon — background-first PostMessage/UIA input that never steals focus, explicit use_system_input level 1 fallback, durable element ids, lease, machine policy, relative coordinates, paste with verification, and the cua error names. Use when a task needs native GUI state or input a CLI or API cannot do. Windows verified; macOS/Linux keep local backends for module functions only.
---

# computer_use

Prefer a CLI, API, or config file whenever one can do the job. Use this skill when only the GUI can.
For web pages, prefer the `browser` skill (DOM snapshot/refs/text) over clicking desktop pixels.

The Windows desktop is owned by an **independent system daemon** (device `desktop:main`,
adapter `skills.computer_use.adapter:DesktopAdapter`): one UIA client, the low-level input
hooks, the write lease, and the only input writer. Sessions and harnesses are clients.
Registry and screenshots live under `%LOCALAPPDATA%/gongga/devices/<sha256(desktop:main)>/`.
`close()` ends the daemon only and never touches desktop windows.

## Input is background-first; foreground is explicit

Every pointer/keyboard verb has two routes and the daemon picks one explicitly — **never a
silent fallback**:

| Route | Level | Mechanism | When |
|---|---|---|---|
| background (default) | 4 | PostMessage `WM_LBUTTONDOWN/UP`, `WM_KEYDOWN/UP`, `WM_CHAR`, `WM_MOUSEWHEEL`, background paste, UIA `ValuePattern` | default; `GetForegroundWindow` measured before/after and returned as `foregroundUnchanged` |
| system input | 1 | `force_foreground` + `SendInput`/`mouse_event` | only with `use_system_input=True`; policy-gated before any focus or input; `route: "system-input"` |
| focus | 2 | foreground focus | `focus(window)` only |
| show | 3 | `ShowWindow(SW_SHOWNOACTIVATE)` restore request | `show(window)`; measured `foregroundChanged` returned |

If a background route cannot run or fails (PostMessage refused, UWP keyboard, modifier chord,
point outside client area, paste not consumed), the call **raises `Refused`** naming the fact
(`FOREGROUND_REQUIRED`, `WINDOW_OBSCURED`, `PASTE_NOT_CONSUMED`, …) with a hint to pass
`use_system_input=True` — it never silently switches to foreground input.

### Honest Windows limits (measured; do not work around them silently)

- Stock WinForms buttons/forms **ignore posted `WM_LBUTTONDOWN/UP`** (they need physical
capture/queue state). Controls with their own `WndProc` or coordinate-reading controls
  receive them. For buttons prefer `invoke(id)`; if a background click returns `changed: false`
  with the PostMessage hint, use `invoke(id)` or pass `use_system_input=True` explicitly.
- PostMessage mouse does not support UI frameworks with `EnableMouseInPointer` enabled
  (UWP, WPF, WinUI); Chromium-based applications are known to work.
- PostMessage keyboard does not support UWP (AttachThreadInput unavailable).
- **Modifier chords (`ctrl+l`) are refused in the background** with `FOREGROUND_REQUIRED`:
  posted messages do not update keyboard-state snapshots, so a chord can insert the bare key
  instead. Use `use_system_input=True`, or `paste()`/`set_value` for text.
- Raw `WM_PASTE` to WinForms TextBox clears or drops text; the measured working background
  paste is `WM_CHAR` with `wParam=0x16` (the Ctrl+V control character). `paste()` picks by
  window class and **verifies** the text appears in UIA values, else raises
  `PASTE_NOT_CONSUMED` with the values it saw. Raw `WM_PASTE` is used for native
  `Edit`/`RichEdit` classes.
- `SW_SHOWNOACTIVATE` on a minimized window restores it on this build, and the window
  manager may or may not move foreground to it; `show()` returns the measured
  `foregroundChanged`, never a promise.
- System input limits: input may not be received when the user changes focus mid-operation;
  raw-input enabled games do not process SendInput.

`capabilities()` returns these notes (`backgroundInputNotes`, `systemInputNotes`,
`osVerifiedNotes`) plus method/level/error tables. `doctor()` reports the live session fact
(`OpenInputDesktop` name; `SESSION_LOCKED` errors name it when locked).

## PTC facade

```python
import computer_use as cu

d = cu.start()                          # attach or spawn desktop:main daemon -> Desktop
w = d.window("cu-scratch")              # by hwnd or unique title fragment

nodes = w.tree()                        # nested nodes with durable ids (el1_...)
edit = next(n for n in nodes if n["type"] == "Edit")
w.set_value(edit["id"], "hello")        # level 4; w.changed / w.changes / w.last updated
w.invoke(button_id)                     # level 4 InvokePattern (never becomes a click)

w.click(500, 500, relative=True)        # background PostMessage click, level 4
w.click(edit_id)                        # background click at element rect center
w.click(200, 200, relative=True, use_system_input=True)   # explicit level 1
w.key("z", id=edit_id)                  # background WM_KEYDOWN/UP to element hwnd
w.type_text("M")                        # WM_CHAR to the window's focus hwnd (level 4)
w.type_text("U", id=edit_id)            # UIA ValuePattern append (level 4)
w.paste("text", id=edit_id)             # clipboard + background paste, verified
w.drag(100, 200, 300, 200, relative=True)
w.scroll(delta_lines_y=-1, relative=True, x=100, y=200)
shot_path = w.shot()                    # PNG path; w.last_shot carries coordinateSpace etc.
w.click(120, 40)                        # x,y in pixels of the LATEST w.shot()
w.show()                                # level 3 restore request (facts returned)
w.show_diff()                           # tree diff since the last tree() for this window

d.release_lease()
d.disconnect()                          # close this client only; daemon keeps running
d.close()                               # terminate daemon (exact pid); windows stay open
```

`start` returns a `Desktop` object, which is not JSON. Use it in PTC (`run_code`); command calls
(`run_skill` with a `schema.json` function name) work for the module-level functions.

### Returns and errors

- Write methods on `Window` (`invoke`, `set_value`/`setValue`, `click`, `type_text`, `key`,
  `paste`, `drag`, `scroll`, `focus`, `show`) return `self` and set `w.changed`, `w.changes`
  (the tree diff), and `w.last` (the full result dict). Reads (`tree`, `shot`) do not
  overwrite them.
- **Act + verify**: every write returns `dispatched: true`, `changed` (bool), and `diff`
  (`{"counts": {...}, "added": [...], "removed": [...], "changed": [{"before", "after", "fields"}]}`).
  `changed: false` carries a `hint` naming the measured limitation (for example stock WinForms
  buttons ignoring posted mouse messages, or the app processing the click after the call
  returned). Confirm with a fresh `w.tree()` or `w.show_diff()` before assuming no effect.
- Refusals raise `computer_use.Refused` with `.name`, `.code`, and `.data` (the daemon's
  structured facts):
  - Lease: `code == -32030`, `data["holder"]` names the holder (`owner_client_id`,
    `owner_label`, `metadata`, `acquired_at`). Reads stay free.
  - `USER_ACTIVE` (`code == -32041`, `data["policyName"] == "POLICY_REFUSED"`): machine
    policy or the input-activity gate refused; `data["fact"]` is the refusing fact, e.g.
    `"user keyboard/mouse input 3422 ms ago; level 4 requires 1000000000 ms idle"`.
  - `STALE_SNAPSHOT` (`-32042`): the durable id no longer matches. **No element was acted
    on.** `data["current"]` is what sits at the old path now (with its own fresh id), and
    `data["candidates"]` lists matching controls in the window now. Pick explicitly.
  - `FOREGROUND_REQUIRED` (`-32045`): the background route refused or failed (PostMessage
    failure, UWP keyboard, unreliable modifier chord) and it was **not** replaced by
    foreground input; the `hint` says when to pass `use_system_input=True`.
  - `WINDOW_CHANGED` / `WINDOW_OBSCURED` / `SCREENSHOT_REQUIRED` / `SESSION_LOCKED` /
    `PASTE_NOT_CONSUMED` as named above; every refusal's `str(e)` starts with the name.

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
| 4 | No interruption: no focus change, no system mouse/keyboard | `invoke`, `setValue`, and background routes of `click` / `key` / `type_text` / `paste` / `drag` / `scroll` (default) |
| 3 | Background window restore without taking focus (requested) | `show` (`SW_SHOWNOACTIVATE`; measured `foregroundChanged` returned) |
| 2 | Foreground focus (takes focus from current window) | `focus` |
| 1 | System mouse or keyboard input | `click`/`type_text`/`key`/`paste`/`drag`/`scroll` with `use_system_input=True` (explicit) |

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
| `doctor()` | dict `{"ok", "checks", "session", "policy", "daemonPid"}` (starts daemon on Windows if not running) |
| `status()` | registry facts + retained daemon state + lease; never spawns a daemon |
| `capabilities()` | method/level/error tables, coordinate spaces, background and system input notes |
| `windows()` | list of window dicts (`hwnd`, `id` string, `pid`, `title`, `x`, `y`, `w`, `h`, `foreground`) |
| `shot(window=None, scale=1.0, out_path=None)` | PNG path string; daemon result also carries `coordinateSpace: "screenshot-pixels"`, `src`, `imageRef` |
| `tree(window=None, depth=5, limit=150)` | nested node list with durable `id`s and `snapshotId` |
| `show_diff(window=None)` | tree diff since the previous `tree()` read of that window |
| `click(x=None, y=None, ..., id=None, coordinate_space="screen", relative=False, use_system_input=False)` | result dict with `route`, `level`, `foregroundUnchanged`, `diff` |
| `invoke(id)` / `set_value(id, text)` | level 4 result dict (`setValue` alias also present) |
| `type_text(text, window=None, id=None, use_system_input=False)` | background WM_CHAR or UIA ValuePattern append by default |
| `key(combo=None, window=None, id=None, modifiers=None, use_system_input=False)` | background single keys; chords need `use_system_input=True` |
| `paste(text, window=None, id=None, use_system_input=False)` | clipboard + background paste, verified (`PASTE_NOT_CONSUMED` otherwise) |
| `drag(from_x, from_y, to_x, to_y, window=None, relative=False, use_system_input=False, hold_ms=None, steps=None)` | background drag sequence |
| `scroll(delta_lines_y=0, delta_lines_x=0, window=None, x=None, y=None, relative=False, use_system_input=False)` | `WM_MOUSEWHEEL`/`WM_MOUSEHWHEEL` posting |
| `show(window)` / `focus(window)` | level 3 / level 2 window operations |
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
- `relative=True` maps integer thousandths 0..999 of the window client width/height to a screen
  point (returned as `point.screen`); no screenshot is needed and ranges outside 0..999 are
  rejected with a parameter error. This is the dsh `relative` vocabulary kept verbatim.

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
- `type_text`/`key`/`click` on the **system-input route** verify `GetForegroundWindow()` really moved when
  targeting a window and refuse if focus did not move, so keystrokes never silently land in whatever
  the user is looking at. Background routes never change focus at all and report `foregroundUnchanged`.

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
| Background paste into WinForms TextBox clears text | raw `WM_PASTE` is not the WinForms paste path | `send_paste_message` picks `WM_CHAR 0x16` for WinForms EDIT classes, raw `WM_PASTE` for native Edit/RichEdit, and the daemon verifies consumption (`PASTE_NOT_CONSUMED`) |
| Posted modifier chords can insert the bare key | posted messages do not update keyboard-state snapshots | background key route refuses chords with `FOREGROUND_REQUIRED`; chords need `use_system_input=True` |
