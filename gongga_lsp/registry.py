"""User-local daemon registry, atomic records, and the per-key start lock."""

import hashlib
import json
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from .errors import LSPError
from .process import process_alive, process_started_at, sleep_briefly


@dataclass(frozen=True)
class RegistryPaths:
    key: str
    directory: Path
    record: Path
    lock: Path
    daemon_log: Path
    server_log: Path


def registry_root():
    override = os.environ.get("GONGGA_LSP_REGISTRY_DIR")
    if override:
        return Path(override).expanduser().resolve()
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            return Path(local) / "gongga" / "lsp"
        return Path.home() / "AppData" / "Local" / "gongga" / "lsp"
    cache = os.environ.get("XDG_CACHE_HOME")
    if cache:
        return Path(cache) / "gongga" / "lsp"
    return Path.home() / ".cache" / "gongga" / "lsp"


def project_key(project, language):
    canonical = os.path.normcase(str(Path(project).resolve()))
    digest = hashlib.sha256()
    digest.update(canonical.encode("utf-8"))
    digest.update(b"\0")
    digest.update(language.encode("utf-8"))
    return digest.hexdigest()


def paths_for(project, language):
    key = project_key(project, language)
    directory = registry_root() / key
    return RegistryPaths(
        key=key,
        directory=directory,
        record=directory / "daemon.json",
        lock=directory / "daemon.lock",
        daemon_log=directory / "daemon.log",
        server_log=directory / "server.log",
    )


def ensure_private_directory(path):
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            path.chmod(0o700)
        except OSError:
            pass


def read_record(paths):
    try:
        text = paths.record.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        record = json.loads(text)
    except json.JSONDecodeError as error:
        raise LSPError(f"invalid daemon registry {paths.record}: {error}") from error
    if not isinstance(record, dict):
        raise LSPError(f"invalid daemon registry {paths.record}: expected an object")
    return record


def write_record(paths, record):
    ensure_private_directory(paths.directory)
    payload = json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    descriptor, temporary = tempfile.mkstemp(
        prefix="daemon.", suffix=".tmp", dir=paths.directory
    )
    try:
        if os.name != "nt":
            os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, paths.record)
        if os.name != "nt":
            try:
                paths.record.chmod(0o600)
            except OSError:
                pass
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def record_live(record):
    return bool(
        record and process_alive(record.get("pid"), record.get("process_started_at"))
    )


def public_record(record):
    if not record:
        return None
    return {name: value for name, value in record.items() if name != "token"}


class StartLock:
    """An OS-released lock with identity metadata in the documented lock file."""

    def __init__(self, paths):
        self.paths = paths
        self.stream = None

    def __enter__(self):
        ensure_private_directory(self.paths.directory)
        self.stream = open(self.paths.lock, "a+b")
        if os.name == "nt":
            import msvcrt

            self.stream.seek(0, os.SEEK_END)
            if self.stream.tell() == 0:
                self.stream.write(b"\0")
                self.stream.flush()
            while True:
                self.stream.seek(0)
                try:
                    msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    sleep_briefly()
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    sleep_briefly()
        self.stream.seek(0)
        self.stream.truncate()
        metadata = {
            "pid": os.getpid(),
            "process_started_at": process_started_at(os.getpid()),
        }
        self.stream.write((json.dumps(metadata, sort_keys=True) + "\n").encode("utf-8"))
        self.stream.flush()
        os.fsync(self.stream.fileno())
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        if self.stream is None:
            return False
        try:
            if os.name == "nt":
                import msvcrt

                self.stream.seek(0)
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            self.stream.close()
            self.stream = None
        return False


def remove_record_if_identity(paths, pid, started_at):
    with StartLock(paths):
        record = read_record(paths)
        if (
            record
            and record.get("pid") == pid
            and record.get("process_started_at") == started_at
        ):
            try:
                paths.record.unlink()
            except FileNotFoundError:
                pass
            return True
    return False


def remove_stale_record(paths):
    with StartLock(paths):
        record = read_record(paths)
        if record and not record_live(record):
            try:
                paths.record.unlink()
            except FileNotFoundError:
                pass
            return True
    return False


def now_milliseconds():
    return int(time.time() * 1000)
