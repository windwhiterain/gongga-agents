"""Non-blocking daemon lifecycle operations used by the shipped skill."""

import os
import secrets
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Any

from .config import locate_project
from .errors import LSPError
from .process import process_started_at, terminate_process
from .protocol import PROTOCOL_VERSION, json_line
from .registry import (
    StartLock,
    now_milliseconds,
    paths_for,
    public_record,
    read_record,
    record_live,
    write_record,
)


def _detached_command(location):
    root = Path(__file__).resolve().parent.parent
    uv = shutil.which("uv") or "uv"
    return [
        uv,
        "run",
        "--project",
        str(root),
        "python",
        "-m",
        "gongga_lsp.daemon",
        "--project",
        str(location.root),
        "--language",
        location.language,
        "--registry",
        str(location.registry_path),
    ]


def _spawn(location, paths):
    environment = os.environ.copy()
    existing = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent) + (
        os.pathsep + existing if existing else ""
    )
    environment["PYTHONUNBUFFERED"] = "1"
    options: dict[str, Any] = {}
    if os.name == "nt":
        options["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        options["start_new_session"] = True
    with paths.daemon_log.open("ab", buffering=0) as log:
        return subprocess.Popen(
            _detached_command(location),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            cwd=location.root,
            env=environment,
            close_fds=True,
            **options,
        )


def submit_create(project, language, cwd=None):
    """Spawn or attach to the daemon without waiting for LSP initialization."""
    location = locate_project(project, language, cwd)
    paths = paths_for(location.root, location.language)
    with StartLock(paths):
        record = read_record(paths)
        if record_live(record):
            return public_record(record)
        if record is not None:
            try:
                paths.record.unlink()
            except FileNotFoundError:
                pass
        process = _spawn(location, paths)
        started_at = process_started_at(process.pid)
        if started_at is None:
            process.terminate()
            raise LSPError(
                f"daemon {process.pid} exited before its identity could be recorded; see {paths.daemon_log}"
            )
        record = {
            "protocol": PROTOCOL_VERSION,
            "project": str(location.root),
            "language": location.language,
            "server": None,
            "state": "starting",
            "pid": process.pid,
            "process_started_at": started_at,
            "endpoint": None,
            "server_pid": None,
            "server_process_started_at": None,
            "token": secrets.token_urlsafe(32),
            "created_at": now_milliseconds(),
        }
        try:
            write_record(paths, record)
        except Exception:
            terminate_process(process.pid, started_at)
            raise
    return public_record(record)


def _signal_shutdown(record):
    endpoint = record.get("endpoint")
    if not endpoint:
        return
    try:
        host, port_text = endpoint.rsplit(":", 1)
        port = int(port_text)
        with socket.create_connection((host, port)) as connection:
            connection.sendall(
                json_line(
                    {
                        "type": "hello",
                        "token": record["token"],
                        "client": "gongga-lsp-close",
                        "protocol": PROTOCOL_VERSION,
                    }
                )
                + json_line({"type": "shutdown"})
            )
    except (OSError, ValueError, KeyError):
        # The daemon also observes state=stopping in its registry record.
        return


def submit_close(project, language, cwd=None):
    """Signal the daemon and return without waiting for shutdown."""
    location = locate_project(project, language, cwd)
    paths = paths_for(location.root, location.language)
    with StartLock(paths):
        record = read_record(paths)
        if not record_live(record):
            if record is not None:
                try:
                    paths.record.unlink()
                except FileNotFoundError:
                    pass
            return {
                "protocol": PROTOCOL_VERSION,
                "project": str(location.root),
                "language": location.language,
                "state": "stopped",
                "pid": None,
            }
        if record.get("state") != "stopping":
            record["state"] = "stopping"
            write_record(paths, record)
    _signal_shutdown(record)
    result = public_record(record)
    result["state"] = "stopping"
    return result


def terminate(project, language, cwd=None):
    """Force-stop only the exact recorded server and daemon process identities."""
    location = locate_project(project, language, cwd)
    paths = paths_for(location.root, location.language)
    with StartLock(paths):
        record = read_record(paths)
        if not record_live(record):
            if record is not None:
                try:
                    paths.record.unlink()
                except FileNotFoundError:
                    pass
            return {
                "protocol": PROTOCOL_VERSION,
                "project": str(location.root),
                "language": location.language,
                "state": "stopped",
                "pid": None,
            }
    if record.get("server_pid") is not None:
        terminate_process(
            record.get("server_pid"), record.get("server_process_started_at")
        )
    terminate_process(record.get("pid"), record.get("process_started_at"))
    return public_record(record)
