"""Daily check-in for the AI desktop clients this machine is signed in to.

    doctor()                                   what each platform's credential looks like
    status(platform="all")                     today's state, claiming nothing
    claim(platform="all")                      claim today's credits, once
    install_task(at="09:00", random_minutes=45) mount the daily Windows Task Scheduler job
    ls_task()                                  whether that job exists, and its last result
    remove_task()                              take it away

The three platforms are Trae CN, MiniMax Code and WorkBuddy. None of them is given a
password and none of the credentials is copied: each function reads the session file the
desktop client itself wrote, and the answers are one JSON object with a `report` per
platform plus the lines a person reads.
"""

import json
import os
import shutil
import sys
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import trigger  # noqa: E402
import signin  # noqa: E402

#: The per-platform prose report is the text payload beside the structured fields.
RESULT_UNESCAPE = {
    "status": "/message/report",
    "claim": "/message/report",
    "install_task": "/message/report",
    "ls_task": "/message/report",
    "remove_task": "/message/report",
}

RUNNER = os.path.join(HERE, "run.py")
DEFAULT_START = "09:00"
DEFAULT_RANDOM_MINUTES = 45


def _answer(verdict, outcomes, extra=None):
    """The one shape every function answers with."""
    document = {"verdict": verdict, "platforms": outcomes,
                "report": "\n".join(signin.lines_of(outcomes))}
    if extra:
        document.update(extra)
    return json.dumps(document, ensure_ascii=False, indent=2)


def status(platform: str = "all"):
    """What each platform says about today, without claiming anything."""
    verdict, outcomes = signin.run(claim_today=False, platform=platform)
    return _answer(verdict, outcomes)


def claim(platform: str = "all"):
    """Claim today's credits on each platform that has them unclaimed."""
    verdict, outcomes = signin.run(claim_today=True, platform=platform)
    log = signin.record(outcomes, verdict)
    return _answer(verdict, outcomes, {"log": log})


def doctor():
    """Whether each platform's credential is readable here, and what the task says."""
    findings = {}
    for name, platform_module in signin.PLATFORMS.items():
        module: Any = platform_module
        try:
            if name == "trae":
                state = module.login_state()
                findings[name] = {"credential": "readable", "device_id": bool(module.device_id()),
                                  "expires": state.get("expiredAt")}
            elif name == "minimax":
                record = module.credential()
                findings[name] = {"credential": "readable", "path": record["path"],
                                  "expires_at_ms": record["expiresAtMs"],
                                  "renewable": bool(record.get("refreshToken"))}
            else:
                pipe = module.discovery_path()
                findings[name] = {"credential": "readable",
                                  "client": module.client_executable(),
                                  "client_running": module.running(),
                                  "pipe": pipe, "pipe_present": os.path.isfile(pipe)}
        except Exception as error:  # a credential that cannot be read is the finding
            findings[name] = {"credential": "unreadable", "reason": f"{type(error).__name__}: {error}"}
    code, job = trigger.inspect()
    findings["task"] = {"state": job.splitlines()[0] if job else "unknown",
                        "runner": RUNNER, "uv": shutil.which("uv")}
    readable = [name for name, finding in findings.items()
                if isinstance(finding, dict) and finding.get("credential") == "readable"]
    return json.dumps({"readable": readable, "findings": findings}, ensure_ascii=False, indent=2)


def _uv_runner():
    """The uv executable an unattended job should run."""
    found = shutil.which("uv")
    if not found:
        raise RuntimeError("the daily task needs uv on PATH")
    return found


def install_task(at: str = DEFAULT_START, random_minutes: int = DEFAULT_RANDOM_MINUTES):
    """Mount the daily job: a random start inside `random_minutes` after `at`."""
    uv = _uv_runner()
    arguments = ["run", "--no-project", "python", RUNNER]
    code, output = trigger.install(uv, arguments, at, random_minutes)
    verdict = 0 if code == 0 and "present" in output else 1
    return json.dumps({"verdict": verdict, "task": trigger.TASK_NAME,
                       "uv": uv, "arguments": arguments,
                       "at": at, "random_minutes": random_minutes,
                       "report": output}, ensure_ascii=False, indent=2)


def ls_task():
    """Whether the daily job exists, and what its last run answered."""
    code, output = trigger.inspect()
    return json.dumps({"verdict": 0 if code == 0 else 1, "report": output},
                      ensure_ascii=False, indent=2)


def remove_task():
    """Remove the daily job."""
    code, output = trigger.remove()
    return json.dumps({"verdict": 0 if code == 0 else 1, "report": output},
                      ensure_ascii=False, indent=2)
