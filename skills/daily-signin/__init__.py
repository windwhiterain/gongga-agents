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

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import trigger  # noqa: E402
import signin  # noqa: E402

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
    for name, module in signin.PLATFORMS.items():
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
                document = module.session()
                findings[name] = {"credential": "readable", "path": module.auth_file(),
                                  "token": "plain" if isinstance(
                                      (document.get("auth") or {}).get("accessToken"), str)
                                  else "encrypted envelope",
                                  "endpoint": module.endpoint_of(document),
                                  "client": module.client_executable(),
                                  "client_running": module.running()}
        except Exception as error:  # a credential that cannot be read is the finding
            findings[name] = {"credential": "unreadable", "reason": f"{type(error).__name__}: {error}"}
    code, job = trigger.inspect()
    findings["task"] = {"state": job.splitlines()[0] if job else "unknown",
                        "runner": RUNNER, "python": sys.executable}
    readable = [name for name, finding in findings.items()
                if isinstance(finding, dict) and finding.get("credential") == "readable"]
    return json.dumps({"readable": readable, "findings": findings}, ensure_ascii=False, indent=2)


def _stable_interpreter():
    """The interpreter an unattended job should run, with no console window.

    # Invariant

    The base interpreter, not this process's own: a harness runs its skills inside a venv
    under `~/.gongga/ship`, and that directory is replaced whenever the harness changes
    hands. `sys.base_prefix` is the installation the venv was built on -- the machine's own
    Python -- which is what stays put. `pythonw.exe` beside it is the same interpreter with
    no console attached, which is what a job started by the scheduler should use.
    """
    for candidate in (os.path.join(sys.base_prefix, "pythonw.exe"), sys.executable):
        if "WindowsApps" in candidate:
            continue
        if os.path.isfile(candidate):
            return candidate
    for name in ("python", "python3"):
        found = shutil.which(name)
        if found and "WindowsApps" not in found:
            windowed = os.path.join(os.path.dirname(found), "pythonw.exe")
            return windowed if os.path.isfile(windowed) else found
    return sys.executable


def install_task(at: str = DEFAULT_START, random_minutes: int = DEFAULT_RANDOM_MINUTES):
    """Mount the daily job: a random start inside `random_minutes` after `at`."""
    interpreter = _stable_interpreter()
    code, output = trigger.install(interpreter, RUNNER, at, random_minutes)
    verdict = 0 if code == 0 and "present" in output else 1
    return json.dumps({"verdict": verdict, "task": trigger.TASK_NAME,
                       "interpreter": interpreter, "runner": RUNNER,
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
