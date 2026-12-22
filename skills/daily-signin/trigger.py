"""The daily trigger: one Windows Task Scheduler job, started inside a random window.

# Why a task and not a timer in this process

The check-in has to happen whether or not a harness session exists, so it belongs to the
operating system's scheduler rather than to a running server.

# Why an XML definition and `schtasks`

`RandomDelay` -- the field that makes the start move inside a window on every activation --
is expressible only in a task definition. The `Register-ScheduledTask` cmdlets refuse this
account's principal with "Access is denied", while `schtasks /create /xml` registers and
reads back the same definition, so the definition is written and handed to `schtasks`.

# The account

No `<Principals>` element: the scheduler then runs the job as the account that registered
it, only while that account is signed in, and stores no password. Every credential these
platforms read belongs to that signed-in user, and a job running without a logon would
find none of them.

# The time limit

`PT0S` states no limit. A check-in that is cut off mid-claim writes no log line, and the
run's own log is the only place a silent failure can be seen.
"""

import os
import subprocess
import tempfile
import time

TASK_NAME = "GonggaDailySignin"
TASK_DESCRIPTION = ("Claim the daily credits of Trae CN, MiniMax Code and WorkBuddy "
                    "from the credentials their desktop clients keep.")
STATE_DIRECTORY = os.path.join(os.path.expanduser("~"), ".agents", "signin")


def task_definition(executable, arguments, at, random_minutes):
    """The task's XML, with a daily trigger and a random delay inside the window."""
    start = time.strftime("%Y-%m-%dT") + at + ":00"
    rendered = " ".join(f'"{argument}"' for argument in arguments)
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>{TASK_DESCRIPTION}</Description>
  </RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>{start}</StartBoundary>
      <Enabled>true</Enabled>
      <RandomDelay>PT{random_minutes}M</RandomDelay>
      <ScheduleByDay>
        <DaysInterval>1</DaysInterval>
      </ScheduleByDay>
    </CalendarTrigger>
  </Triggers>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{executable}</Command>
      <Arguments>{rendered}</Arguments>
    </Exec>
  </Actions>
</Task>
"""


def _schtasks(arguments):
    """Run `schtasks` with the words given, answering `(code, output)`."""
    finished = subprocess.run(["schtasks"] + list(arguments), capture_output=True, text=True)
    return finished.returncode, ((finished.stdout or "") + (finished.stderr or "")).strip()


def install(executable, arguments, at, random_minutes):
    """Register (or replace) the daily job, answering `(code, output)`."""
    definition = task_definition(executable, arguments, at, random_minutes)
    os.makedirs(STATE_DIRECTORY, exist_ok=True)
    handle, path = tempfile.mkstemp(dir=STATE_DIRECTORY, prefix="task-", suffix=".xml")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(definition.encode("utf-16"))
        code, output = _schtasks(["/create", "/tn", TASK_NAME, "/xml", path, "/f"])
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    if code != 0:
        return code, output
    return inspect()


def inspect():
    """The job's own definition and state: the delay it will apply, and its next run."""
    code, definition = _schtasks(["/query", "/tn", TASK_NAME, "/xml"])
    if code != 0:
        return code, "absent"
    delay = ""
    start = ""
    for line in definition.splitlines():
        stripped = line.strip()
        if stripped.startswith("<RandomDelay>"):
            delay = stripped.replace("<RandomDelay>", "").replace("</RandomDelay>", "")
        elif stripped.startswith("<StartBoundary>"):
            start = stripped.replace("<StartBoundary>", "").replace("</StartBoundary>", "")
    code, listing = _schtasks(["/query", "/tn", TASK_NAME, "/fo", "list", "/v"])
    last = ""
    next_run = ""
    for line in listing.splitlines():
        if line.startswith("Last Run Time:"):
            last = line.split(":", 1)[1].strip()
        elif line.startswith("Next Run Time:"):
            next_run = line.split(":", 1)[1].strip()
    return 0, (f"present: start {start}; random delay {delay}; "
               f"last run {last}; next run {next_run}")


def remove():
    """Remove the job, and say whether there was one."""
    code, output = _schtasks(["/query", "/tn", TASK_NAME])
    if code != 0:
        return 0, "absent"
    return _schtasks(["/delete", "/tn", TASK_NAME, "/f"])
