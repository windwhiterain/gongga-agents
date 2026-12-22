#!/usr/bin/env -S uv run --no-project python
"""`stepfun-plan` Step Plan credit: the subscription usage endpoint.

`GET https://api.stepfun.com/step_plan/v1/usage` with the plan key as a Bearer
token. The response carries `plan` (family, subscription expiry) and
`quota.credit_buckets[]`; each bucket states `total` and `remaining` as decimal
strings (8e9 credits on this machine's Pro plan) plus `used_percent` and an
expiry. The reading derives the share from `remaining / total` rather than
inverting the rounded `used_percent`, and takes the tightest bucket.

The endpoint is not in the public api-reference; 2026-12-01 this machine's
plan key answered it with the Token-Pro monthly bucket and no rolling windows.
The pay-as-you-go route's `/v1/accounts` reads cash balance, a separate pot --
this script reads only the subscription allowance.

Non-2xx, a `quota.allowed = false`, or a bucket with no positive total is a
failed reading, never a zero-balance one.
"""

import os
import sys

import contract

PROVIDER = "stepfun-plan"
BASE_URL = "https://api.stepfun.com"
ENV_NAME = "STEP_API_KEY"
PATH = "/step_plan/v1/usage"


def buckets_of(payload):
    """The plan's credit buckets with their capacity, share left and expiry."""
    quota = contract.field(payload, "quota")
    if not contract.is_object(quota):
        raise contract.BalanceError("the response carries no quota object")
    if contract.raw(quota, "allowed") is False:
        reason = contract.js_string(contract.raw(quota, "reason")) or "not allowed"
        raise contract.BalanceError(f"the plan is not allowed to call: {reason}")
    buckets = contract.as_list(quota, "credit_buckets")
    if not buckets:
        raise contract.BalanceError("the response carries no credit buckets")
    reported = []
    for entry in buckets:
        total = contract.js_number(contract.raw(entry, "total"))
        remaining = contract.js_number(contract.raw(entry, "remaining"))
        if not (contract.is_finite(total) and total > 0) or not contract.is_finite(remaining):
            continue
        # The server files a reading only when the window name contains month,
        # week, 5h/hour/current/... -- `subscription` maps to none and the row
        # goes blank in the TUI. This bucket is the monthly plan allowance.
        kind = "monthly"
        expiry = contract.raw(entry, "expires_at_ms")
        reset_at = contract.iso_from_ms(expiry) if contract.is_finite(expiry) else None
        reported.append({
            "name": kind,
            "total": total,
            "remaining": remaining,
            "reset_at": reset_at,
        })
    if not reported:
        raise contract.BalanceError("no bucket carries a positive total and a remaining amount")
    return quota, reported


def parse(payload):
    """Read the least remaining share across the plan's credit buckets."""
    quota, buckets = buckets_of(payload)
    windows = []
    for bucket in buckets:
        percent = max(0.0, min(100.0, bucket["remaining"] / bucket["total"] * 100))
        windows.append({
            "name": bucket["name"],
            "remaining": round(percent, 4),
            "capacity": 100,
            "reset_at": bucket["reset_at"],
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
            + (f" (expires {window['reset_at']})" if window["reset_at"] else "")
            for window in windows
        ),
    }
    plan = contract.field(payload, "plan")
    name = contract.js_string(contract.field(plan, "name")) if contract.is_object(plan) else None
    if name:
        reading["detail"] = f"{name} plan, {reading['detail']}"
    if worst["reset_at"] is not None:
        reading["resetsAt"] = worst["reset_at"]
    return reading


def read_balance(options, fetch=None):
    """Query the Step Plan usage endpoint and return the reading."""
    try:
        payload = contract.get_json_retrying(
            f"{options.base_url}{PATH}", options.key, options.timeout_ms,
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
