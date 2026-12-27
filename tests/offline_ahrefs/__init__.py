"""Offline Ahrefs test rig: recorded-shape fixtures and a substitutable transport.

Later modules (AhrefsSource) inject `Transport`. They must not open sockets.
This package never reads AHREFS_API_KEY and never talks to api.ahrefs.com.
"""

from tests.offline_ahrefs.catalog import (
    AHREFS_API_BASE,
    COLLECTOR_ENDPOINTS,
    ENDPOINTS,
    FIXTURES_DIR,
    TZ_ONLY_ENDPOINTS,
    load_fixture,
)
from tests.offline_ahrefs.socket_block import SocketBlockedError, block_sockets
from tests.offline_ahrefs.transport import (
    DUMMY_API_KEY,
    AhrefsHttpError,
    AhrefsTimeout,
    FakeTransport,
    Transport,
    TransportResponse,
    UnknownRouteError,
    injectable_kwargs,
)

__all__ = [
    "AHREFS_API_BASE",
    "COLLECTOR_ENDPOINTS",
    "DUMMY_API_KEY",
    "ENDPOINTS",
    "FIXTURES_DIR",
    "TZ_ONLY_ENDPOINTS",
    "AhrefsHttpError",
    "AhrefsTimeout",
    "FakeTransport",
    "SocketBlockedError",
    "Transport",
    "TransportResponse",
    "UnknownRouteError",
    "block_sockets",
    "injectable_kwargs",
    "load_fixture",
]
