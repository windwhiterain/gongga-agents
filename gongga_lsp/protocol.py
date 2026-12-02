"""Wire encodings for the JSON-lines daemon and Content-Length LSP stdio."""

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


def lsp_frame(message):
    """Encode one LSP message with its standard Content-Length header."""
    body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body


async def read_lsp_frame(reader):
    """Read one LSP message from an asynchronous byte stream."""
    headers = {}
    while True:
        try:
            line = await reader.readuntil(b"\r\n")
        except Exception as error:
            raise ProtocolError(f"cannot read LSP header: {error}", -32700) from error
        if line == b"\r\n":
            break
        try:
            name, value = line[:-2].decode("ascii").split(":", 1)
        except (UnicodeDecodeError, ValueError) as error:
            raise ProtocolError(f"invalid LSP header: {line!r}", -32700) from error
        headers[name.strip().lower()] = value.strip()
    try:
        length = int(headers["content-length"])
    except (KeyError, ValueError) as error:
        raise ProtocolError("missing or invalid Content-Length", -32700) from error
    if length < 0:
        raise ProtocolError("negative Content-Length", -32700)
    body = await reader.readexactly(length)
    try:
        message = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ProtocolError(f"invalid LSP JSON: {error}", -32700) from error
    if not isinstance(message, dict):
        raise ProtocolError("an LSP message must be a JSON object", -32600)
    return message
