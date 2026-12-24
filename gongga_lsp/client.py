"""Synchronous and asynchronous clients for the standalone daemon."""

import asyncio
import contextlib
import threading

from .config import locate_project
from .documents import sync_file_uris
from .errors import DaemonExited, LSPError, ProtocolError
from .manager import submit_create
from .process import process_alive
from .protocol import PROTOCOL_VERSION, JsonLineReader, json_line, parse_json_line
from .registry import paths_for, read_record, record_live, remove_record_if_identity

POLL_INTERVAL = 0.05


def _endpoint(record):
    endpoint = record.get("endpoint")
    if not isinstance(endpoint, str):
        return None
    try:
        host, port = endpoint.rsplit(":", 1)
        return host, int(port)
    except ValueError:
        return None


async def _hello_once(record):
    endpoint = _endpoint(record)
    if endpoint is None:
        return None
    try:
        reader, writer = await asyncio.open_connection(*endpoint)
    except OSError:
        return None
    lines = JsonLineReader(reader)
    try:
        writer.write(
            json_line(
                {
                    "type": "hello",
                    "token": record["token"],
                    "client": "gongga-lsp-wait",
                    "protocol": PROTOCOL_VERSION,
                }
            )
        )
        await writer.drain()
        line = await lines.readline()
        if not line:
            return None
        hello = parse_json_line(line)
        if hello.get("type") != "hello":
            raise ProtocolError("daemon did not answer hello", -32020)
        return hello
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


async def wait_ready(project, language, cwd=None, registry_path=None):
    """Wait until the daemon has initialized its language server."""
    location = locate_project(project, language, cwd, registry_path)
    paths = paths_for(location.root, location.language)
    known_pid = None
    known_started_at = None
    while True:
        record = read_record(paths)
        if record is None:
            if known_pid is not None and not process_alive(known_pid, known_started_at):
                raise DaemonExited("the daemon exited before becoming ready")
            await asyncio.sleep(POLL_INTERVAL)
            continue
        known_pid = record.get("pid")
        known_started_at = record.get("process_started_at")
        if record.get("state") == "failed":
            error = record.get("error") or {}
            raise LSPError(
                error.get("message", "the daemon failed to initialize"),
                error.get("code", -32000),
                error.get("data"),
            )
        if not record_live(record):
            if record.get("state") == "stopping":
                raise DaemonExited("the daemon stopped before becoming ready")
            raise DaemonExited("the daemon exited before becoming ready")
        if record.get("state") == "stopping":
            await asyncio.sleep(POLL_INTERVAL)
            continue
        hello = await _hello_once(record)
        if hello is not None and hello.get("state") == "ready":
            return hello
        await asyncio.sleep(POLL_INTERVAL)


async def wait_closed(project, language, cwd=None, registry_path=None):
    """Wait for the exact recorded daemon identity to exit and remove its record."""
    location = locate_project(project, language, cwd, registry_path)
    paths = paths_for(location.root, location.language)
    known_pid = None
    known_started_at = None
    while True:
        record = read_record(paths)
        if record is not None:
            known_pid = record.get("pid")
            known_started_at = record.get("process_started_at")
            if not record_live(record):
                remove_record_if_identity(paths, known_pid, known_started_at)
                record = None
        if record is None:
            if known_pid is not None and process_alive(known_pid, known_started_at):
                await asyncio.sleep(POLL_INTERVAL)
                continue
            return {
                "protocol": PROTOCOL_VERSION,
                "project": str(location.root),
                "language": location.language,
                "state": "stopped",
                "pid": None,
            }
        await asyncio.sleep(POLL_INTERVAL)


