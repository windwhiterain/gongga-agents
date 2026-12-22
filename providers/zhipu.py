#!/usr/bin/env -S uv run --no-project python
"""`zhipu` GLM Coding Plan allowance: the monitor endpoint's credit windows.

`GET https://open.bigmodel.cn/api/monitor/usage/quota/limit`, with the plan key
in `Authorization` as a bare token (no `Bearer`). The response carries one
`CREDIT_LIMIT` row per window; `usage` is the window's capacity, `remaining`
what is left, and `percentage` what is already spent, so the reading derives
the share from `remaining / usage` instead of inverting the rounded
`percentage`. The tightest window is `remaining`, matching the harness rule
that a route is scored by the worst window it reports.

The endpoint is not in the public api-reference; the official GLM coding
plugins (https://github.com/zai-org/zai-coding-plugins) query it, and
2026-11-29 this machine's domestic Lite key answered it with both windows.
A console session is not needed. The international site uses the same path on
`https://api.z.ai` with an international key; `--base-url` selects it.
"""

import os
import sys

import contract

PROVIDER = "zhipu"
BASE_URL = "https://open.bigmodel.cn"
ENV_NAME = "ZHIPUAI_API_KEY"

# (unit, number) is the endpoint's own window label. The values come from the
# 2026-11-29 response, whose `percentage` is the spent share.
WINDOW_NAMES = {(3, 5): "five-hour", (6, 1): "weekly"}


def windows_of(payload):
    """The credit windows, in the endpoint's own order, with their reset time."""
    data = contract.field(payload, "data")
    if not contract.is_object(data):
        raise contract.BalanceError("the response carries no data object")
    limits = contract.as_list(data, "limits")
    if not limits:
        raise contract.BalanceError("the response carries no limits")
    reported = []
    for entry in limits:
        kind = contract.field(entry, "type")
        usage = contract.js_number(contract.raw(entry, "usage"))
        remaining = contract.js_number(contract.raw(entry, "remaining"))
        if not (contract.is_finite(usage) and usage > 0) or not contract.is_finite(remaining):
            continue
        unit = contract.raw(entry, "unit")
        number = contract.raw(entry, "number")
        name = WINDOW_NAMES.get((unit, number))
        if name is None:
            name = contract.js_string(kind) if kind else f"limit-{len(reported) + 1}"
        reset = contract.raw(entry, "nextResetTime")
        reset_at = contract.iso_from_ms(reset) if contract.is_finite(reset) else None
        reported.append({"name": name, "usage": usage, "remaining": remaining, "reset_at": reset_at})
    if not reported:
        raise contract.BalanceError("no limit carries a positive usage and a remaining amount")
    return data, reported


def parse(payload):
    """Read the least remaining share across the plan's windows."""
    data, entries = windows_of(payload)
    windows = []
    for entry in entries:
        percent = max(0.0, min(100.0, entry["remaining"] / entry["usage"] * 100))
        windows.append({
            "name": entry["name"],
            "remaining": round(percent, 4),
            "capacity": 100,
            "reset_at": entry["reset_at"],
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
    level = contract.field(data, "level")
    if level:
        reading["detail"] = f"{contract.js_string(level)} plan, {reading['detail']}"
    if worst["reset_at"] is not None:
        reading["resetsAt"] = worst["reset_at"]
    return reading


def read_balance(options, fetch=None):
    """Query the monitor endpoint and return the reading.

    A bare `Authorization` value is the header the endpoint's own client sends;
    the contract's default `Bearer` is overridden here so the key is not sent
    in a shape the provider never documented.
    """
    try:
        payload = contract.get_json_retrying(
            f"{options.base_url}/api/monitor/usage/quota/limit",
            options.key,
            options.timeout_ms,
            headers={"authorization": options.key},
            fetch=fetch,
        )
        if payload.get("success") is False or contract.js_number(contract.raw(payload, "code")) not in (0, 200):
            raise contract.BalanceError(
                f"the provider refused the query: {contract.field(payload, 'msg')}")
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
