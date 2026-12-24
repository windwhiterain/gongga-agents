"""File-URI handling and request document synchronization."""

import os
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname  # ty: ignore[deprecated]  # Windows file-URI decoding retained

from .errors import LSPError


def file_uri_to_path(uri):
    if not isinstance(uri, str):
        raise LSPError("document URI must be a string", -32602)
    parsed = urlsplit(uri)
    if parsed.scheme != "file" or parsed.netloc not in {"", "localhost"}:
        raise LSPError(f"not a local file URI: {uri}", -32602)
    decoded = url2pathname(parsed.path)  # ty: ignore[deprecated]  # Windows file-URI decoding retained
    if (
        os.name == "nt"
        and len(decoded) > 2
        and decoded[0] in "/\\"
        and decoded[2] == ":"
    ):
        decoded = decoded[1:]
    path = Path(decoded)
    if not path.is_absolute():
        raise LSPError(f"file URI is not absolute: {uri}", -32602)
    return path.resolve()


def path_to_file_uri(path):
    uri = Path(path).resolve().as_uri()
    if os.name == "nt" and uri.startswith("file:///"):
        tail = uri[len("file:///") :]
        if len(tail) > 1 and tail[1] == ":":
            return "file:///" + tail[0] + "%3A" + tail[2:]
    return uri


def read_document(uri):
    path = file_uri_to_path(uri)
    try:
        data = path.read_bytes()
    except OSError as error:
        raise LSPError(f"cannot read {path}: {error}") from error
    try:
        return path, data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise LSPError(f"{path} is not UTF-8: {error}") from error


def iter_file_uris(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from iter_file_uris(item)
    elif isinstance(value, list):
        for item in value:
            yield from iter_file_uris(item)
    elif isinstance(value, str):
        parsed = urlsplit(value)
        if parsed.scheme == "file" and parsed.netloc in {"", "localhost"}:
            yield value


def unique_file_uris(value):
    seen = set()
    for uri in iter_file_uris(value):
        key = os.path.normcase(str(file_uri_to_path(uri)))
        if key in seen:
            continue
        seen.add(key)
        yield uri


async def sync_file_uris(client, value):
    synced = []
    for uri in unique_file_uris(value):
        _, text = read_document(uri)
        await client.sync(uri, text, client.location.language_id)
        synced.append(uri)
    return synced
