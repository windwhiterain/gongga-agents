"""A trivial in-process counter adapter demonstrating the resource contract."""

from .adapter import EventEmitter, ResourceAdapter
from .errors import DeviceError


class CounterAdapter(ResourceAdapter):
    """One integer counter; reads are free, increments require the lease."""

    def __init__(self):
        self.value = 0
        self.emit: EventEmitter | None = None

    async def start(self, emit):
        self.emit = emit

    def snapshot(self):
        return {"value": self.value}

    def requires_lease(self, method, params):
        return method in {"increment", "reset"}

    def _require_emit(self) -> EventEmitter:
        if self.emit is None:
            raise DeviceError("counter adapter is not started")
        return self.emit

    async def handle(self, method, params, context):
        params = params or {}
        if method == "get":
            return self.snapshot()
        if method == "increment":
            amount = params.get("amount", 1)
            if isinstance(amount, bool) or not isinstance(amount, int):
                raise DeviceError("amount must be an integer", -32602)
            self.value += amount
            await self._require_emit()("counter_changed", {"value": self.value})
            return self.snapshot()
        if method == "reset":
            self.value = 0
            await self._require_emit()("counter_changed", {"value": self.value})
            return self.snapshot()
        raise DeviceError(f"unknown counter method: {method}", -32601)
