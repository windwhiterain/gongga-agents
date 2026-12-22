"""Own the routing proxy as a detached process.

`proxy.py serve` is the foreground server. This module is the skill's persistent
entry point: it starts that same server without tying it to a tool call, records the
pid and log, and refuses to stop a pid that no longer belongs to this proxy.
"""

import os
import subprocess
import sys
from pathlib import Path

PID_PATH = Path.home() / ".proxy" / "proxy.pid"
LOG_PATH = Path.home() / ".proxy" / "logs" / "proxy.log"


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
    if "proxy.py" not in command or "serve" not in command:
        return 0
    return pid


def start():
    """Start `proxy.py serve` detached, or report the listener already running."""
    proxy = _proxy()
    config = proxy.load_config()
    if proxy.server_is_listening(config):
        proxy.out(f"proxy              already listening on {proxy.proxy_url_for(config)}")
        return 0

    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    flags = 0
    if os.name == "nt":
        flags = 0x00000008 | 0x00000200
    with open(LOG_PATH, "ab") as log:
        process = subprocess.Popen(
            [_python(), str(Path(proxy.__file__).resolve()), "serve"],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            creationflags=flags,
            start_new_session=(os.name != "nt"),
            close_fds=True,
        )
    PID_PATH.write_text(str(process.pid) + "\n", encoding="utf-8")
    proxy.out(f"proxy              started pid {process.pid}")
    proxy.out(f"listen             {proxy.proxy_url_for(config)}")
    proxy.out(f"pid                {PID_PATH}")
    proxy.out(f"log                {LOG_PATH}")
    return 0


def stop():
    """Stop only the detached proxy process recorded in `proxy.pid`."""
    proxy = _proxy()
    pid = _running_pid()
    if not pid:
        proxy.out("proxy              not running (no verified proxy.pid)")
        return 0
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        os.kill(pid, 15)
    PID_PATH.unlink(missing_ok=True)
    proxy.out(f"proxy              stopped pid {pid}")
    return 0


def status():
    """Report the recorded pid and whether the configured listener answers."""
    proxy = _proxy()
    config = proxy.load_config()
    pid = _running_pid()
    proxy.out(f"pid                {pid or 'none'}")
    proxy.out(f"listen             {proxy.proxy_url_for(config)}")
    proxy.out(f"listening          {'yes' if proxy.server_is_listening(config) else 'no'}")
    return 0
