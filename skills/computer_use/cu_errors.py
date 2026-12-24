"""Named error table and numeric wire codes for the desktop device daemon."""

from gongga_device.errors import DeviceError

ERR_CODES = {
    "STALE_SNAPSHOT": -32042,
    "FOREGROUND_REQUIRED": -32045,
    "WINDOW_OBSCURED": -32046,
    "WINDOW_CHANGED": -32049,
    "SCREENSHOT_REQUIRED": -32047,
    "SESSION_LOCKED": -32050,
    "USER_ACTIVE": -32041,
    "PASTE_NOT_CONSUMED": -32051,
    # Additional non-table codes kept from earlier increments.
    "POLICY_REFUSED": -32041,
    "PATTERN_UNSUPPORTED": -32043,
    "WINDOW_NOT_FOUND": -32044,
    "INPUT_DROPPED": -32048,
    "CLIPBOARD_FAILED": -32052,
    "SET_VALUE_FAILED": -32043,
}

ERROR_NAMES = [
    "STALE_SNAPSHOT",
    "FOREGROUND_REQUIRED",
    "WINDOW_OBSCURED",
    "WINDOW_CHANGED",
    "SCREENSHOT_REQUIRED",
    "SESSION_LOCKED",
    "USER_ACTIVE",
    "PASTE_NOT_CONSUMED",
]


def named_error(name, fact, extra=None, code=None):
    data = dict(extra or {})
    data["name"] = name
    data["fact"] = fact
    return DeviceError(
        f"{name}: {fact}", code or ERR_CODES.get(name, -32000), data=data
    )
