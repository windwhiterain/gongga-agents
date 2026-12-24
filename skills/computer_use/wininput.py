"""Win32 message-level primitives for background input and explicit system input.

OS contracts (Windows):
- PostMessage queues a message to a specific HWND's thread queue; it does not update
  keyboard state snapshots, physical cursor position (GetMessagePos), or focus.
- WM_* button lParam carries CLIENT coordinates of the recipient HWND; WM_MOUSEWHEEL
  lParam carries SCREEN coordinates. The daemon must never mix the two frames.
- SendMessageTimeoutW is used only where a synchronous cross-process reply is
  required; its timeout guards against a hung target window, never waits for an effect.
"""

import ctypes
import struct
import time
from ctypes import wintypes as wt

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_MOUSEWHEEL = 0x020A
WM_MOUSEHWHEEL = 0x020E
WM_PASTE = 0x0303

CF_UNICODETEXT = 13
WHEEL_DELTA = 120
CWP_ALL_SKIP = 0x0001 | 0x0002 | 0x0004
SMTO_ABORTIFHUNG = 0x0002
SW_SHOWNOACTIVATE = 4
SW_MINIMIZE = 6
UOI_NAME = 2
DESKTOP_SWITCHDESKTOP = 0x0100

PASTE_SEND_TIMEOUT_MS = 3000
MOUSE_RECIPIENT_MAX_DEPTH = 32

MK_LBUTTON = 0x0001
MK_RBUTTON = 0x0002
MK_SHIFT = 0x0004
MK_CONTROL = 0x0008
MK_MBUTTON = 0x0010

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000

BUTTON_SPEC = {
    "left": (MK_LBUTTON, WM_LBUTTONDOWN, WM_LBUTTONUP),
    "right": (MK_RBUTTON, WM_RBUTTONDOWN, WM_RBUTTONUP),
    "middle": (MK_MBUTTON, WM_MBUTTONDOWN, WM_MBUTTONUP),
}

SYSTEM_MOUSE_FLAGS = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}

MODIFIER_VKS = {"ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B}
EXTENDED_VKS = {0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x24, 0x23, 0x21, 0x22}
NAMED_VKS = {
    "ctrl": 0x11,
    "control": 0x11,
    "shift": 0x10,
    "alt": 0x12,
    "win": 0x5B,
    "enter": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "backspace": 0x08,
    "delete": 0x2E,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "insert": 0x2D,
    "printscreen": 0x2C,
    "capslock": 0x14,
}
for _i in range(1, 25):
    NAMED_VKS[f"f{_i}"] = 0x6F + _i

BACKGROUND_INPUT_NOTES = (
    "Windows posts background keyboard and mouse input via PostMessage. Known limits:\n"
    "- Simulated keyboard does not support UWP applications because AttachThreadInput is unavailable.\n"
    "- Modifier and multi-key combinations can be unreliable because of PostMessage limits.\n"
    "- Simulated mouse does not support UI frameworks with EnableMouseInPointer enabled, "
    "including UWP, WPF, and WinUI; Chromium-based applications are known to work."
)

SYSTEM_INPUT_NOTES = (
    "With useSystemInput: true, Windows posts system input via SendInput/mouse_event. Known limits:\n"
    "- Input may not be received when the user changes focus mid-operation.\n"
    "- Raw-input enabled games do not process SendInput."
)

OS_VERIFIED_NOTES = [
    "Measured on this machine (Windows build 22631): stock WinForms Button/Form ignore posted "
    "WM_LBUTTONDOWN/UP without physical mouse queue capture/position state; custom WndProc controls "
    "and controls reading lParam receive them. Use invoke(id) or explicit useSystemInput: true when "
    "act+verify reports changed:false.",
    "Measured on this machine: raw WM_PASTE to WinForms TextBox clears or fails to insert text, while "
    "WM_CHAR with wParam=0x16 (the Ctrl+V control character) pastes clipboard text synchronously. "
    "The daemon selects the paste message by recipient window class and verifies value/tree change.",
    "Measured on this machine: ShowWindowAsync(SW_SHOWNOACTIVATE), SetWindowPlacement(SW_SHOWNOACTIVATE), "
    "and SC_RESTORE on a minimized window either do not restore it or also move foreground focus to it; "
    "level 3 show() reports the measured foregroundChanged fact.",
]


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("flags", wt.DWORD),
        ("hwndActive", wt.HWND),
        ("hwndFocus", wt.HWND),
        ("hwndCapture", wt.HWND),
        ("hwndMenuOwner", wt.HWND),
        ("hwndMoveSize", wt.HWND),
        ("hwndCaret", wt.HWND),
        ("rcCaret", wt.RECT),
    ]


