"""Every platform at once: one answer each, one verdict, one line in the log.

# The verdict

A platform that says `CLAIMED`, `ALREADY`, `PENDING` or `INACTIVE` has answered: the daily
work either happened or there was nothing to do, and the exit code stays 0. `NO_AUTH`,
`NO_SESSION`, `NETWORK` and `ERROR` mean the run did not find out, so the verdict is a
failure -- and a scheduled task that fails is visible in the task's own last result, which
is the only place a silent run can be noticed.

# The log

Each run appends one JSON line to `~/.agents/signin-log.jsonl`: what each platform said and
when. The file lives outside any repository, because `~/.agents` is not one, and it is
written even when a platform fails, so the reason survives the task's exit code.
"""

import json
import os
import sys
import time

import minimax
import trae
import workbuddy

PLATFORMS = {"trae": trae, "minimax": minimax, "workbuddy": workbuddy}
ANSWERED = ("CLAIMED", "ALREADY", "PENDING", "INACTIVE", "LAUNCHED")
LOG_RELATIVE = os.path.join(".agents", "signin-log.jsonl")


def selected(platform):
    """The modules a call names: `all`, one name, or several separated by commas."""
    if platform in (None, "", "all"):
        return dict(PLATFORMS)
    chosen = {}
    for name in str(platform).replace(" ", "").split(","):
        if name not in PLATFORMS:
            raise ValueError(f"unknown platform {name!r}: choose all or {', '.join(PLATFORMS)}")
        chosen[name] = PLATFORMS[name]
    return chosen


def run(claim_today, platform="all"):
    """Ask each chosen platform, answering `(verdict, outcomes)` with one entry each."""
    outcomes = {}
    for name, module in selected(platform).items():
        try:
            _code, outcome = (module.claim() if claim_today else module.status())
        except Exception as error:  # a platform's own failure must not hide the others
            outcome = {"result": "ERROR", "report": f"{type(error).__name__}: {error}"}
        outcomes[name] = outcome
    verdict = 0 if all(outcome.get("result") in ANSWERED for outcome in outcomes.values()) else 1
    return verdict, outcomes


def lines_of(outcomes):
    """One line per platform, in the order they were asked."""
    return [f"{name}: {outcome.get('result')} -- {outcome.get('report')}"
            for name, outcome in outcomes.items()]


def log_path():
    return os.path.join(os.path.expanduser("~"), LOG_RELATIVE)


def record(outcomes, verdict):
    """Append this run to the log, and say where it went."""
    entry = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "verdict": verdict,
             "platforms": outcomes}
    path = log_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return path


def main(arguments):
    """The command line the scheduled task runs: `run.py [claim|status] [platforms]`."""
    claim_today = not (len(arguments) > 0 and arguments[0] == "status")
    platform = arguments[1] if len(arguments) > 1 else "all"
    verdict, outcomes = run(claim_today, platform)
    path = record(outcomes, verdict)
    for line in lines_of(outcomes):
        print(line)
    print(f"logged to {path}")
    return verdict


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
