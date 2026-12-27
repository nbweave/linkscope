#!/usr/bin/env python3
"""Run pytest with a process-wide Python network guard, installed before collection.

This preserves socket.socket as a class. It is not a sandbox for native code or
child processes; tests must still use fixtures and fake transports exclusively.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

if __package__ in (None, ""):  # run as a script: the repository root, so tools.network_guard is the one module
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.network_guard import NetworkGuardDenied  # noqa: E402

_NETWORK_EVENTS = frozenset(
    {
        "socket.bind",
        "socket.connect",
        "socket.getaddrinfo",
        "socket.gethostbyaddr",
        "socket.gethostbyname",
        "socket.getnameinfo",
        "socket.sendmsg",
        "socket.sendto",
    }
)


def _deny_network(event: str, args: tuple[object, ...]) -> None:
    if event in _NETWORK_EVENTS:
        raise NetworkGuardDenied(f"Offline test guard blocked {event}")


def main(argv: Sequence[str] | None = None) -> int:
    sys.addaudithook(_deny_network)
    import pytest

    return int(pytest.main(list(sys.argv[1:] if argv is None else argv)))


if __name__ == "__main__":
    raise SystemExit(main())
