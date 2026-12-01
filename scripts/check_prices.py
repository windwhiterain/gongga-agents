#!/usr/bin/env python3
"""Fail when a serving omits its price.

# Invariant

A serving without a price is an error, not a silent fallback: the server reads
`price.input / price.cache_read` to fold cache hits into cost, and a missing
table makes it guess. Every `[[serving]]` in providers.toml must therefore carry
`[serving.price]` with `input`, `output` and `cache_read` as numbers.

Unit and currency are the roster's own business: the server never converts or
assumes them, it only uses the ratio. A model that costs nothing locally writes
`0.0` for all three rather than omitting the table.

Usage: python scripts/check_prices.py [path/to/providers.toml]
Exit 0 when every serving is priced, 1 with one line per missing/invalid row.
"""

import sys
import tomllib
from pathlib import Path

REQUIRED = ("input", "output", "cache_read")


def main() -> int:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent / "providers.toml"
    try:
        with path.open("rb") as handle:
            catalog = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as error:
        print(f"FAIL {path}: {error}")
        return 1

    errors = []
    servings = catalog.get("serving") or []
    for serving in servings:
        route = serving.get("route", "?")
        model = serving.get("model", "?")
        label = f"{route}/{model}"
        price = serving.get("price")
        if not isinstance(price, dict):
            errors.append(f"{label}: no [serving.price]")
            continue
        for field in REQUIRED:
            value = price.get(field)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                errors.append(f"{label}: price.{field} is not a number ({value!r})")

    if errors:
        print(f"FAIL {path}: {len(errors)} price error(s) in {len(servings)} serving(s)")
        for line in errors:
            print(f"  {line}")
        return 1

    print(f"PASS {path}: all {len(servings)} servings priced")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