class AsyncLSPClient:
    """One daemon connection with concurrent requests and message subscriptions."""

    def __init__(self, location, paths, reader, writer, hello):
        self.location = location
        self.paths = paths
        self.reader = reader
        self.writer = writer
        self.hello = hello
        self.messages = asyncio.Queue()
        self.on_message = None
        self._pending = {}
        self._control_pending = {}
        self._next_request_id = 0
        self._next_control_id = 0
        self._read_task = None
        self._closed = False

    @classmethod
    async def open(
        cls, project=None, language=None, cwd=None, registry_path=None, create=False
    ):
        if create:
            record = submit_create(project, language, cwd)
            if record.get("state") == "stopping":
                await wait_closed(project, language, cwd, registry_path)
                record = submit_create(project, language, cwd)
        hello = await wait_ready(project, language, cwd, registry_path)
        location = locate_project(project, language, cwd, registry_path)
        paths = paths_for(location.root, location.language)
        record = read_record(paths)
        if record is None or record.get("pid") != hello.get("pid"):
            raise DaemonExited("the daemon changed while the client was connecting")
        endpoint = _endpoint(record)
        if endpoint is None:
            raise DaemonExited("the daemon has no loopback endpoint")
        reader, writer = await asyncio.open_connection(*endpoint)
        client = cls(location, paths, reader, writer, hello)
        lines = JsonLineReader(reader)
        try:
            writer.write(
                json_line(
                    {
                        "type": "hello",
                        "token": record["token"],
                        "client": "gongga-lsp",
                        "protocol": PROTOCOL_VERSION,
                    }
                )
            )
            await writer.drain()
            line = await lines.readline()
            if not line:
                raise DaemonExited("the daemon closed the connection")
            answer = parse_json_line(line)
            if answer.get("type") != "hello" or answer.get("pid") != hello.get("pid"):
                raise DaemonExited("the daemon changed while the client was connecting")
            client.hello = answer
            client._read_task = asyncio.create_task(client._read_loop())
            return client
        except Exception:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            raise

    @classmethod
    def connect(cls, *args, **kwargs):
        return cls.open(*args, **kwargs)

    async def _read_loop(self):
        lines = JsonLineReader(self.reader)
        try:
            while True:
                line = await lines.readline()
                if not line:
                    break
                message = parse_json_line(line)
                kind = message.get("type")
                if kind == "response":
                    future = self._pending.pop(message.get("id"), None)
                    if future is not None and not future.done():
                        if "error" in message:
                            error = message["error"]
                            future.set_exception(
                                LSPError(
                                    error.get("message", "request failed"),
                                    error.get("code", -32603),
                                    error.get("data"),
                                )
                            )
                        else:
                            future.set_result(message.get("result"))
                    continue
                if kind in {"synced", "error"} and "id" in message:
                    future = self._control_pending.pop(message["id"], None)
                    if future is not None and not future.done():
                        if kind == "error":
                            error = message["error"]
                            future.set_exception(
                                LSPError(
                                    error.get("message", "daemon operation failed"),
                                    error.get("code", -32603),
                                    error.get("data"),
                                )
                            )
                        else:
                            future.set_result(message)
                    continue
                if kind in {"notification", "event", "server_request"}:
                    self.messages.put_nowait(message)
                    if self.on_message is not None:
                        self.on_message(message)
        except (ConnectionError, OSError, LSPError):
            pass
        finally:
            self._closed = True
            error = DaemonExited("the daemon connection closed")
            for future in list(self._pending.values()) + list(
                self._control_pending.values()
            ):
                if not future.done():
                    future.set_exception(error)
            self._pending.clear()
            self._control_pending.clear()
            self.messages.put_nowait({"type": "closed"})

    async def _send(self, message):
        if self._closed or self.writer.is_closing():
            raise DaemonExited("the daemon connection is closed")
        self.writer.write(json_line(message))
        await self.writer.drain()

    async def request(self, method, params=None):
        if not isinstance(method, str) or not method:
            raise ProtocolError("request method must be a string", -32602)
        self._next_request_id += 1
        request_id = self._next_request_id
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._send(
                {
                    "type": "request",
                    "id": request_id,
                    "method": method,
                    "params": params,
                }
            )
            return await future
        finally:
            self._pending.pop(request_id, None)

    async def sync(self, uri, text, language_id=None):
        if not isinstance(uri, str) or not isinstance(text, str):
            raise ProtocolError("sync requires uri and text strings", -32602)
        self._next_control_id += 1
        control_id = f"sync-{self._next_control_id}"
        future = asyncio.get_running_loop().create_future()
        self._control_pending[control_id] = future
        try:
            await self._send(
                {
                    "type": "sync",
                    "id": control_id,
                    "uri": uri,
                    "language_id": language_id,
                    "text": text,
                }
            )
            return (await future)["version"]
        finally:
            self._control_pending.pop(control_id, None)

    async def notify(self, method, params=None):
        if not isinstance(method, str) or not method:
            raise ProtocolError("notify method must be a string", -32602)
        await self._send({"type": "notify", "method": method, "params": params})

    async def subscribe(self, events):
        if not isinstance(events, list) or not all(
            isinstance(event, str) for event in events
        ):
            raise ProtocolError("events must be a string list", -32602)
        await self._send({"type": "subscribe", "events": events})

    async def diagnostics(self):
        return await self.request("gongga/diagnostics", {})

    async def sync_file_uris(self, params):
        return await sync_file_uris(self, params)

    async def rename(self, uri, line, new_name, *, at=None, column=None):
        from .rename import rename

        return await rename(self, uri, line, new_name, at=at, column=column)

    async def respond_to_server(self, request_id, result=None, error=None):
        await self._send(
            {
                "type": "server_response",
                "id": request_id,
                "result": result,
                "error": error,
            }
        )

    async def close(self):
        if self._closed:
            return
        self._closed = True
        self.writer.close()
        with contextlib.suppress(Exception):
            await self.writer.wait_closed()
        if self._read_task is not None:
            self._read_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._read_task

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        await self.close()


