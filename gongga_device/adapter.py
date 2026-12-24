"""Resource adapter contract and explicit adapter loading for device daemons."""

import importlib
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from .errors import DeviceError

EventEmitter = Callable[[str, dict | None], Awaitable[None]]

BUILTIN_ADAPTERS = {
    "counter": "gongga_device.counter:CounterAdapter",
}


@dataclass(frozen=True)
class AdapterContext:
    """The per-request caller facts supplied by the daemon to an adapter."""

    client_id: int
    client_label: str
    lease_token: str | None
    lease: dict


class ResourceAdapter(ABC):
    """One machine resource owned by a single device daemon process.

    Lifecycle contract: `start` is awaited once before the daemon becomes ready;
    `close` is awaited once on daemon shutdown. `snapshot` returns the retained
    current view for late-attaching clients without side effects. `requires_lease`
    must classify every method explicitly so protected writes can never run
    without the lease checked by the daemon. `handle` runs under the daemon's
    single ordered resource lock.
    """

    @abstractmethod
    async def start(self, emit: EventEmitter) -> None:
        """Open the native resource and subscribe to its events via emit."""

    async def close(self) -> None:
        """Release native resources owned by this adapter."""

    async def create(self, params: dict) -> dict:
        """Idempotently ensure the resource exists and return its state."""
        return self.snapshot()

    @abstractmethod
    def snapshot(self) -> dict:
        """Return the retained current view for a late-attaching client."""

    @abstractmethod
    def requires_lease(self, method: str, params: dict) -> bool:
        """Return whether this method writes to the protected resource."""

    @abstractmethod
    async def handle(self, method: str, params: dict, context: AdapterContext) -> Any:
        """Perform one resource method and return its JSON-serializable result."""


def load_adapter(spec: str) -> ResourceAdapter:
    """Load an adapter from a builtin name or an explicit module:attribute path."""
    if not isinstance(spec, str) or not spec:
        raise DeviceError("adapter spec must be a non-empty string", -32602)
    target = BUILTIN_ADAPTERS.get(spec, spec)
    if ":" not in target:
        raise DeviceError(
            f"unknown adapter {spec!r}; expected a module:attribute path", -32602
        )
    module_name, attribute = target.split(":", 1)
    try:
        module = importlib.import_module(module_name)
        factory = getattr(module, attribute)
    except (ImportError, AttributeError) as error:
        raise DeviceError(f"cannot load adapter {spec!r}: {error}", -32602) from error
    adapter = factory()
    if not isinstance(adapter, ResourceAdapter):
        raise DeviceError(
            f"adapter {spec!r} did not produce a ResourceAdapter instance", -32602
        )
    return adapter
