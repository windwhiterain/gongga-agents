"""A stdio LSP facade that attaches an IDE to the shared daemon."""

import asyncio
import sys
import threading
from io import BufferedReader
from typing import cast

from .client import AsyncLSPClient
from .errors import LSPError
from .protocol import lsp_frame, read_lsp_frame


async def _write_stdout(message):
    sys.stdout.buffer.write(lsp_frame(message))
    sys.stdout.buffer.flush()


async def _forward_request(client, pending, request_id, method, params):
    try:
        result = await client.request(method, params)
        await _write_stdout({"jsonrpc": "2.0", "id": request_id, "result": result})
    except LSPError as error:
        await _write_stdout(
            {"jsonrpc": "2.0", "id": request_id, "error": error.as_dict()}
        )
    finally:
        pending.pop(request_id, None)


async def _stdin_loop(client, reader, pending):
    tasks = set()
    try:
        while True:
            message = await read_lsp_frame(reader)
            if "method" in message and "id" in message:
                request_id = message["id"]
                if isinstance(request_id, (dict, list)) or request_id is None:
                    continue
                task = asyncio.create_task(
                    _forward_request(
                        client,
                        pending,
                        request_id,
                        message["method"],
                        message.get("params"),
                    )
                )
                pending[request_id] = task
                tasks.add(task)
                task.add_done_callback(tasks.discard)
            elif "method" in message:
                await client.notify(message["method"], message.get("params"))
                if message["method"] == "exit":
                    return
            elif "id" in message:
                await client.respond_to_server(
                    message["id"], message.get("result"), message.get("error")
                )
    except (asyncio.IncompleteReadError, LSPError):
        return
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


async def _stdout_loop(client):
    while True:
        message = await client.messages.get()
        kind = message.get("type")
        if kind == "notification":
            await _write_stdout(
                {
                    "jsonrpc": "2.0",
                    "method": message.get("method"),
                    "params": message.get("params"),
                }
            )
        elif kind == "server_request":
            await _write_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": message.get("id"),
                    "method": message.get("method"),
                    "params": message.get("params"),
                }
            )
        elif kind == "event" and message.get("event") == "server_exit":
            await _write_stdout({"jsonrpc": "2.0", "method": "exit", "params": None})
            return message.get("exit", 1)
        elif kind == "closed":
            return 1


async def run_proxy(project, language, cwd=None):
    client = await AsyncLSPClient.open(project, language, cwd, create=True)
    await client.subscribe(["*"])
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()

    stream = cast(BufferedReader, sys.stdin.buffer)

    def pump_stdin():
        try:
            while True:
                chunk = stream.read1(65536)
                if not chunk:
                    loop.call_soon_threadsafe(reader.feed_eof)
                    return
                loop.call_soon_threadsafe(reader.feed_data, chunk)
        except (OSError, RuntimeError):
            return

    threading.Thread(target=pump_stdin, daemon=True).start()
    pending = {}
    stdin_task = asyncio.create_task(_stdin_loop(client, reader, pending))
    stdout_task = asyncio.create_task(_stdout_loop(client))
    try:
        done, _ = await asyncio.wait(
            {stdin_task, stdout_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if stdout_task in done:
            return stdout_task.result() or 0
        return 0
    finally:
        for task in (stdin_task, stdout_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(stdin_task, stdout_task, return_exceptions=True)
        await client.close()


def main(project, language, cwd=None):
    try:
        return asyncio.run(run_proxy(project, language, cwd))
    except KeyboardInterrupt:
        return 130
