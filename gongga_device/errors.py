"""Errors shared by the device daemon, client, and command-line interface."""


class DeviceError(Exception):
    """A device or daemon failure with a JSON-RPC-style error code."""

    def __init__(self, message, code=-32000, data=None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.data = data

    def as_dict(self):
        error = {"code": self.code, "message": self.message}
        if self.data is not None:
            error["data"] = self.data
        return error


class ProtocolError(DeviceError):
    """A peer violated the daemon wire protocol."""


class DaemonExited(DeviceError):
    """The standalone daemon exited or closed before an operation completed."""
