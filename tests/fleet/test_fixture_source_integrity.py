"""FixtureSource rejects FakeTransport-only catalog cases."""

from __future__ import annotations

import pytest

from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import block_sockets


def test_fixture_source_rejects_rate_limited_case() -> None:
    with block_sockets():
        with pytest.raises(ValueError, match="unknown fixture case"):
            FixtureSource("rate_limited")


def test_fixture_source_rejects_unknown_case_name() -> None:
    with block_sockets():
        with pytest.raises(ValueError, match="unknown fixture case"):
            FixtureSource("not-a-case")
