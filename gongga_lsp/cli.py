"""The gongga-lsp command-line interface."""

import argparse
import asyncio
import json
import sys
from pathlib import Path

from .client import SyncLSPClient, wait_closed, wait_ready
from .documents import path_to_file_uri
from .errors import LSPError
from .manager import submit_close, submit_create, terminate
from .proxy import main as proxy_main


def _print_json(value, stream=None):
    stream = stream or sys.stdout
    stream.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    stream.flush()


def _create(args):
    record = submit_create(args.project, args.language, args.cwd)
    if args.wait_ready:
        if record.get("state") == "stopping":
            asyncio.run(wait_closed(args.project, args.language, args.cwd))
            record = submit_create(args.project, args.language, args.cwd)
        record = asyncio.run(wait_ready(args.project, args.language, args.cwd))
    _print_json(record)
    return 0


def _close(args):
    record = (
        terminate(args.project, args.language, args.cwd)
        if args.force
        else submit_close(args.project, args.language, args.cwd)
    )
    if args.wait_closed:
        record = asyncio.run(wait_closed(args.project, args.language, args.cwd))
    _print_json(record)
    return 0


def _wait_ready(args):
    _print_json(asyncio.run(wait_ready(args.project, args.language, args.cwd)))
    return 0


def _wait_closed(args):
    _print_json(asyncio.run(wait_closed(args.project, args.language, args.cwd)))
    return 0


def _rename_uri(args, project_root):
    if args.uri is not None:
        return args.uri
    base = Path(args.cwd).expanduser().resolve() if args.cwd else project_root
    path = Path(args.path).expanduser()
    if not path.is_absolute():
        path = base / path
    return path_to_file_uri(path)


def _rename(args):
    with SyncLSPClient.open(
        args.project, args.language, args.cwd, create=True
    ) as client:
        result = client.rename(
            _rename_uri(args, client.location.root),
            args.line,
            args.new_name,
            at=args.at,
            column=args.column,
        )
    _print_json(result)
    return 0


def _request(args):
    try:
        params = json.loads(args.params) if args.params is not None else {}
    except json.JSONDecodeError as error:
        raise LSPError(f"invalid params JSON: {error}", -32602) from error
    with SyncLSPClient.open(
        args.project, args.language, args.cwd, create=True
    ) as client:
        client.sync_file_uris(params)
        result = client.request(args.method, params)
    _print_json(result)
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="gongga-lsp")
    parser.add_argument("--version", action="version", version="gongga-lsp 0.1.0")
    commands = parser.add_subparsers(dest="command", required=True)

    create = commands.add_parser("create", help="spawn or attach without waiting")
    create.add_argument("--project", required=True)
    create.add_argument("--language", required=True)
    create.add_argument("--cwd")
    create.add_argument("--wait-ready", action="store_true")
    create.set_defaults(function=_create)

    close = commands.add_parser("close", help="signal the daemon without waiting")
    close.add_argument("--project", required=True)
    close.add_argument("--language", required=True)
    close.add_argument("--cwd")
    close.add_argument("--wait-closed", action="store_true")
    close.add_argument("--force", action="store_true")
    close.set_defaults(function=_close)

    wait_ready_command = commands.add_parser(
        "wait-ready", help="wait for language-server initialization"
    )
    wait_ready_command.add_argument("--project", required=True)
    wait_ready_command.add_argument("--language", required=True)
    wait_ready_command.add_argument("--cwd")
    wait_ready_command.set_defaults(function=_wait_ready)

    wait_closed_command = commands.add_parser(
        "wait-closed", help="wait for the recorded daemon identity to exit"
    )
    wait_closed_command.add_argument("--project", required=True)
    wait_closed_command.add_argument("--language", required=True)
    wait_closed_command.add_argument("--cwd")
    wait_closed_command.set_defaults(function=_wait_closed)

    rename_command = commands.add_parser(
        "rename", help="rename a symbol and apply its WorkspaceEdit"
    )
    rename_command.add_argument("--project", required=True)
    rename_command.add_argument("--language", required=True)
    rename_command.add_argument("--cwd")
    rename_source = rename_command.add_mutually_exclusive_group(required=True)
    rename_source.add_argument("--path")
    rename_source.add_argument("--uri")
    rename_command.add_argument("--line", required=True, type=int)
    rename_position = rename_command.add_mutually_exclusive_group(required=True)
    rename_position.add_argument("--at")
    rename_position.add_argument("--column", type=int)
    rename_command.add_argument("--new-name", required=True)
    rename_command.set_defaults(function=_rename)

    request = commands.add_parser(
        "request", help="wait for readiness and send one LSP request"
    )
    request.add_argument("--project", required=True)
    request.add_argument("--language", required=True)
    request.add_argument("--cwd")
    request.add_argument("method")
    request.add_argument("params", nargs="?")
    request.set_defaults(function=_request)

    proxy = commands.add_parser("proxy", help="serve an IDE over stdio")
    proxy.add_argument("--project", required=True)
    proxy.add_argument("--language", required=True)
    proxy.add_argument("--cwd")
    proxy.set_defaults(
        function=lambda args: proxy_main(args.project, args.language, args.cwd)
    )
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.function(args)
    except LSPError as error:
        _print_json({"error": error.as_dict()}, sys.stderr)
        return 1
    except BrokenPipeError:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
