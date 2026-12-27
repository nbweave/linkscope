"""Fail loudly if code under test opens a TCP socket.

Even the negative test avoids api.ahrefs.com: the guard must fire before
``connect``, and the test address belongs to a DOCUMENTATION network.
"""

from __future__ import annotations

import socket
from collections.abc import Iterator
from contextlib import contextmanager

from linkscope.network_guard import NetworkGuardDenied


class SocketBlockedError(NetworkGuardDenied):
    """Raised on any attempt to construct or connect a socket while blocked.

    A NetworkGuardDenied (linkscope/network_guard.py, which imports nothing), so a fetch path lets it
    propagate instead of recording an outcome."""

    def __init__(self) -> None:
        super().__init__(
            "Network access is forbidden in the offline Ahrefs harness. "
            "Inject FakeTransport; do not open sockets."
        )


def _blocked(*_args: object, **_kwargs: object) -> None:
    raise SocketBlockedError()


@contextmanager
def block_sockets() -> Iterator[None]:
    """Replace socket construction/connect with a hard failure.

    Patches `socket.socket`, `socket.create_connection` and
    `socket.create_server`. Already-imported aliases of those names are
    not rewritten; AhrefsSource must go through Transport anyway.
    """

    original_socket = socket.socket
    original_connect = socket.create_connection
    original_server = getattr(socket, "create_server", None)
    socket.socket = _blocked  # type: ignore[assignment, misc]
    socket.create_connection = _blocked  # type: ignore[assignment]
    if original_server is not None:
        socket.create_server = _blocked  # type: ignore[assignment]
    try:
        yield
    finally:
        socket.socket = original_socket  # type: ignore[misc]
        socket.create_connection = original_connect
        if original_server is not None:
            socket.create_server = original_server
