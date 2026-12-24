"""JSON-lines wire encoding for the device daemon protocol.

The protocol version is independent of Gongga's content protocol. Every client
message except `hello` is sent only after a verified `hello` handshake. Client
messages: `hello`, `create`, `attach`, `lease`, `request`, `subscribe`,
`shutdown`. Daemon messages: `hello`, `response` (matching `id`), and pushed
`event` notifications.
"""

import json

from .errors import ProtocolError

PROTOCOL_VERSION = 1


def json_line(message):
    """Encode one daemon protocol message as one UTF-8 JSON line."""
    return (
        json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"
    ).encode("utf-8")


class JsonLineReader:
    """Read JSON lines without asyncio StreamReader's default line-size ceiling."""

    def __init__(self, reader):
        self.reader = reader
        self.buffer = bytearray()

    async def readline(self):
        while True:
            newline = self.buffer.find(b"\n")
            if newline >= 0:
                line = bytes(self.buffer[: newline + 1])
                del self.buffer[: newline + 1]
                return line
            chunk = await self.reader.read(65536)
            if not chunk:
                if self.buffer:
                    line = bytes(self.buffer)
                    self.buffer.clear()
                    return line
                return b""
            self.buffer.extend(chunk)


def parse_json_line(line):
    try:
        message = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ProtocolError(f"invalid JSON message: {error}", -32700) from error
    if not isinstance(message, dict):
        raise ProtocolError("a protocol message must be a JSON object", -32600)
    return message
