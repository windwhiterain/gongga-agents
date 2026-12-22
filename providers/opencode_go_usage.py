#!/usr/bin/env -S uv run --no-project python
"""`opencode-go` remaining allowance: the Go subscription usage endpoint.

`GET https://opencode.ai/zen/go/v1/usage` with the Go key as a Bearer token and
an explicit User-Agent -- the gateway's Cloudflare blocks the default urllib
identity with error 1010 (the same reason opencode_go.py sets one).

The response carries `usage.rolling`, `usage.weekly`, `usage.monthly`, each with
`status`, `percent` (the share ALREADY SPENT, not the share left), and `resetsAt`.
This script inverts `percent` into the remaining share, and names the windows
`rolling` / `weekly` / `monthly` so the server's `window_of()` files them under
five_hour / week / month -- otherwise the row would be blank in the TUI.

A non-ok status or a missing window is a failed reading, never a full one.
"""

import os
import sys

import contract

PROVIDER = "opencode-go"
BASE_URL = "https://opencode.ai"
PATH = "/zen/go/v1/usage"
ENV_NAME = "OPENCODE_API_KEY"
USER_AGENT = "gongga-harness/quota"

# The server's window_of() recognises these spellings.
WINDOWS = ("rolling", "weekly", "monthly")


def parse(payload):
    """Read the three allowance windows, inverting the spent share."""
    usage = contract.field(payload, "usage")
    if not contract.is_object(usage):
        raise contract.BalanceError("the response carries no usage object")
    windows = []
    for name in WINDOWS:
        entry = contract.field(usage, name)
        if not contract.is_object(entry):
            raise contract.BalanceError(f"the response carries no {name} window")
        status = contract.js_string(contract.raw(entry, "status"))
        if status and status != "ok":
            raise contract.BalanceError(f"the {name} window is {status}")
        spent = contract.js_number(contract.raw(entry, "percent"))
        if not contract.is_finite(spent):
            raise contract.BalanceError(f"the {name} window states no percent")
        remaining = round(max(0.0, min(100.0, 100.0 - spent)), 4)
        reset = contract.raw(entry, "resetsAt")
        # iso_from_ms takes a millisecond number; this endpoint already states
        # an ISO string, so pass it through rather than calling int() on it.
        reset_at = reset if isinstance(reset, str) else (
            contract.iso_from_ms(reset) if contract.is_finite(reset) else None
        )
        windows.append({
            "name": name,
            "remaining": remaining,
            "capacity": 100,
            "reset_at": reset_at,
        })
    worst = min(windows, key=lambda window: window["remaining"])
    reading = {
        "remaining": worst["remaining"],
        "windows": [
            contract.window_of(window["name"], window["remaining"], window["capacity"], window["reset_at"])
            for window in windows
        ],
        "detail": ", ".join(
            f"{window['name']} {contract.num_text(window['remaining'])}%"
            + (f" (resets {window['reset_at']})" if window["reset_at"] else "")
            for window in windows
        ),
    }
    if worst["reset_at"] is not None:
        reading["resetsAt"] = worst["reset_at"]
    return reading


def read_balance(options, fetch=None):
    """Query the Go usage endpoint and return the reading."""
    try:
        payload = contract.get_json_retrying(
            f"{options.base_url}{PATH}", options.key, options.timeout_ms,
            headers={"user-agent": USER_AGENT},
            fetch=fetch,
        )
        return {"reading": parse(payload), "payload": payload}
    except contract.BalanceError as error:
        refused = contract.refused_reading(error)
        if refused is not None:
            return {"reading": refused}
        raise


def main():
    options = contract.read_options(
        sys.argv[1:], os.environ, ENV_NAME, BASE_URL, PROVIDER,
        script_name=os.path.basename(__file__))
    if options is None:
        return
    result = read_balance(options, fetch=contract.direct_transport)
    contract.emit_reading(result["reading"], raw=options.raw, payload=result.get("payload"))


if __name__ == "__main__":
    sys.exit(contract.run(main))
