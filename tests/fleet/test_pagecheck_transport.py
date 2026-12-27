"""Injected-transport pagecheck edges: list robots headers, naive now, resolve wrap."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from linkscope.modules.pagecheck import (
    FakeTransport,
    PageChecker,
    PageResponse,
    check_pages,
    resolve_page_checker,
)
from tests.offline_ahrefs import block_sockets

PAGE = "https://client.example/widgets"
HTML_OK = "<html><head><title>ok</title></head><body>hi</body></html>"


@pytest.fixture(autouse=True)
def _offline() -> Any:
    with block_sockets():
        yield


def test_list_valued_x_robots_tag_is_not_indexable() -> None:
    transport = FakeTransport(
        {
            PAGE: PageResponse(
                status_code=200,
                body=HTML_OK,
                headers={"X-Robots-Tag": ["noindex", "nofollow"]},
                url=PAGE,
            )
        }
    )

    rows = check_pages([PAGE], transport)

    assert len(rows) == 1
    assert rows[0]["response_code"] == 200
    assert rows[0]["indexable"] is False


def test_naive_now_normalizes_checked_at_to_rfc3339_z() -> None:
    transport = FakeTransport({PAGE: PageResponse(status_code=200, body=HTML_OK, url=PAGE)})
    naive = datetime(2026, 8, 21, 12, 0, 0)

    rows = check_pages([PAGE], transport, now=naive)

    assert rows[0]["checked_at"] == "2026-08-21T12:00:00Z"


def test_resolve_page_checker_wraps_fetch_capable_object() -> None:
    class FetchOnly:
        def fetch(self, url: str) -> PageResponse:
            return PageResponse(status_code=200, body=HTML_OK, url=url)

    transport = FetchOnly()
    resolved = resolve_page_checker(transport)

    assert isinstance(resolved, PageChecker)
    rows = resolved.check_pages([PAGE])
    assert len(rows) == 1
    assert rows[0]["response_code"] == 200
    assert rows[0]["url"] == PAGE
