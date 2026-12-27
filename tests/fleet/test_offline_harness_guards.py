"""Failure-path guards for the offline Ahrefs test harness."""

from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest

from linkscope.sources import fixture_catalog
from tests.offline_ahrefs import FakeTransport, SocketBlockedError, block_sockets


def test_block_sockets_rejects_create_server_and_restores_socket_api() -> None:
    original_socket = socket.socket
    original_create_connection = socket.create_connection
    original_create_server = socket.create_server

    with block_sockets():
        with pytest.raises(SocketBlockedError):
            socket.create_server(("192.0.2.1", 1))

    assert socket.socket is original_socket
    assert socket.create_connection is original_create_connection
    assert socket.create_server is original_create_server


def test_registered_route_with_missing_fixture_fails_loudly() -> None:
    transport = FakeTransport().register(
        "GET",
        "domain-rating",
        fixture_case="missing-case",
        fixture_name="domain-rating",
    )

    with pytest.raises(FileNotFoundError, match="missing Ahrefs fixture"):
        with block_sockets():
            transport.get("domain-rating")


def test_malformed_fixture_json_is_not_silently_accepted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fixture_dir = tmp_path / "fixtures"
    malformed = fixture_dir / "broken" / "payload.json"
    malformed.parent.mkdir(parents=True)
    malformed.write_text("{not valid json", encoding="utf-8")
    monkeypatch.setattr(fixture_catalog, "FIXTURES_DIR", fixture_dir)

    with pytest.raises(json.JSONDecodeError):
        fixture_catalog.load_fixture("broken", "payload")
