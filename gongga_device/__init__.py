"""Standalone, shared device daemon client and lifecycle API."""

from .adapter import AdapterContext, ResourceAdapter
from .client import (
    AsyncDeviceClient,
    SyncDeviceClient,
    request,
    wait_closed,
    wait_ready,
)
from .errors import DaemonExited, DeviceError, ProtocolError
from .manager import submit_close, submit_create, terminate

__all__ = [
    "AdapterContext",
    "AsyncDeviceClient",
    "DaemonExited",
    "DeviceError",
    "ProtocolError",
    "ResourceAdapter",
    "SyncDeviceClient",
    "request",
    "submit_close",
    "submit_create",
    "terminate",
    "wait_closed",
    "wait_ready",
]
