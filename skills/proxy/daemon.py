"""Own the routing proxy as a persistent process.

On Windows the persistent owner is Task Scheduler: the task runs this module's
`--serve` entry, which calls `proxy.py serve`. On POSIX the same entry is started
as a detached process. `proxy.py` references this module for `start` and `stop`.
"""

import os
import subprocess
import sys
from pathlib import Path
from xml.sax.saxutils import escape

TASK_NAME = "GonggaProxyRouter"
HOME = Path.home() / ".proxy"
PID_PATH = HOME / "proxy.pid"
LOG_PATH = HOME / "logs" / "proxy.log"
TASK_XML = HOME / "daemon-task.xml"
INSTALL_SCRIPT = HOME / "daemon-install.ps1"


def _proxy():
    import proxy
    return proxy


def _python():
    if os.name == "nt":
        candidate = Path(sys.executable).with_name("pythonw.exe")
        if candidate.exists():
            return str(candidate)
    return sys.executable


def _command_line(pid):
    if os.name == "nt":
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"],
            capture_output=True, text=True,
        )
        return result.stdout.strip() if result.returncode == 0 else ""
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
    except OSError:
        return ""


def _running_pid():
    try:
        pid = int(PID_PATH.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0
    command = _command_line(pid)
    if "proxy.py" not in command and "daemon.py" not in command:
        return 0
    return pid


def _task_state():
    if os.name != "nt":
        return "not-used"
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         f"(Get-ScheduledTask -TaskName '{TASK_NAME}' -ErrorAction SilentlyContinue).State"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        return "absent"
    return result.stdout.strip() or "absent"


def _write_task_xml():
    user = os.environ.get("USERDOMAIN", "") + "\\" + os.environ.get("USERNAME", "")
    if not user.strip("\\"):
        user = os.environ.get("USERNAME", "")
    daemon = Path(__file__).resolve()
    arguments = f'"{daemon}" --serve'
    TASK_XML.write_text(
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        '  <Triggers>\n'
        '    <BootTrigger><Enabled>true</Enabled></BootTrigger>\n'
        f'    <LogonTrigger><Enabled>true</Enabled><UserId>{escape(user)}</UserId></LogonTrigger>\n'
        '  </Triggers>\n'
        '  <Principals><Principal id="Author">\n'
        f'    <UserId>{escape(user)}</UserId><LogonType>S4U</LogonType><RunLevel>HighestAvailable</RunLevel>\n'
        '  </Principal></Principals>\n'
        '  <Settings>\n'
        '    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n'
        '    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n'
        '    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n'
        '    <StartWhenAvailable>true</StartWhenAvailable>\n'
        '    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n'
        '  </Settings>\n'
        '  <Actions Context="Author"><Exec>\n'
        f'    <Command>{escape(_python())}</Command><Arguments>{escape(arguments)}</Arguments>\n'
        f'    <WorkingDirectory>{escape(str(HOME))}</WorkingDirectory>\n'
        '  </Exec></Actions>\n'
        '</Task>\n',
        encoding="utf-16",
    )


def _install_task():
    _write_task_xml()
    result = subprocess.run(
        ["schtasks", "/create", "/tn", TASK_NAME, "/xml", str(TASK_XML), "/f"],
        capture_output=True, text=True,
    )
    if result.returncode == 0:
        return
    INSTALL_SCRIPT.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        f"& schtasks.exe /create /tn '{TASK_NAME}' /xml '{TASK_XML}' /f\n"
        "if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }\n"
        f"& schtasks.exe /run /tn '{TASK_NAME}'\n"
        "exit $LASTEXITCODE\n",
        encoding="utf-8",
    )
    command = (
        "$p = Start-Process -FilePath 'powershell.exe' -Verb RunAs "
        f"-ArgumentList @('-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass','-File','{INSTALL_SCRIPT}') "
        "-Wait -PassThru; exit $p.ExitCode"
    )
    elevated = subprocess.run(["powershell", "-NoProfile", "-Command", command], capture_output=True, text=True)
    if elevated.returncode != 0:
        detail = (elevated.stdout + elevated.stderr).strip()
        raise RuntimeError(f"could not register {TASK_NAME}: {detail or result.stderr.strip()}")


def start():
    """Start the proxy through its persistent owner, or report it already listening."""
    proxy = _proxy()
    config = proxy.load_config()
    if proxy.server_is_listening(config):
        proxy.out(f"proxy              already listening on {proxy.proxy_url_for(config)}")
        return 0
    if os.name == "nt":
        state = _task_state()
        if state != "Running":
            _install_task()
        else:
            subprocess.run(["schtasks", "/run", "/tn", TASK_NAME], capture_output=True, text=True)
        proxy.out(f"task               {TASK_NAME} ({_task_state()})")
    else:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_PATH, "ab") as log:
            process = subprocess.Popen(
                [_python(), str(Path(__file__).resolve()), "--serve"],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                start_new_session=True, close_fds=True,
            )
        PID_PATH.write_text(str(process.pid) + "\n", encoding="utf-8")
        proxy.out(f"proxy              started pid {process.pid}")
    proxy.out(f"listen             {proxy.proxy_url_for(config)}")
    return 0


def stop():
    """Stop the persistent proxy task and only a verified legacy proxy pid."""
    proxy = _proxy()
    if os.name == "nt" and _task_state() != "absent":
        subprocess.run(["schtasks", "/end", "/tn", TASK_NAME], capture_output=True, text=True)
        subprocess.run(["schtasks", "/change", "/tn", TASK_NAME, "/disable"], capture_output=True, text=True)
    pid = _running_pid()
    if pid:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            os.kill(pid, 15)
        PID_PATH.unlink(missing_ok=True)
        proxy.out(f"proxy              stopped pid {pid}")
    else:
        proxy.out("proxy              stopped")
    return 0


def status():
    """Report the persistent owner, recorded pid, and configured listener."""
    proxy = _proxy()
    config = proxy.load_config()
    proxy.out(f"task               {_task_state()}")
    proxy.out(f"pid                {_running_pid() or 'none'}")
    proxy.out(f"listen             {proxy.proxy_url_for(config)}")
    proxy.out(f"listening          {'yes' if proxy.server_is_listening(config) else 'no'}")
    return 0


def run():
    """Task Scheduler entry: record this pid, log output, and serve in the foreground."""
    PID_PATH.parent.mkdir(parents=True, exist_ok=True)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    PID_PATH.write_text(str(os.getpid()) + "\n", encoding="utf-8")
    with open(LOG_PATH, "ab") as log:
        if os.name == "nt":
            os.dup2(log.fileno(), 1)
            os.dup2(log.fileno(), 2)
        try:
            return _proxy().serve()
        finally:
            PID_PATH.unlink(missing_ok=True)


if __name__ == "__main__":
    if "--serve" in sys.argv[1:]:
        raise SystemExit(run())
    raise SystemExit(start())
