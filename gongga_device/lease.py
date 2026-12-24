"""The cross-harness single-writer device lease with free readers."""

import secrets
from dataclasses import dataclass

from .registry import now_milliseconds


@dataclass(frozen=True)
class Lease:
    """One exclusive write lease bound to a live client connection."""

    token: str
    owner_client_id: int
    owner_label: str
    metadata: dict
    acquired_at: int

    def holder_fact(self):
        return {
            "owner_client_id": self.owner_client_id,
            "owner_label": self.owner_label,
            "metadata": self.metadata,
            "acquired_at": self.acquired_at,
        }


class LeaseManager:
    """One writer at a time, readers unrestricted, visible to every client.

    A lease is bound to its owner connection and released on explicit release or
    on that connection's disconnect, so a dead client cannot strand the device.
    """

    def __init__(self):
        self.current = None

    def view(self):
        return {
            "held": self.current is not None,
            "holder": self.current.holder_fact() if self.current else None,
        }

    def token_of(self, client_id):
        if self.current is not None and self.current.owner_client_id == client_id:
            return self.current.token
        return None

    def acquire(self, client_id, client_label, metadata=None):
        if metadata is not None and not isinstance(metadata, dict):
            return {
                "granted": False,
                "reason": "invalid_metadata",
                "holder": self.current.holder_fact() if self.current else None,
                "message": "lease metadata must be a JSON object",
            }
        if self.current is None:
            self.current = Lease(
                token=secrets.token_urlsafe(24),
                owner_client_id=client_id,
                owner_label=client_label,
                metadata=metadata or {},
                acquired_at=now_milliseconds(),
            )
            return {
                "granted": True,
                "token": self.current.token,
                "lease": self.view(),
            }
        if self.current.owner_client_id == client_id:
            return {
                "granted": True,
                "token": self.current.token,
                "lease": self.view(),
            }
        holder = self.current.holder_fact()
        return {
            "granted": False,
            "reason": "lease_held",
            "holder": holder,
            "lease": self.view(),
            "message": (
                f"lease is held by client {holder['owner_label']!r} "
                f"(connection {holder['owner_client_id']}) "
                f"since {holder['acquired_at']}"
            ),
        }

    def release(self, client_id, token=None):
        if self.current is None:
            return {
                "released": False,
                "reason": "not_held",
                "holder": None,
                "lease": self.view(),
                "message": "no lease is currently held",
            }
        if self.current.owner_client_id != client_id or (
            token is not None and token != self.current.token
        ):
            holder = self.current.holder_fact()
            return {
                "released": False,
                "reason": "not_owner",
                "holder": holder,
                "lease": self.view(),
                "message": (
                    f"release refused: lease belongs to client "
                    f"{holder['owner_label']!r} (connection "
                    f"{holder['owner_client_id']})"
                ),
            }
        self.current = None
        return {"released": True, "lease": self.view()}

    def valid_for(self, client_id, token):
        return (
            self.current is not None
            and self.current.owner_client_id == client_id
            and token == self.current.token
        )

    def drop_client(self, client_id):
        if self.current is not None and self.current.owner_client_id == client_id:
            holder = self.current.holder_fact()
            self.current = None
            return holder
        return None
