"""The gongga-device command-line interface for harnesses and operators."""

import argparse
import asyncio
import json
import sys

from .client import AsyncDeviceClient, SyncDeviceClient, wait_closed, wait_ready
from .errors import DeviceError
from .manager import submit_close, submit_create, terminate


def _print_json(value, stream=None):
    stream = stream or sys.stdout
    stream.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    stream.flush()


def _parse_json(value, label):
    try:
        return json.loads(value)
    except json.JSONDecodeError as error:
        raise DeviceError(f"invalid {label} JSON: {error}", -32602) from error


def _create(args):
    record = submit_create(args.device, args.adapter)
    if args.wait_ready:
        record = asyncio.run(wait_ready(args.device))
    _print_json(record)
    return 0


def _close(args):
    record = terminate(args.device) if args.force else submit_close(args.device)
    if args.wait_closed:
        record = asyncio.run(wait_closed(args.device))
    _print_json(record)
    return 0


def _wait_ready(args):
    _print_json(asyncio.run(wait_ready(args.device)))
    return 0


def _wait_closed(args):
    _print_json(asyncio.run(wait_closed(args.device)))
    return 0


def _attach(args):
    with SyncDeviceClient.open(args.device, create=False) as client:
        _print_json(client.attach())
    return 0


def _lease(args):
    with SyncDeviceClient.open(args.device, create=False) as client:
        if args.action == "acquire":
            metadata = _parse_json(args.metadata, "metadata") if args.metadata else None
            result = client.acquire_lease(metadata)
        else:
            result = client.release_lease(args.token)
    _print_json(result)
    return 0


def _request(args):
    params = _parse_json(args.params, "params") if args.params is not None else {}
    with SyncDeviceClient.open(args.device, create=False) as client:
        result = client.request(args.method, params, lease_token=args.lease_token)
    _print_json(result)
    return 0


async def _subscribe_stream(args):
    client = await AsyncDeviceClient.open(
        args.device, client_label="gongga-device-subscribe", create=False
    )
    try:
        await client.subscribe(args.events)
        while True:
            message = await client.next_event()
            if message.get("type") == "closed":
                return 0
            sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    finally:
        await client.close()


def _subscribe(args):
    try:
        return asyncio.run(_subscribe_stream(args))
    except KeyboardInterrupt:
        return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="gongga-device")
    parser.add_argument("--version", action="version", version="gongga-device 0.1.0")
    commands = parser.add_subparsers(dest="command", required=True)

    create = commands.add_parser("create", help="spawn or attach without waiting")
    create.add_argument("--device", required=True)
    create.add_argument("--adapter")
    create.add_argument("--wait-ready", action="store_true")
    create.set_defaults(function=_create)

    close = commands.add_parser("close", help="signal the daemon without waiting")
    close.add_argument("--device", required=True)
    close.add_argument("--wait-closed", action="store_true")
    close.add_argument("--force", action="store_true")
    close.set_defaults(function=_close)

    wait_ready_command = commands.add_parser(
        "wait-ready", help="wait for adapter startup"
    )
    wait_ready_command.add_argument("--device", required=True)
    wait_ready_command.set_defaults(function=_wait_ready)

    wait_closed_command = commands.add_parser(
        "wait-closed", help="wait for the recorded daemon identity to exit"
    )
    wait_closed_command.add_argument("--device", required=True)
    wait_closed_command.set_defaults(function=_wait_closed)

    attach = commands.add_parser("attach", help="read retained state and lease view")
    attach.add_argument("--device", required=True)
    attach.set_defaults(function=_attach)

    lease = commands.add_parser("lease", help="acquire or release the write lease")
    lease.add_argument("--device", required=True)
    lease.add_argument("action", choices=["acquire", "release"])
    lease.add_argument("--metadata")
    lease.add_argument("--token")
    lease.set_defaults(function=_lease)

    request = commands.add_parser("request", help="send one device request")
    request.add_argument("--device", required=True)
    request.add_argument("method")
    request.add_argument("params", nargs="?")
    request.add_argument("--lease-token")
    request.set_defaults(function=_request)

    subscribe = commands.add_parser(
        "subscribe", help="stream matching events as JSON lines until closed"
    )
    subscribe.add_argument("--device", required=True)
    subscribe.add_argument("events", nargs="*", default=["*"])
    subscribe.set_defaults(function=_subscribe)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.function(args)
    except DeviceError as error:
        _print_json({"error": error.as_dict()}, sys.stderr)
        return 1
    except BrokenPipeError:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
