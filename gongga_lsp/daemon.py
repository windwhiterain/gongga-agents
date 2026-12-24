"""The detached system daemon: one language server and many TCP clients."""

import argparse
import asyncio
import contextlib
import hashlib
import hmac
import logging
import signal
import sys
from dataclasses import dataclass, field

from .config import locate_project
from .documents import path_to_file_uri, unique_file_uris
from .errors import LSPError, ProtocolError
from .language_server import LanguageServerProcess
from .protocol import PROTOCOL_VERSION, JsonLineReader, json_line, parse_json_line
from .registry import (
    StartLock,
    paths_for,
    read_record,
    remove_record_if_identity,
    write_record,
)
from .text import apply_content_changes

LOGGER = logging.getLogger(__name__)
NOT_READY = -32002
CLIENT_CAPABILITIES = {
    "textDocument": {
        "synchronization": {"openClose": True, "change": 1},
        "hover": {"contentFormat": ["markdown", "plaintext"]},
        "definition": {"linkSupport": True},
        "references": {},
        "documentSymbol": {},
        "workspaceSymbol": {},
        "rename": {"prepareSupport": True},
        "publishDiagnostics": {},
    },
    "workspace": {"workspaceFolders": True},
}


@dataclass(eq=False)
class Client:
    writer: asyncio.StreamWriter
    subscriptions: set[str] = field(default_factory=set)
    tasks: set[asyncio.Task] = field(default_factory=set)
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class Document:
    text: str
    digest: bytes
    version: int
    language_id: str


