"""Create and close a project's standalone language server daemon.

The daemon belongs to the system layer. This package only resolves the community
implementation and asks it to start or stop that daemon; neither call waits for a
language server answer.
"""

import os
import sys
import typing


def _package():
    agents = os.environ.get("GONGGA_AGENTS_DIR")
    if not agents:
        agents = os.path.join(os.path.expanduser("~"), ".agents", "gongga-agents")
    if agents not in sys.path:
        sys.path.insert(0, agents)
    try:
        import gongga_lsp
    except ImportError:
        raise RuntimeError(
            "the standalone LSP daemon package is missing; install gongga_lsp "
            f"from {agents}"
        ) from None
    return gongga_lsp


def create(project: str, language: str, cwd: typing.Optional[str] = None):
    """Start or attach to a project's daemon without waiting for its handshake."""
    return _package().submit_create(project, language, cwd=cwd)


def close(project: str, language: str, cwd: typing.Optional[str] = None):
    """Ask a project's daemon to stop without waiting for its exit."""
    return _package().submit_close(project, language, cwd=cwd)
