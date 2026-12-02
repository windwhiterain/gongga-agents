"""Errors shared by the daemon, client, and command-line interface."""


class LSPError(Exception):
    """An LSP or daemon failure with a JSON-RPC-style error code."""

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


class ProtocolError(LSPError):
    """A peer violated the daemon or LSP wire protocol."""


class ServerExited(LSPError):
    """The language server exited while a request was pending."""

    def __init__(self, message="the language server exited", code=-32001, data=None):
        super().__init__(message, code, data)


class DaemonExited(LSPError):
    """The standalone daemon exited before an operation completed."""