class Daemon:
    def __init__(self, location, paths, record):
        self.location = location
        self.paths = paths
        self.record = record
        self.token = record["token"]
        self.state = record.get("state", "starting")
        self.clients = set()
        self.documents = {}
        self.diagnostics = {}
        self.document_lock = asyncio.Lock()
        self.shutdown_event = asyncio.Event()
        self.server: LanguageServerProcess | None = None
        self.initializing = None
        self.capabilities = None
        self.listener = None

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
            "server": self.record.get("server"),
            "server_pid": self.record.get("server_pid"),
            "server_process_started_at": self.record.get("server_process_started_at"),
            "capabilities": self.capabilities,
            "project": str(self.location.root),
            "language": self.location.language,
            "state": self.state,
            "endpoint": self.record.get("endpoint"),
        }

    async def run(self):
        try:
            with StartLock(self.paths):
                record = read_record(self.paths)
                if not self._identity_matches(record):
                    return
                self.record = record
                self.state = record.get("state", "starting")
                if self.state == "stopping":
                    return
                self.listener = await asyncio.start_server(
                    self._handle_client, host="127.0.0.1", port=0
                )
                port = self.listener.sockets[0].getsockname()[1]
                self._update_record(endpoint=f"127.0.0.1:{port}", state="starting")
                if self.shutdown_event.is_set():
                    return

            initialize_task = asyncio.create_task(self._initialize())
            shutdown_task = asyncio.create_task(self.shutdown_event.wait())
            done, _ = await asyncio.wait(
                {initialize_task, shutdown_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if shutdown_task in done and not initialize_task.done():
                initialize_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await initialize_task
                return
            try:
                server = initialize_task.result()
            except LSPError as error:
                self.state = "failed"
                self._update_record(state="failed", error=error.as_dict())
                return
            self.server = server
            self.initializing = None
            self.state = "ready"
            self._update_record(state="ready")
            if self.shutdown_event.is_set():
                await server.stop(graceful=True)
                return

            exit_task = asyncio.create_task(server.exit_event.wait())
            done, _ = await asyncio.wait(
                {shutdown_task, exit_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if exit_task in done and server.exit_event.is_set():
                exit_code = server.process.returncode
                self.state = "exited"
                self._update_record(state="exited", exit=exit_code)
                await self._broadcast_event(
                    "server_exit", {"exit": exit_code}, "server_exit"
                )
                return
            await server.stop(graceful=True)
            self.state = "stopping"
            self._update_record(state="stopping")
        finally:
            if self.initializing is not None:
                with contextlib.suppress(Exception):
                    await self.initializing.stop(graceful=False)
            if self.server is not None and self.server.process.returncode is None:
                with contextlib.suppress(Exception):
                    await self.server.stop(graceful=False)
            if self.listener is not None:
                self.listener.close()
                await self.listener.wait_closed()
            for client in list(self.clients):
                client.writer.close()
            self.clients.clear()
            remove_record_if_identity(self.paths, self.pid, self.started_at)

    async def _initialize(self):
        last_error = None
        root_uri = path_to_file_uri(self.location.root)
        for candidate in self.location.candidates:
            if self.shutdown_event.is_set():
                raise LSPError("daemon stopped before initialization completed")
            process = LanguageServerProcess(
                candidate,
                self.location.root,
                self.paths.server_log,
                self._on_notification,
                self._on_server_request,
                self._on_server_exit,
            )
            self.initializing = process
            self._update_record(
                server=candidate.name,
                server_pid=None,
                server_process_started_at=None,
                error=None,
            )
            try:
                await process.start()
            except OSError as error:
                last_error = LSPError(
                    f"cannot start {candidate.name}: {error}",
                    data={"server": candidate.name},
                )
                self.initializing = None
                continue
            self._update_record(
                server_pid=process.pid,
                server_process_started_at=process.process_started_at,
            )
            try:
                self.capabilities = await process.request(
                    "initialize",
                    {
                        "processId": None,
                        "rootUri": root_uri,
                        "capabilities": CLIENT_CAPABILITIES,
                        "workspaceFolders": [
                            {"uri": root_uri, "name": self.location.root.name}
                        ],
                    },
                )
                await process.notify("initialized", {})
            except asyncio.CancelledError:
                await process.stop(graceful=False)
                raise
            except LSPError as error:
                last_error = error
                await process.stop(graceful=False)
                self._update_record(server_pid=None, server_process_started_at=None)
                self.initializing = None
                continue
            process.initialized = True
            self._update_record(
                server_pid=process.pid,
                server_process_started_at=process.process_started_at,
            )
            return process
        message = "no language-server candidate could initialize"
        if last_error is not None:
            message = f"{message}: {last_error.message}"
        raise LSPError(message, data=last_error.as_dict() if last_error else None)

    async def _send(self, client, message):
        if client.writer.is_closing():
            return
        try:
            async with client.write_lock:
                client.writer.write(json_line(message))
                await client.writer.drain()
        except (ConnectionError, OSError):
            client.writer.close()

    async def _handle_client(self, reader, writer):
        client = Client(writer)
        lines = JsonLineReader(reader)
        try:
            first = parse_json_line(await lines.readline())
            if first.get("type") != "hello":
                raise ProtocolError("the first daemon message must be hello", -32600)
            if first.get("protocol") != PROTOCOL_VERSION:
                raise ProtocolError("unsupported daemon protocol", -32020)
            token = first.get("token")
            if not isinstance(token, str) or not hmac.compare_digest(token, self.token):
                raise ProtocolError("invalid daemon token", -32003)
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
        except LSPError as error:
            with contextlib.suppress(Exception):
                await self._send(client, {"type": "error", "error": error.as_dict()})
        finally:
            self.clients.discard(client)
            for task in list(client.tasks):
                task.cancel()
            if client.tasks:
                await asyncio.gather(*client.tasks, return_exceptions=True)
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def _dispatch(self, client, message):
        kind = message.get("type")
        if kind == "sync":
            await self._sync_message(client, message)
        elif kind == "request":
            await self._request_message(client, message)
        elif kind == "notify":
            await self._notify_message(client, message)
        elif kind == "subscribe":
            await self._subscribe(client, message)
        elif kind == "server_response":
            await self._server_response(message)
        elif kind == "shutdown":
            await self._send(client, {"type": "event", "event": "shutdown"})
            self.shutdown_event.set()
            return False
        else:
            raise ProtocolError(f"unknown daemon message type: {kind}", -32600)
        return True

    async def _sync_message(self, client, message):
        try:
            uri = message.get("uri")
            text = message.get("text")
            language_id = message.get("language_id")
            if not isinstance(uri, str) or not uri or not isinstance(text, str):
                raise ProtocolError("sync requires uri and text strings", -32602)
            if language_id is not None and not isinstance(language_id, str):
                raise ProtocolError("sync language_id must be a string", -32602)
            version = await self._sync_document(uri, language_id, text)
            response = {"type": "synced", "uri": uri, "version": version}
            if "id" in message:
                response["id"] = message["id"]
            await self._send(client, response)
        except LSPError as error:
            response = {"type": "error", "error": error.as_dict()}
            if "id" in message:
                response["id"] = message["id"]
            await self._send(client, response)

    async def _sync_document(self, uri, language_id, text):
        if not isinstance(uri, str) or not uri or not isinstance(text, str):
            raise ProtocolError("sync requires uri and text strings", -32602)
        if self.server is None or self.state != "ready":
            raise LSPError("the language server is not ready", NOT_READY)
        async with self.document_lock:
            return await self._sync_document_locked(uri, language_id, text)

    async def _sync_document_locked(self, uri, language_id, text):
        server = self.server
        if server is None:
            raise LSPError("the language server is not ready", NOT_READY)
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        document = self.documents.get(uri)
        if document is not None and document.digest == digest:
            return document.version
        if document is None:
            if not language_id:
                raise ProtocolError("a new document requires language_id", -32602)
            document = Document(text, digest, 1, language_id)
            self.documents[uri] = document
            await server.notify(
                "textDocument/didOpen",
                {
                    "textDocument": {
                        "uri": uri,
                        "languageId": language_id,
                        "version": 1,
                        "text": text,
                    }
                },
            )
            return document.version
        document.text = text
        document.digest = digest
        document.version += 1
        if language_id:
            document.language_id = language_id
        await server.notify(
            "textDocument/didChange",
            {
                "textDocument": {"uri": uri, "version": document.version},
                "contentChanges": [{"text": text}],
            },
        )
        return document.version

    async def _request_message(self, client, message):
        request_id = message.get("id")
        method = message.get("method")
        if not isinstance(method, str) or not method:
            raise ProtocolError("request requires a method", -32602)
        if isinstance(request_id, (dict, list)) or request_id is None:
            raise ProtocolError("request requires a scalar id", -32602)
        task = asyncio.create_task(
            self._forward_request(client, request_id, method, message.get("params"))
        )
        client.tasks.add(task)
        task.add_done_callback(client.tasks.discard)

    async def _forward_request(self, client, request_id, method, params):
        try:
            if method == "gongga/diagnostics":
                result = list(self.diagnostics.values())
            elif method == "gongga/status":
                result = self._hello()
            elif method == "initialize":
                if self.capabilities is None:
                    raise LSPError("the language server is not ready", NOT_READY)
                result = self.capabilities
            elif method == "shutdown":
                result = None
            else:
                if self.server is None or self.state != "ready":
                    raise LSPError("the language server is not ready", NOT_READY)
                try:
                    result = await self.server.request(method, params)
                except LSPError as error:
                    if error.code != -32801:
                        raise
                    uri = next(unique_file_uris(params), None)
                    if uri is None:
                        raise
                    await self._refresh_document(uri)
                    result = await self.server.request(method, params)
            await self._send(
                client, {"type": "response", "id": request_id, "result": result}
            )
        except LSPError as error:
            await self._send(
                client, {"type": "response", "id": request_id, "error": error.as_dict()}
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            LOGGER.exception("client request failed")
            await self._send(
                client,
                {
                    "type": "response",
                    "id": request_id,
                    "error": {"code": -32603, "message": str(error)},
                },
            )

    async def _refresh_document(self, uri):
        async with self.document_lock:
            document = self.documents.get(uri)
            if document is None:
                raise LSPError(f"document is not open: {uri}", -32602)
            server = self.server
            if server is None:
                raise LSPError("the language server is not ready", NOT_READY)
            document.version += 1
            await server.notify(
                "textDocument/didChange",
                {
                    "textDocument": {"uri": uri, "version": document.version},
                    "contentChanges": [{"text": document.text}],
                },
            )

    async def _notify_message(self, client, message):
        method = message.get("method")
        if not isinstance(method, str) or not method:
            raise ProtocolError("notify requires a method", -32602)
        params = message.get("params")
        if method in {"initialized", "exit"}:
            return
        if method == "textDocument/didOpen":
            if not isinstance(params, dict) or not isinstance(
                params.get("textDocument"), dict
            ):
                raise ProtocolError("invalid didOpen params", -32602)
            document = params["textDocument"]
            await self._sync_document(
                document.get("uri"), document.get("languageId"), document.get("text")
            )
        elif method == "textDocument/didChange":
            if not isinstance(params, dict) or not isinstance(
                params.get("textDocument"), dict
            ):
                raise ProtocolError("invalid didChange params", -32602)
            uri = params["textDocument"].get("uri")
            async with self.document_lock:
                document = self.documents.get(uri)
                if document is None:
                    raise ProtocolError("didChange names an unopened document", -32602)
                text = apply_content_changes(
                    document.text, params.get("contentChanges")
                )
                await self._sync_document_locked(uri, document.language_id, text)
        elif method == "textDocument/didClose":
            if not isinstance(params, dict) or not isinstance(
                params.get("textDocument"), dict
            ):
                raise ProtocolError("invalid didClose params", -32602)
            uri = params["textDocument"].get("uri")
            async with self.document_lock:
                self.documents.pop(uri, None)
                if self.server is not None and self.state == "ready":
                    await self.server.notify(method, params)
        else:
            if self.server is None or self.state != "ready":
                raise LSPError("the language server is not ready", NOT_READY)
            await self.server.notify(method, params)

    async def _subscribe(self, client, message):
        events = message.get("events")
        if not isinstance(events, list) or not all(
            isinstance(event, str) for event in events
        ):
            raise ProtocolError("subscribe events must be a string list", -32602)
        client.subscriptions.update(events)
        if "diagnostics" in client.subscriptions or "*" in client.subscriptions:
            for params in list(self.diagnostics.values()):
                await self._send(
                    client,
                    {
                        "type": "notification",
                        "method": "textDocument/publishDiagnostics",
                        "params": params,
                    },
                )

    async def _server_response(self, message):
        if self.server is None:
            raise LSPError("the language server is not ready", NOT_READY)
        request_id = message.get("id")
        if request_id is None:
            raise ProtocolError("server_response requires an id", -32602)
        await self.server.respond(
            request_id, message.get("result"), message.get("error")
        )

    async def _on_notification(self, process, message):
        if process is not self.initializing and process is not self.server:
            return
        method = message.get("method")
        params = message.get("params")
        if method == "textDocument/publishDiagnostics" and isinstance(params, dict):
            uri = params.get("uri")
            if isinstance(uri, str):
                self.diagnostics[uri] = params
        for client in list(self.clients):
            wanted = "*" in client.subscriptions
            if method == "textDocument/publishDiagnostics":
                wanted = wanted or "diagnostics" in client.subscriptions
            elif method != "textDocument/publishDiagnostics":
                wanted = "*" in client.subscriptions
            if wanted:
                await self._send(
                    client,
                    {"type": "notification", "method": method, "params": params},
                )

    async def _on_server_request(self, process, message):
        if process is not self.initializing and process is not self.server:
            await process.respond(message.get("id"), None)
            return
        delivered = False
        for client in list(self.clients):
            if "*" in client.subscriptions:
                delivered = True
                await self._send(
                    client,
                    {
                        "type": "server_request",
                        "id": message.get("id"),
                        "method": message.get("method"),
                        "params": message.get("params"),
                    },
                )
        if not delivered:
            await process.respond(message.get("id"), None)

    async def _on_server_exit(self, process, exit_code):
        if process is self.initializing:
            self.initializing = None

    async def _broadcast_event(self, event, params, subscription):
        for client in list(self.clients):
            if "*" in client.subscriptions or subscription in client.subscriptions:
                await self._send(client, {"type": "event", "event": event, **params})


async def _run(location, paths, record):
    daemon = Daemon(location, paths, record)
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
    parser = argparse.ArgumentParser(prog="uv run --no-project python -m gongga_lsp.daemon")
    parser.add_argument("--project", required=True)
    parser.add_argument("--language", required=True)
    parser.add_argument("--registry", required=True)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    location = locate_project(args.project, args.language, registry_path=args.registry)
    paths = paths_for(location.root, location.language)
    record = read_record(paths)
    if record is None:
        raise LSPError("daemon registry record is missing")
    try:
        asyncio.run(_run(location, paths, record))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
