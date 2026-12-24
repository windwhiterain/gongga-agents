"""The detached device system daemon: one resource owner and many TCP clients."""

import argparse
import asyncio
import contextlib
import hmac
import logging
import os
import signal
import sys
from dataclasses import dataclass, field

from .adapter import AdapterContext, ResourceAdapter, load_adapter
from .errors import DeviceError, ProtocolError
from .lease import LeaseManager
from .protocol import PROTOCOL_VERSION, JsonLineReader, json_line, parse_json_line
from .registry import (
    StartLock,
    paths_for,
    read_record,
    remove_record_if_identity,
    write_record,
)

LOGGER = logging.getLogger(__name__)
NOT_READY = -32002
LEASE_REQUIRED = -32030


@dataclass(eq=False)
class Client:
    writer: asyncio.StreamWriter
    client_id: int
    label: str = "anonymous"
    subscriptions: set[str] = field(default_factory=set)
    tasks: set[asyncio.Task] = field(default_factory=set)
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class Daemon:
    """Owns the resource adapter, the single write order, and the lease."""

    def __init__(self, device, adapter_spec, paths, record):
        self.device = device
        self.adapter_spec = adapter_spec
        self.paths = paths
        self.record = record
        self.token = record["token"]
        self.state = record.get("state", "starting")
        self.clients = set()
        self._handlers = set()
        self.lease_manager = LeaseManager()
        self.operation_lock = asyncio.Lock()
        self.shutdown_event = asyncio.Event()
        self.listener = None
        self.adapter: ResourceAdapter | None = None
        self._next_client_id = 0

    @property
    def pid(self):
        return self.record["pid"]

    @property
    def started_at(self):
        return self.record["process_started_at"]

    def _identity_matches(self, record):
        return bool(
            record
            and record.get("pid") == self.pid
            and record.get("process_started_at") == self.started_at
            and record.get("token") == self.token
        )

    def _update_record(self, **changes):
        record = read_record(self.paths)
        if not self._identity_matches(record):
            return None
        if record.get("state") == "stopping":
            changes["state"] = "stopping"
            self.shutdown_event.set()
        record.update(changes)
        write_record(self.paths, record)
        self.record = record
        return record

    def _hello(self):
        return {
            "type": "hello",
            "protocol": PROTOCOL_VERSION,
            "pid": self.pid,
            "process_started_at": self.started_at,
            "epoch": self.started_at,
            "device": self.device,
            "adapter": self.adapter_spec,
            "state": self.state,
            "endpoint": self.record.get("endpoint"),
            "lease": self.lease_manager.view(),
        }

    async def run(self):
        try:
            with StartLock(self.paths):
                record = read_record(self.paths)
                if not self._identity_matches(record):
                    return
                self.record = record
                if record.get("state") == "stopping":
                    self.state = "stopping"
                    return
                self.adapter = load_adapter(self.adapter_spec)
                self.listener = await asyncio.start_server(
                    self._handle_client, host="127.0.0.1", port=0
                )
                port = self.listener.sockets[0].getsockname()[1]
                self._update_record(endpoint=f"127.0.0.1:{port}", state="starting")

            try:
                await self.adapter.start(self.emit_event)
            except Exception as error:
                self.state = "failed"
                message = (
                    error.message if isinstance(error, DeviceError) else str(error)
                )
                self._update_record(state="failed", error={"message": message})
                LOGGER.exception("device adapter failed to start")
                return
            if self.shutdown_event.is_set():
                return
            self.state = "ready"
            self._update_record(state="ready")
            await self.shutdown_event.wait()
            self.state = "stopping"
            self._update_record(state="stopping")
        finally:
            # Invariant: shutdown never waits for a client peer. On Windows proactor
            # (Python 3.12.1+) Server.wait_closed() and a handler's readline wait for the
            # peer to close, so a graceful shutdown with a connected client deadlocks before
            # adapter.close(). Cancel the handler tasks, abort their transports, and close
            # the listener without awaiting wait_closed(); the handlers' own finally aborts
            # without a peer wait, so gathering them completes promptly.
            for client in list(self.clients):
                for task in list(client.tasks):
                    task.cancel()
                transport = client.writer.transport
                if transport is not None:
                    transport.abort()
            self.clients.clear()
            handlers = list(self._handlers)
            for task in handlers:
                task.cancel()
            if self.listener is not None:
                self.listener.close()
            if handlers:
                await asyncio.gather(*handlers, return_exceptions=True)
            if self.adapter is not None:
                with contextlib.suppress(Exception):
                    await self.adapter.close()
            if self.state != "failed":
                remove_record_if_identity(self.paths, self.pid, self.started_at)

    async def _send(self, client, message):
        if client.writer.is_closing():
            return
        try:
            async with client.write_lock:
                client.writer.write(json_line(message))
                await client.writer.drain()
        except (ConnectionError, OSError):
            client.writer.close()

    async def _reply(self, client, request_id, result=None, error=None):
        if request_id is None and error is None:
            return
        if error is not None:
            message = {"type": "response", "id": request_id, "error": error}
        else:
            message = {"type": "response", "id": request_id, "result": result}
        await self._send(client, message)

    async def _handle_client(self, reader, writer):
        task = asyncio.current_task()
        if task is not None:
            self._handlers.add(task)
            task.add_done_callback(self._handlers.discard)
        self._next_client_id += 1
        client = Client(writer, self._next_client_id)
        lines = JsonLineReader(reader)
        try:
            line = await lines.readline()
            if not line:
                return
            first = parse_json_line(line)
            if first.get("type") != "hello":
                raise ProtocolError("the first daemon message must be hello", -32600)
            if first.get("protocol") != PROTOCOL_VERSION:
                raise ProtocolError("unsupported daemon protocol", -32020)
            token = first.get("token")
            if not isinstance(token, str) or not hmac.compare_digest(token, self.token):
                raise ProtocolError("invalid daemon token", -32003)
            label = first.get("client")
            if isinstance(label, str) and label:
                client.label = label
            self.clients.add(client)
            await self._send(client, self._hello())
            while True:
                line = await lines.readline()
                if not line:
                    break
                message = parse_json_line(line)
                if not await self._dispatch(client, message):
                    break
        except (ConnectionError, OSError):
            pass
        except DeviceError as error:
            with contextlib.suppress(Exception):
                await self._send(client, {"type": "error", "error": error.as_dict()})
        finally:
            self.clients.discard(client)
            for task in list(client.tasks):
                task.cancel()
            if client.tasks:
                await asyncio.gather(*client.tasks, return_exceptions=True)
            dropped = self.lease_manager.drop_client(client.client_id)
            if dropped is not None:
                await self._broadcast_event(
                    "lease",
                    {
                        "action": "released",
                        "reason": "holder_disconnected",
                        "holder": dropped,
                        "lease": self.lease_manager.view(),
                    },
                )
            # Abort, don't await wait_closed(): on Python 3.12.1+ wait_closed() waits for
            # the peer to close, which strands this handler (and asyncio.run) while the peer
            # lives. abort() closes the transport immediately.
            transport = writer.transport
            if transport is not None:
                transport.abort()
            else:
                writer.close()

    async def _dispatch(self, client, message):
        kind = message.get("type")
        message_id = message.get("id")
        if kind == "create":
            try:
                params = self._object_params(message.get("params"))
                adapter = self._require_ready()
                async with self.operation_lock:
                    state = await adapter.create(params)
                await self._reply(
                    client,
                    message_id,
                    {
                        "device": self.device,
                        "state": state,
                        "lease": self.lease_manager.view(),
                    },
                )
            except DeviceError as error:
                await self._reply(client, message_id, error=error.as_dict())
        elif kind == "attach":
            try:
                adapter = self._require_ready()
                await self._reply(
                    client,
                    message_id,
                    {
                        "device": self.device,
                        "state": adapter.snapshot(),
                        "lease": self.lease_manager.view(),
                    },
                )
            except DeviceError as error:
                await self._reply(client, message_id, error=error.as_dict())
        elif kind == "lease":
            try:
                await self._lease_message(client, message, message_id)
            except DeviceError as error:
                await self._reply(client, message_id, error=error.as_dict())
        elif kind == "request":
            await self._request_message(client, message)
        elif kind == "subscribe":
            events = message.get("events")
            if not isinstance(events, list) or not all(
                isinstance(event, str) for event in events
            ):
                raise ProtocolError("subscribe events must be a string list", -32602)
            client.subscriptions.update(events)
            await self._reply(
                client,
                message_id,
                {"subscribed": sorted(client.subscriptions)},
            )
        elif kind == "shutdown":
            await self._send(
                client,
                {
                    "type": "event",
                    "event": "shutdown",
                    "data": {},
                    "epoch": self.started_at,
                },
            )
            self.shutdown_event.set()
            return False
        else:
            raise ProtocolError(f"unknown daemon message type: {kind}", -32600)
        return True

    @staticmethod
    def _object_params(params):
        if params is None:
            return {}
        if not isinstance(params, dict):
            raise ProtocolError("params must be a JSON object", -32602)
        return params

    def _require_ready(self) -> ResourceAdapter:
        if self.adapter is None or self.state != "ready":
            raise DeviceError("the device resource is not ready", NOT_READY)
        return self.adapter

    async def _lease_message(self, client, message, message_id):
        action = message.get("action")
        if action == "acquire":
            was_owner = (
                self.lease_manager.current is not None
                and self.lease_manager.current.owner_client_id == client.client_id
            )
            result = self.lease_manager.acquire(
                client.client_id, client.label, message.get("metadata")
            )
            if result.get("granted") and not was_owner:
                await self._broadcast_event(
                    "lease",
                    {
                        "action": "acquired",
                        "holder": result["lease"]["holder"],
                        "lease": result["lease"],
                    },
                )
        elif action == "release":
            holder = (
                self.lease_manager.current.holder_fact()
                if self.lease_manager.current
                else None
            )
            result = self.lease_manager.release(client.client_id, message.get("token"))
            if result.get("released"):
                await self._broadcast_event(
                    "lease",
                    {
                        "action": "released",
                        "reason": "explicit",
                        "holder": holder,
                        "lease": result["lease"],
                    },
                )
        else:
            raise ProtocolError("lease action must be acquire or release", -32602)
        await self._reply(client, message_id, result)

    async def _request_message(self, client, message):
        request_id = message.get("id")
        method = message.get("method")
        if isinstance(request_id, (dict, list)) or request_id is None:
            raise ProtocolError("request requires a scalar id", -32602)
        if not isinstance(method, str) or not method:
            raise ProtocolError("request requires a method", -32602)
        try:
            params = self._object_params(message.get("params"))
        except DeviceError as error:
            await self._reply(client, request_id, error=error.as_dict())
            return
        task = asyncio.create_task(
            self._run_request(client, request_id, method, params, message.get("lease"))
        )
        client.tasks.add(task)
        task.add_done_callback(client.tasks.discard)

    async def _run_request(self, client, request_id, method, params, lease_token):
        try:
            adapter = self._require_ready()
            async with self.operation_lock:
                resolved_token = lease_token or self.lease_manager.token_of(
                    client.client_id
                )
                if adapter.requires_lease(method, params):
                    if not self.lease_manager.valid_for(
                        client.client_id, resolved_token
                    ):
                        view = self.lease_manager.view()
                        raise DeviceError(
                            "method requires holding the device lease",
                            LEASE_REQUIRED,
                            {
                                "reason": "lease_required",
                                "holder": view["holder"],
                                "lease": view,
                            },
                        )
                context = AdapterContext(
                    client_id=client.client_id,
                    client_label=client.label,
                    lease_token=resolved_token,
                    lease=self.lease_manager.view(),
                )
                result = await adapter.handle(method, params, context)
            await self._reply(client, request_id, result=result)
        except DeviceError as error:
            await self._reply(client, request_id, error=error.as_dict())
        except asyncio.CancelledError:
            raise
        except Exception as error:
            LOGGER.exception("device client request failed")
            await self._reply(
                client,
                request_id,
                error={"code": -32603, "message": str(error)},
            )

    async def emit_event(self, event, data=None):
        if not isinstance(event, str) or not event:
            raise DeviceError("adapter event name must be a string", -32602)
        await self._broadcast_event(event, {"data": data or {}})

    async def _broadcast_event(self, event, fields):
        for client in list(self.clients):
            if "*" in client.subscriptions or event in client.subscriptions:
                await self._send(
                    client,
                    {
                        "type": "event",
                        "event": event,
                        "epoch": self.started_at,
                        **fields,
                    },
                )


async def _run(device, adapter_spec, paths, record):
    daemon = Daemon(device, adapter_spec, paths, record)
    loop = asyncio.get_running_loop()
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        value = getattr(signal, name, None)
        if value is None:
            continue
        try:
            loop.add_signal_handler(value, daemon.shutdown_event.set)
        except (NotImplementedError, RuntimeError, ValueError):
            continue
    await daemon.run()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m gongga_device.daemon")
    parser.add_argument("--device", required=True)
    parser.add_argument("--adapter", required=True)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    paths = paths_for(args.device)
    record = read_record(paths)
    if record is None:
        raise DeviceError("daemon registry record is missing")
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(_run(args.device, args.adapter, paths, record))
    except KeyboardInterrupt:
        pass
    finally:
        # Invariant: a detached daemon exits explicitly once _run's cleanup is done.
        # The Windows proactor loop.close() and interpreter-finalize block on aborted
        # connections; adapter.close and the fsynced registry removal already ran inside
        # _run, and the OS reclaims the loop's handles on process exit.
        os._exit(0)


if __name__ == "__main__":
    raise SystemExit(main())
