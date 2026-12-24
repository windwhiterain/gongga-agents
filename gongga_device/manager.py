"""Non-blocking lifecycle operations for standalone device daemons."""

import os
import secrets
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

from .errors import DeviceError
from .process import process_started_at, terminate_process
from .protocol import PROTOCOL_VERSION, json_line
from .registry import (
    StartLock,
    ensure_private_directory,
    now_milliseconds,
    paths_for,
    public_record,
    read_record,
    record_live,
    write_record,
)


def _detached_command(device, adapter):
    return [
        sys.executable,
        "-m",
        "gongga_device.daemon",
        "--device",
        device,
        "--adapter",
        adapter,
    ]


def _spawn(device, adapter, paths):
    ensure_private_directory(paths.directory)
    environment = os.environ.copy()
    root = str(Path(__file__).resolve().parent.parent)
    existing = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = root + (os.pathsep + existing if existing else "")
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
            _detached_command(device, adapter),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            cwd=str(paths.directory),
            env=environment,
            close_fds=True,
            **options,
        )


def submit_create(device, adapter=None):
    """Spawn or attach to the daemon without waiting for adapter readiness."""
    paths = paths_for(device)
    with StartLock(paths):
        record = read_record(paths)
        if record_live(record) and record.get("state") != "failed":
            if adapter is not None and record.get("adapter") != adapter:
                raise DeviceError(
                    f"device {device!r} is already running adapter "
                    f"{record.get('adapter')!r}, not {adapter!r}",
                    -32021,
                )
            return public_record(record)
        if record is not None:
            try:
                paths.record.unlink()
            except FileNotFoundError:
                pass
        if not adapter:
            raise DeviceError(f"adapter is required to start device {device!r}", -32602)
        process = _spawn(device, adapter, paths)
        started_at = process_started_at(process.pid)
        if started_at is None:
            process.terminate()
            raise DeviceError(
                f"daemon {process.pid} exited before its identity could be recorded; "
                f"see {paths.daemon_log}"
            )
        record = {
            "protocol": PROTOCOL_VERSION,
            "device": device,
            "adapter": adapter,
            "state": "starting",
            "pid": process.pid,
            "process_started_at": started_at,
            "endpoint": None,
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
                        "client": "gongga-device-close",
                        "protocol": PROTOCOL_VERSION,
                    }
                )
                + json_line({"type": "shutdown"})
            )
            connection.recv(65536)
    except (OSError, ValueError, KeyError):
        # The daemon also observes state=stopping when updating its record.
        return


def submit_close(device):
    """Signal the daemon and return without waiting for shutdown."""
    paths = paths_for(device)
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
                "device": device,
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


def terminate(device):
    """Force-stop only the exact recorded daemon process identity."""
    paths = paths_for(device)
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
                "device": device,
                "state": "stopped",
                "pid": None,
            }
    terminate_process(record.get("pid"), record.get("process_started_at"))
    result = public_record(record)
    result["state"] = "stopped"
    return result