def _configure_ctypes():
    user32.PostMessageW.argtypes = [
        wt.HWND,
        wt.UINT,
        ctypes.c_ulonglong,
        ctypes.c_longlong,
    ]
    user32.PostMessageW.restype = ctypes.c_int
    user32.SendMessageTimeoutW.argtypes = [
        wt.HWND,
        wt.UINT,
        ctypes.c_ulonglong,
        ctypes.c_longlong,
        wt.UINT,
        wt.UINT,
        ctypes.POINTER(ctypes.c_ulonglong),
    ]
    user32.SendMessageTimeoutW.restype = ctypes.c_long
    user32.ScreenToClient.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
    user32.ScreenToClient.restype = ctypes.c_int
    user32.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
    user32.ClientToScreen.restype = ctypes.c_int
    user32.ChildWindowFromPointEx.argtypes = [wt.HWND, wt.POINT, wt.UINT]
    user32.ChildWindowFromPointEx.restype = wt.HWND
    user32.IsWindow.argtypes = [wt.HWND]
    user32.IsWindow.restype = ctypes.c_int
    user32.IsIconic.argtypes = [wt.HWND]
    user32.IsIconic.restype = ctypes.c_int
    user32.IsChild.argtypes = [wt.HWND, wt.HWND]
    user32.IsChild.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.c_void_p]
    user32.GetWindowThreadProcessId.restype = wt.DWORD
    user32.GetGUIThreadInfo.argtypes = [wt.DWORD, ctypes.POINTER(GUITHREADINFO)]
    user32.GetGUIThreadInfo.restype = ctypes.c_int
    user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    user32.GetClientRect.restype = ctypes.c_int
    user32.MapVirtualKeyW.argtypes = [wt.UINT, wt.UINT]
    user32.MapVirtualKeyW.restype = wt.UINT
    user32.WindowFromPoint.argtypes = [wt.POINT]
    user32.WindowFromPoint.restype = wt.HWND
    user32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
    user32.GetAncestor.restype = wt.HWND
    user32.ShowWindowAsync.argtypes = [wt.HWND, ctypes.c_int]
    user32.ShowWindowAsync.restype = ctypes.c_int
    user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    user32.ShowWindow.restype = ctypes.c_int
    user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    user32.SetCursorPos.restype = ctypes.c_int
    user32.mouse_event.argtypes = [
        wt.DWORD,
        wt.DWORD,
        wt.DWORD,
        wt.DWORD,
        ctypes.c_ulonglong,
    ]
    user32.OpenInputDesktop.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    user32.OpenInputDesktop.restype = ctypes.c_void_p
    user32.CloseDesktop.argtypes = [ctypes.c_void_p]
    user32.CloseDesktop.restype = ctypes.c_int
    user32.GetUserObjectInformationW.argtypes = [
        ctypes.c_void_p,
        wt.DWORD,
        ctypes.c_void_p,
        wt.DWORD,
        ctypes.POINTER(wt.DWORD),
    ]
    user32.GetUserObjectInformationW.restype = ctypes.c_int
    user32.OpenClipboard.argtypes = [wt.HWND]
    user32.OpenClipboard.restype = ctypes.c_int
    user32.EmptyClipboard.restype = ctypes.c_int
    user32.CloseClipboard.restype = ctypes.c_int
    user32.SetClipboardData.argtypes = [wt.UINT, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = ctypes.c_int


_configure_ctypes()


def last_error():
    return int(kernel32.GetLastError())


def window_class(hwnd):
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(int(hwnd), buf, 256)
    return buf.value


def is_window(hwnd):
    return bool(hwnd) and bool(user32.IsWindow(int(hwnd)))


def client_rect_size(hwnd):
    rect = wt.RECT()
    if not user32.GetClientRect(int(hwnd), ctypes.byref(rect)):
        return 0, 0
    return int(rect.right - rect.left), int(rect.bottom - rect.top)


def screen_to_client(hwnd, sx, sy):
    point = wt.POINT(int(sx), int(sy))
    if not user32.ScreenToClient(int(hwnd), ctypes.byref(point)):
        return None
    return int(point.x), int(point.y)


def client_to_screen(hwnd, cx, cy):
    point = wt.POINT(int(cx), int(cy))
    if not user32.ClientToScreen(int(hwnd), ctypes.byref(point)):
        return None
    return int(point.x), int(point.y)


def relative_point(hwnd, rx, ry):
    """Map integer thousandths 0..999 onto window client rect -> (sx, sy, cx, cy)."""
    for value in (rx, ry):
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 0 <= value <= 999
        ):
            raise ValueError("relative x/y must be integers in 0..999 (thousandths)")
    width, height = client_rect_size(hwnd)
    cx = int(width * rx // 1000)
    cy = int(height * ry // 1000)
    screen = client_to_screen(hwnd, cx, cy)
    if screen is None:
        raise LookupError("ClientToScreen failed for target window")
    return screen[0], screen[1], cx, cy


def mouse_recipient(win_hwnd, sx, sy):
    """Resolve deepest visible enabled child HWND at screen point, or None outside client area."""
    parent = int(win_hwnd)
    for _ in range(MOUSE_RECIPIENT_MAX_DEPTH):
        local = screen_to_client(parent, sx, sy)
        if local is None:
            return None
        point = wt.POINT(local[0], local[1])
        child = user32.ChildWindowFromPointEx(parent, point, CWP_ALL_SKIP)
        if not child:
            return None
        child_int = int(child)
        if child_int == parent:
            return parent
        if child_int != int(win_hwnd) and not user32.IsChild(int(win_hwnd), child_int):
            return None
        parent = child_int
    return parent


def mouse_recipient_for_element(win_hwnd, element_hwnd, sx, sy):
    if element_hwnd and is_window(element_hwnd):
        return int(element_hwnd)
    return mouse_recipient(win_hwnd, sx, sy)


def focused_hwnd(win_hwnd):
    """Return target thread's focus HWND via GetGUIThreadInfo without changing focus."""
    tid = int(user32.GetWindowThreadProcessId(int(win_hwnd), None))
    if not tid:
        return int(win_hwnd)
    info = GUITHREADINFO()
    info.cbSize = ctypes.sizeof(GUITHREADINFO)
    if user32.GetGUIThreadInfo(tid, ctypes.byref(info)) and info.hwndFocus:
        return int(info.hwndFocus)
    return int(win_hwnd)


def is_uwp_window(win_hwnd):
    cls = window_class(win_hwnd)
    return "ApplicationFrameWindow" in cls or "CoreWindow" in cls


def pack_client_lparam(cx, cy):
    if not (-32768 <= cx <= 32767 and -32768 <= cy <= 32767):
        raise ValueError(f"client point {cx},{cy} outside WM message coordinate range")
    return ((int(cy) & 0xFFFF) << 16) | (int(cx) & 0xFFFF)


def pack_screen_lparam(sx, sy):
    return ((int(sy) & 0xFFFF) << 16) | (int(sx) & 0xFFFF)


def post_message(hwnd, message, wparam, lparam):
    return bool(
        user32.PostMessageW(int(hwnd), int(message), int(wparam), int(lparam))
    ), last_error()


def post_click(recipient, cx, cy, button="left", click_count=1, hold_ms=None):
    if button not in BUTTON_SPEC:
        raise ValueError(f"mouseButton must be left, right, or middle, got {button!r}")
    mk, down_msg, up_msg = BUTTON_SPEC[button]
    lparam = pack_client_lparam(cx, cy)
    total = 0
    posted = 0
    last_err = 0
    for _ in range(click_count):
        for message, wparam in ((down_msg, mk), (up_msg, 0)):
            total += 1
            ok, err = post_message(recipient, message, wparam, lparam)
            if ok:
                posted += 1
            last_err = err
        if hold_ms and hold_ms > 0:
            # Only the caller's explicit holdMs may sleep; posted order already preserves press/up order.
            time.sleep(hold_ms / 1000.0)
    return posted, total, last_err


def post_drag(recipient, points_client, steps, hold_ms=None):
    """Post press -> interpolated WM_MOUSEMOVE (MK_LBUTTON) -> release in queue order."""
    start = points_client[0]
    end = points_client[-1]
    sent, posted, last_err = 0, 0, 0

    def queue(message, wparam, point):
        nonlocal sent, posted, last_err
        sent += 1
        ok, err = post_message(
            recipient, message, wparam, pack_client_lparam(point[0], point[1])
        )
        if ok:
            posted += 1
        last_err = err

    queue(WM_LBUTTONDOWN, MK_LBUTTON, start)
    if hold_ms and hold_ms > 0:
        # Only the caller's explicit holdMs may sleep; the press stays pending in the
        # target queue while it runs, exactly as with a physical button hold.
        time.sleep(hold_ms / 1000.0)
    for index in range(1, steps):
        frac = index / steps
        cx = round(start[0] + (end[0] - start[0]) * frac)
        cy = round(start[1] + (end[1] - start[1]) * frac)
        queue(WM_MOUSEMOVE, MK_LBUTTON, (cx, cy))
    queue(WM_MOUSEMOVE, MK_LBUTTON, end)
    queue(WM_LBUTTONUP, 0, end)
    return posted, sent, last_err


def post_scroll(recipient, sx, sy, delta_lines_y, delta_lines_x=0):
    lparam = pack_screen_lparam(sx, sy)
    posted, sent, last_err = 0, 0, 0
    jobs = []
    if delta_lines_y:
        jobs.append((WM_MOUSEWHEEL, (int(delta_lines_y) * WHEEL_DELTA) & 0xFFFFFFFF))
    if delta_lines_x:
        jobs.append((WM_MOUSEHWHEEL, (int(delta_lines_x) * WHEEL_DELTA) & 0xFFFFFFFF))
    for message, high_word in jobs:
        wparam = high_word & 0xFFFF0000
        sent += 1
        ok, err = post_message(recipient, message, wparam, lparam)
        if ok:
            posted += 1
        last_err = err
    return posted, sent, last_err


def key_vk_for(name):
    lowered = str(name).strip().lower()
    if lowered in NAMED_VKS:
        vk = NAMED_VKS[lowered]
        return vk, vk in EXTENDED_VKS
    if len(lowered) == 1:
        char = lowered.upper()
        vk = ord(char)
        return vk, False
    raise ValueError(f"unknown key {name!r}")


def parse_key_spec(combo=None, key=None, modifiers=None):
    mod_names = []
    key_name = key
    if combo is not None:
        parts = [p for p in str(combo).split("+") if p]
        if not parts:
            raise ValueError("empty key combination")
        if key is None:
            key_name = parts[-1]
            mod_names = parts[:-1]
        else:
            mod_names = parts
    if modifiers is not None:
        if not isinstance(modifiers, list) or not all(
            isinstance(m, str) for m in modifiers
        ):
            raise ValueError("modifiers must be a list of strings")
        mod_names = list(mod_names) + list(modifiers)
    if key_name is None:
        raise ValueError("pressKey/key requires combo or key")
    mod_vks = []
    for m in mod_names:
        mk = str(m).strip().lower()
        if mk not in MODIFIER_VKS:
            raise ValueError(
                f"unknown modifier {m!r}; supported: ctrl, alt, shift, win"
            )
        vk = MODIFIER_VKS[mk]
        if vk not in mod_vks:
            mod_vks.append(vk)
    key_vk, extended = key_vk_for(key_name)
    if key_vk in (0x11, 0x10, 0x12, 0x5B):
        mod_vks = [vk for vk in mod_vks if vk != key_vk]
    return mod_vks, key_vk, extended


def post_key_combo(recipient, mod_vks, key_vk, extended=False, hold_ms=None):
    scan = int(user32.MapVirtualKeyW(int(key_vk), 0)) & 0xFF
    down_lp = 1 | (scan << 16)
    up_lp = down_lp | (1 << 30) | (1 << 31)
    if extended:
        down_lp |= 1 << 24
        up_lp |= 1 << 24
    # A "sleep" entry holds the key down for the caller's holdMs between the posted
    # down and up; it is skipped by the sender loop and never reaches PostMessage.
    jobs: list[tuple[int | str, int, int]] = [
        (WM_KEYDOWN, vk, 1 | ((int(user32.MapVirtualKeyW(int(vk), 0)) & 0xFF) << 16))
        for vk in mod_vks
    ]
    jobs.append((WM_KEYDOWN, key_vk, down_lp))
    if hold_ms and hold_ms > 0:
        jobs.append(("sleep", 0, hold_ms))
    jobs.append((WM_KEYUP, key_vk, up_lp))
    for vk in reversed(mod_vks):
        mod_scan = int(user32.MapVirtualKeyW(int(vk), 0)) & 0xFF
        jobs.append((WM_KEYUP, vk, 1 | (mod_scan << 16) | (1 << 30) | (1 << 31)))
    sent, posted, last_err = 0, 0, 0
    for message, wparam, lparam in jobs:
        if message == "sleep":
            time.sleep(lparam / 1000.0)
            continue
        sent += 1
        ok, err = post_message(recipient, message, wparam, lparam)
        if ok:
            posted += 1
        last_err = err
    return posted, sent, last_err


def post_char_units(recipient, text):
    encoded = text.encode("utf-16-le", errors="surrogatepass")
    units = [
        struct.unpack_from("<H", encoded, offset)[0]
        for offset in range(0, len(encoded), 2)
    ]
    posted, last_err = 0, 0
    for unit in units:
        ok, err = post_message(recipient, WM_CHAR, unit, 1)
        if ok:
            posted += 1
        last_err = err
    return posted, len(units), last_err


def send_paste_message(recipient, class_name):
    """Send clipboard paste to recipient; return (ok, route, last_error).

    Class contract (measured): WinForms EDIT window classes clear text on raw WM_PASTE
    but paste via WM_CHAR 0x16; native Edit/RichEdit window classes handle WM_PASTE.
    """
    upper_class = (class_name or "").upper()
    is_winforms_edit = "WINDOWSFORMS" in upper_class and "EDIT" in upper_class
    result = ctypes.c_ulonglong(0)
    if is_winforms_edit:
        ok = user32.SendMessageTimeoutW(
            int(recipient),
            WM_CHAR,
            0x16,
            1,
            SMTO_ABORTIFHUNG,
            PASTE_SEND_TIMEOUT_MS,
            ctypes.byref(result),
        )
        route = "clipboard-wm-char-0x16"
    else:
        ok = user32.SendMessageTimeoutW(
            int(recipient),
            WM_PASTE,
            0,
            0,
            SMTO_ABORTIFHUNG,
            PASTE_SEND_TIMEOUT_MS,
            ctypes.byref(result),
        )
        route = "clipboard-wm-paste"
    return bool(ok), route, last_error()


def set_clipboard_text(text):
    encoded = (text + "\0").encode("utf-16-le")
    if not user32.OpenClipboard(None):
        return False, last_error()
    handle = None
    try:
        if not user32.EmptyClipboard():
            return False, last_error()
        handle = kernel32.GlobalAlloc(0x0042, len(encoded))
        if not handle:
            return False, last_error()
        ptr = kernel32.GlobalLock(ctypes.c_void_p(handle))
        if not ptr:
            return False, last_error()
        ctypes.memmove(ptr, encoded, len(encoded))
        kernel32.GlobalUnlock(ctypes.c_void_p(handle))
        if not user32.SetClipboardData(CF_UNICODETEXT, ctypes.c_void_p(handle)):
            return False, last_error()
        handle = None  # Ownership transferred to the system clipboard on success.
        return True, 0
    finally:
        if handle:
            kernel32.GlobalFree(ctypes.c_void_p(handle))
        user32.CloseClipboard()


def window_from_point_root(sx, sy):
    hwnd = user32.WindowFromPoint(wt.POINT(int(sx), int(sy)))
    if not hwnd:
        return 0
    root = user32.GetAncestor(hwnd, 2)
    return int(root or hwnd)


def system_mouse_click(sx, sy, button="left", click_count=1, hold_ms=None):
    down_flag, up_flag = SYSTEM_MOUSE_FLAGS[button]
    user32.SetCursorPos(int(sx), int(sy))
    for _ in range(click_count):
        user32.mouse_event(down_flag, 0, 0, 0, 0)
        if hold_ms and hold_ms > 0:
            time.sleep(hold_ms / 1000.0)
        user32.mouse_event(up_flag, 0, 0, 0, 0)


def system_drag_screen(points_screen, steps, hold_ms=None):
    start = points_screen[0]
    end = points_screen[-1]
    user32.SetCursorPos(int(start[0]), int(start[1]))
    user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    if hold_ms and hold_ms > 0:
        time.sleep(hold_ms / 1000.0)
    for index in range(1, steps + 1):
        frac = index / steps
        x = round(start[0] + (end[0] - start[0]) * frac)
        y = round(start[1] + (end[1] - start[1]) * frac)
        user32.SetCursorPos(int(x), int(y))
        user32.mouse_event(MOUSEEVENTF_MOVE, 0, 0, 0, 0)
    user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)


def system_scroll_screen(sx, sy, delta_lines_y, delta_lines_x=0):
    user32.SetCursorPos(int(sx), int(sy))
    if delta_lines_y:
        user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, int(delta_lines_y) * WHEEL_DELTA, 0)
    if delta_lines_x:
        user32.mouse_event(
            MOUSEEVENTF_HWHEEL, 0, 0, int(delta_lines_x) * WHEEL_DELTA, 0
        )


def restore_window_no_activate(hwnd):
    return bool(user32.ShowWindow(int(hwnd), SW_SHOWNOACTIVATE))


def session_lock_fact():
    handle = user32.OpenInputDesktop(0, False, DESKTOP_SWITCHDESKTOP)
    if not handle:
        return {
            "locked": True,
            "desktopName": None,
            "fact": f"OpenInputDesktop failed (Win32 error {last_error()})",
        }
    try:
        buf = ctypes.create_unicode_buffer(256)
        needed = wt.DWORD(0)
        ok = user32.GetUserObjectInformationW(
            handle, UOI_NAME, buf, ctypes.sizeof(buf), ctypes.byref(needed)
        )
        name = buf.value if ok else None
        return {
            "locked": name != "Default",
            "desktopName": name,
            "fact": f"input desktop is {name!r}"
            + (
                ""
                if name == "Default"
                else "; desktop session is locked or on a secure desktop"
            ),
        }
    finally:
        user32.CloseDesktop(handle)
