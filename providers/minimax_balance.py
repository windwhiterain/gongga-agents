#!/usr/bin/env -S uv run --no-project python
"""`minimax-cn` pay-as-you-go balance from MiniMax's account endpoint.

`GET https://api.minimax.cn/account/query_balance` reports the cash, voucher,
credit and owed amounts for the API key. The Token Plan window endpoint can
answer with a percentage even for this key, so it must not be the first reading
for the pay-as-you-go route: a plan window is not spendable cash.

The available amount is the route's `cny-left` value. A negative available
amount is a real zero-balance reading, not a failed request; the detail keeps
the owed amount visible.
"""

import os
import sys

import contract

PROVIDER = "minimax-cn"
BASE_URL = "https://api.minimax.cn"
ENV_NAME = "MINIMAX_CN_API_KEY"
PATH = "/account/query_balance"


def parse(payload):
    """Read the spendable CNY amount and the account's balance breakdown."""
    base = contract.field(payload, "base_resp")
    status = contract.js_number(contract.field(base, "status_code"))
    if status != 0:
        said = contract.field(base, "status_msg")
        raise contract.BalanceError(
            f"account error {contract.num_text(status)}: "
            f"{said if said is not None else 'unknown'}"
        )

    available = contract.js_number(contract.field(payload, "available_amount"))
    if not contract.is_finite(available):
        raise contract.BalanceError("the account states no available_amount")

    parts = []
    for label, key in (
        ("available", "available_amount"),
        ("cash", "cash_balance"),
        ("voucher", "voucher_balance"),
        ("credit", "credit_balance"),
        ("owed", "owed_amount"),
    ):
        value = contract.js_number(contract.field(payload, key))
        if contract.is_finite(value):
            parts.append(f"{label} {contract.num_text(value)}")

    return {
        "remaining": max(0.0, available),
        "detail": ", ".join(parts),
    }


def read_balance(options, fetch=None):
    """Query the account endpoint and return the reading."""
    payload = contract.get_json_retrying(
        f"{options.base_url}{PATH}", options.key, options.timeout_ms,
        fetch=fetch,
    )
    return {"reading": parse(payload), "payload": payload}


def main():
    options = contract.read_options(
        sys.argv[1:], os.environ, ENV_NAME, BASE_URL, PROVIDER,
        script_name=os.path.basename(__file__),
    )
    if options is None:
        return
    result = read_balance(options, fetch=contract.direct_transport)
    contract.emit_reading(result["reading"], raw=options.raw, payload=result.get("payload"))


if __name__ == "__main__":
    sys.exit(contract.run(main))
