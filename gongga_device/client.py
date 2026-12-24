"""Synchronous and asynchronous clients for the standalone device daemon."""

import asyncio
import contextlib
import threading

from .errors import DaemonExited, DeviceError, ProtocolError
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
                    "client": "gongga-device-wait",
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


async def wait_ready(device):
    """Wait until the daemon's adapter has started, with no time ceiling."""
    paths = paths_for(device)
    known_pid = None
    known_started_at = None
    while True:
        record = read_record(paths)
        if record is None:
            raise DaemonExited(
                f"device daemon for {device!r} exited or was never started"
            )
        known_pid = record.get("pid")
        known_started_at = record.get("process_started_at")
        if record.get("state") == "failed":
            error = record.get("error") or {}
            raise DeviceError(
                error.get("message", "the device adapter failed to start"),
                data=error,
            )
        if not record_live(record):
            remove_record_if_identity(paths, known_pid, known_started_at)
            raise DaemonExited(
                f"device daemon for {device!r} exited before becoming ready"
            )
        if record.get("state") != "stopping":
            hello = await _hello_once(record)
            if hello is not None and hello.get("state") == "ready":
                return hello
        await asyncio.sleep(POLL_INTERVAL)


async def wait_closed(device):
    """Wait for the exact recorded daemon identity to exit and remove its record."""
    paths = paths_for(device)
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
                "device": device,
                "state": "stopped",
                "pid": None,
            }
        await asyncio.sleep(POLL_INTERVAL)


class AsyncDeviceClient:
    """One daemon connection with concurrent requests and event subscriptions."""

    def __init__(self, device, reader, writer, hello):
        self.device = device
        self.reader = reader
        self.writer = writer
        self.hello = hello
        self.events = asyncio.Queue()
        self.on_event = None
        self.lease_token = None
        self._pending = {}
        self._next_id = 0
        self._read_task = None
        self._closed = False

    @classmethod
    async def open(
        cls, device, adapter=None, client_label="gongga-device", create=True
    ):
        if create:
            record = await asyncio.to_thread(submit_create, device, adapter)
            if record.get("state") == "stopping":
                await wait_closed(device)
                await asyncio.to_thread(submit_create, device, adapter)
        hello = await wait_ready(device)
        paths = paths_for(device)
        record = read_record(paths)
        if record is None or record.get("pid") != hello.get("pid"):
            raise DaemonExited("the daemon changed while the client was connecting")
        endpoint = _endpoint(record)
        if endpoint is None:
            raise DaemonExited("the daemon has no loopback endpoint")
        reader, writer = await asyncio.open_connection(*endpoint)
        client = cls(device, reader, writer, hello)
        lines = JsonLineReader(reader)
        try:
            writer.write(
                json_line(
                    {
                        "type": "hello",
                        "token": record["token"],
                        "client": client_label,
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
                                DeviceError(
                                    error.get("message", "request failed"),
                                    error.get("code", -32603),
                                    error.get("data"),
                                )
                            )
                        else:
                            future.set_result(message.get("result"))
                    continue
                if kind == "event":
                    self.events.put_nowait(message)
                    if self.on_event is not None:
                        self.on_event(message)
                    continue
                if kind == "error":
                    error = message.get("error") or {}
                    raise ProtocolError(
                        error.get("message", "daemon protocol error"),
                        error.get("code", -32600),
                    )
        except (ConnectionError, OSError, DeviceError):
            pass
        finally:
            self._closed = True
            error = DaemonExited("the daemon connection closed")
            for future in list(self._pending.values()):
                if not future.done():
                    future.set_exception(error)
            self._pending.clear()
            self.events.put_nowait({"type": "closed"})

    async def _send(self, message):
        if self._closed or self.writer.is_closing():
            raise DaemonExited("the daemon connection is closed")
        self.writer.write(json_line(message))
        await self.writer.drain()

    async def _call(self, message):
        self._next_id += 1
        request_id = self._next_id
        message["id"] = request_id
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._send(message)
            return await future
        finally:
            self._pending.pop(request_id, None)

    async def create(self, params=None):
        """Idempotently create the resource object; result holds state and lease."""
        return await self._call({"type": "create", "params": params or {}})

    async def attach(self):
        """Attach and return retained state plus the cross-harness lease view."""
        return await self._call({"type": "attach"})

    async def acquire_lease(self, metadata=None):
        """Try to acquire the write lease; refusal carries the holder fact."""
        result = await self._call(
            {"type": "lease", "action": "acquire", "metadata": metadata}
        )
        if result.get("granted"):
            self.lease_token = result["token"]
        return result

    async def release_lease(self, token=None):
        """Release the write lease held by this connection."""
        result = await self._call(
            {
                "type": "lease",
                "action": "release",
                "token": token or self.lease_token,
            }
        )
        if result.get("released"):
            self.lease_token = None
        return result

    async def request(self, method, params=None, lease_token=None):
        if not isinstance(method, str) or not method:
            raise ProtocolError("request method must be a string", -32602)
        message = {"type": "request", "method": method, "params": params or {}}
        token = lease_token or self.lease_token
        if token is not None:
            message["lease"] = token
        return await self._call(message)

    async def subscribe(self, events):
        if not isinstance(events, list) or not all(
            isinstance(event, str) for event in events
        ):
            raise ProtocolError("events must be a string list", -32602)
        return await self._call({"type": "subscribe", "events": events})

    async def next_event(self):
        return await self.events.get()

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


class SyncDeviceClient:
    """A blocking facade over one asynchronous connection and its reader task."""

    def __init__(self):
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._client: AsyncDeviceClient | None = None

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
            AsyncDeviceClient.open(*args, **kwargs), loop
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
    def lease_token(self):
        return self._client.lease_token if self._client is not None else None

    def _require_client(self) -> AsyncDeviceClient:
        if self._client is None:
            raise DaemonExited("the client is closed")
        return self._client

    def create(self, params=None):
        return self._call(self._require_client().create(params))

    def attach(self):
        return self._call(self._require_client().attach())

    def acquire_lease(self, metadata=None):
        return self._call(self._require_client().acquire_lease(metadata))

    def release_lease(self, token=None):
        return self._call(self._require_client().release_lease(token))

    def request(self, method, params=None, lease_token=None):
        return self._call(
            self._require_client().request(method, params, lease_token)
        )

    def subscribe(self, events):
        return self._call(self._require_client().subscribe(events))

    def next_event(self):
        return self._call(self._require_client().next_event())

    def close(self):
        client = self._client
        if client is None:
            return
        loop = self._loop
        thread = self._thread
        if loop is None or thread is None:
            raise DeviceError("the client event loop is not running")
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


def request(device, method, params=None, adapter=None, lease_token=None):
    """Perform one request through a short-lived synchronous client."""
    with SyncDeviceClient.open(
        device, adapter=adapter, create=adapter is not None
    ) as client:
        return client.request(method, params, lease_token=lease_token)
