"""One language-server child, its LSP framing, and response demultiplexing."""

import asyncio
import logging
import os
import subprocess
from typing import Any

from .errors import LSPError, ProtocolError, ServerExited
from .process import process_started_at
from .protocol import lsp_frame, read_lsp_frame

LOGGER = logging.getLogger(__name__)


class LanguageServerProcess:
    def __init__(self, candidate, cwd, log_path, on_notification, on_request, on_exit):
        self.candidate = candidate
        self.cwd = cwd
        self.log_path = log_path
        self.on_notification = on_notification
        self.on_request = on_request
        self.on_exit = on_exit
        self.process: asyncio.subprocess.Process | None = None
        self.pid = None
        self.process_started_at = None
        self.initialized = False
        self.exit_event = asyncio.Event()
        self._write_lock = asyncio.Lock()
        self._next_id = 0
        self._pending = {}
        self._reader_task = None
        self._log = None

    async def start(self):
        self._log = open(self.log_path, "ab", buffering=0)
        options: dict[str, Any] = {}
        if os.name == "nt":
            options["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            self.process = await asyncio.create_subprocess_exec(
                *self.candidate.command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=self._log,
                cwd=self.cwd,
                **options,
            )
        except Exception:
            self._log.close()
            self._log = None
            raise
        self.pid = self.process.pid
        self.process_started_at = process_started_at(self.pid)
        self._reader_task = asyncio.create_task(self._read_loop())

    async def _write(self, message):
        if self.process is None or self.process.stdin is None:
            raise ServerExited("the language server is not running")
        if self.process.returncode is not None or self.exit_event.is_set():
            raise ServerExited()
        async with self._write_lock:
            self.process.stdin.write(lsp_frame(message))
            await self.process.stdin.drain()

    async def request(self, method, params):
        if self.process is None or self.process.returncode is not None:
            raise ServerExited()
        self._next_id += 1
        request_id = self._next_id
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._write(
                {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
            )
            return await future
        finally:
            self._pending.pop(request_id, None)

    async def notify(self, method, params):
        await self._write({"jsonrpc": "2.0", "method": method, "params": params})

    async def respond(self, request_id, result=None, error=None):
        message = {"jsonrpc": "2.0", "id": request_id}
        if error is None:
            message["result"] = result
        else:
            message["error"] = error
        await self._write(message)

    async def _read_loop(self):
        process = self.process
        if process is None:
            raise ServerExited("the language server is not running")
        exit_code = None
        try:
            while True:
                try:
                    message = await read_lsp_frame(process.stdout)
                except (asyncio.IncompleteReadError, ProtocolError) as error:
                    if isinstance(error, ProtocolError):
                        LOGGER.warning("language server framing failure: %s", error)
                    break
                if "method" in message and "id" in message:
                    try:
                        await self.on_request(self, message)
                    except Exception:
                        LOGGER.exception("cannot forward a language-server request")
                    continue
                if "id" in message:
                    future = self._pending.pop(message["id"], None)
                    if future is not None and not future.done():
                        if "error" in message:
                            error = message["error"]
                            future.set_exception(
                                LSPError(
                                    error.get(
                                        "message", "language-server request failed"
                                    ),
                                    error.get("code", -32603),
                                    error.get("data"),
                                )
                            )
                        else:
                            future.set_result(message.get("result"))
                    continue
                if "method" in message:
                    try:
                        await self.on_notification(self, message)
                    except Exception:
                        LOGGER.exception(
                            "cannot forward a language-server notification"
                        )
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            exit_code = await process.wait()
            error = ServerExited(
                f"the language server exited with code {exit_code}",
                data={"exit": exit_code},
            )
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(error)
            self._pending.clear()
            self.exit_event.set()
            try:
                await self.on_exit(self, exit_code)
            except Exception:
                LOGGER.exception("cannot handle language-server exit")
            if self._log is not None:
                self._log.close()
                self._log = None

    async def stop(self, graceful):
        if self.process is None:
            return
        if graceful and self.initialized and self.process.returncode is None:
            try:
                await self.request("shutdown", None)
            except LSPError:
                pass
            try:
                await self.notify("exit", None)
            except LSPError:
                pass
        elif self.process.returncode is None:
            try:
                self.process.kill()
            except ProcessLookupError:
                pass
        if self.process.stdin is not None:
            try:
                self.process.stdin.close()
            except (BrokenPipeError, ConnectionResetError):
                pass
        if self._reader_task is not None:
            await self._reader_task
        else:
            await self.process.wait()