class SyncLSPClient:
    """A blocking facade over one asynchronous connection and its reader task."""

    def __init__(self):
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._client: AsyncLSPClient | None = None

    @classmethod
    def open(cls, *args, **kwargs):
        client = cls()
        loop = asyncio.new_event_loop()
        client._loop = loop
        started = threading.Event()

        def run():
            asyncio.set_event_loop(loop)
            started.set()
            loop.run_forever()

        thread = threading.Thread(target=run, daemon=True)
        client._thread = thread
        thread.start()
        started.wait()
        future = asyncio.run_coroutine_threadsafe(
            AsyncLSPClient.open(*args, **kwargs), loop
        )
        try:
            client._client = future.result()
        except Exception:
            loop.call_soon_threadsafe(loop.stop)
            thread.join()
            loop.close()
            raise
        return client

    @classmethod
    def connect(cls, *args, **kwargs):
        return cls.open(*args, **kwargs)

    def _call(self, coroutine):
        if self._client is None or self._loop is None:
            raise DaemonExited("the client is closed")
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop).result()

    @property
    def hello(self):
        return self._client.hello if self._client is not None else None

    @property
    def location(self):
        return self._client.location if self._client is not None else None

    def _require_client(self) -> AsyncLSPClient:
        if self._client is None:
            raise DaemonExited("the client is closed")
        return self._client

    def request(self, method, params=None):
        return self._call(self._require_client().request(method, params))

    def sync(self, uri, text, language_id=None):
        return self._call(self._require_client().sync(uri, text, language_id))

    def notify(self, method, params=None):
        return self._call(self._require_client().notify(method, params))

    def subscribe(self, events):
        return self._call(self._require_client().subscribe(events))

    def diagnostics(self):
        return self._call(self._require_client().diagnostics())

    def sync_file_uris(self, params):
        return self._call(self._require_client().sync_file_uris(params))

    def rename(self, uri, line, new_name, *, at=None, column=None):
        return self._call(
            self._require_client().rename(
                uri, line, new_name, at=at, column=column
            )
        )

    def next_message(self):
        return self._call(self._require_client().messages.get())

    def close(self):
        client = self._client
        if client is None:
            return
        loop = self._loop
        thread = self._thread
        if loop is None or thread is None:
            raise LSPError("the client event loop is not running")
        self._client = None
        with contextlib.suppress(Exception):
            asyncio.run_coroutine_threadsafe(client.close(), loop).result()
        loop.call_soon_threadsafe(loop.stop)
        thread.join()
        loop.close()
        self._loop = None
        self._thread = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()


def request(project, language, method, params=None, cwd=None):
    """Perform one ready LSP request through a short-lived synchronous client."""
    with SyncLSPClient.open(project, language, cwd, create=True) as client:
        client.sync_file_uris(params)
        return client.request(method, params)


def rename(project, language, uri, line, new_name, cwd=None, *, at=None, column=None):
    """Rename one symbol and atomically apply the returned WorkspaceEdit."""
    with SyncLSPClient.open(project, language, cwd, create=True) as client:
        return client.rename(uri, line, new_name, at=at, column=column)
