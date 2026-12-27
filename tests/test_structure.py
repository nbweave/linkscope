# -*- coding: utf-8 -*-
"""Sitemap, then menu depth 1. FakeTransport only; sockets blocked."""

from __future__ import annotations

import pytest

from linkscope.modules.structure import (
    MAX_PAGES,
    FakeTransport,
    PageResponse,
    discover_structure,
)
from tests.offline_ahrefs import block_sockets

HOST = "client.example"
SITEMAP_HTTPS = f"https://{HOST}/sitemap.xml"
SITEMAP_HTTP = f"http://{HOST}/sitemap.xml"
HOME_HTTPS = f"https://{HOST}/"
HOME_HTTP = f"http://{HOST}/"

SITEMAP_XML = """<?xml version="1.0" encoding="UTF-8"?>
<urlset>
  <url><loc>https://client.example/</loc></url>
  <url><loc>https://client.example/widgets</loc></url>
  <url><loc>https://www.client.example/pricing</loc></url>
  <url><loc>https://other.example/out</loc></url>
</urlset>
"""

NAV_HTML = """<html><body>
<nav>
  <a href="/widgets">Widgets</a>
  <a href="https://client.example/guide">Guide</a>
  <a href="https://www.client.example/about">About</a>
  <a href="https://other.example/nope">Nope</a>
  <a href="mailto:hi@client.example">Mail</a>
  <a href="#top">Top</a>
</nav>
<header><a href="/header-only">Header</a></header>
</body></html>"""

HEADER_HTML = """<html><body>
<header>
  <a href="/from-header">Header</a>
  <a href="https://client.example/more">More</a>
</header>
<body-not>
  <a href="/not-used">X</a>
</body-not>
</body></html>"""

BODY_HTML = """<html><body>
<a href="/from-body">Body</a>
<a href="https://other.example/x">Out</a>
</body></html>"""


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


def test_sitemap_same_host_locs_win() -> None:
    transport = FakeTransport({SITEMAP_HTTPS: SITEMAP_XML})
    result = discover_structure(HOST, transport)
    assert result["available"] is True
    assert result["source"] == "sitemap"
    urls = [row["url"] for row in result["pages"]]
    assert urls == [
        "https://client.example/",
        "https://client.example/widgets",
        "https://www.client.example/pricing",
    ]
    for row in result["pages"]:
        assert "depth" not in row
        assert row["path"]
    assert HOME_HTTPS not in transport.calls
    assert any(url.endswith("sitemap.xml") for url in transport.calls)


def test_sitemap_http_only_when_https_key_missing() -> None:
    transport = FakeTransport({SITEMAP_HTTP: SITEMAP_XML})
    result = discover_structure(HOST, transport)
    assert result["source"] == "sitemap"
    assert result["pages"][0]["url"] == "https://client.example/"
    assert SITEMAP_HTTP in transport.calls
    assert SITEMAP_HTTPS not in transport.calls


def test_empty_or_foreign_sitemap_falls_to_menu() -> None:
    xml = "<urlset><url><loc>https://other.example/</loc></url></urlset>"
    transport = FakeTransport({SITEMAP_HTTPS: xml, HOME_HTTPS: NAV_HTML})
    result = discover_structure(HOST, transport)
    assert result["source"] == "menu_crawl"
    assert result["available"] is True
    urls = [row["url"] for row in result["pages"]]
    assert "https://client.example/widgets" in urls
    assert "https://client.example/guide" in urls
    assert "https://www.client.example/about" in urls
    assert all("other.example" not in url for url in urls)
    assert all(row["depth"] == 1 for row in result["pages"])
    assert HOME_HTTPS in transport.calls


def test_menu_prefers_nav_then_header_then_body() -> None:
    nav = discover_structure(HOST, FakeTransport({HOME_HTTPS: NAV_HTML}))
    assert nav["source"] == "menu_crawl"
    nav_urls = [row["url"] for row in nav["pages"]]
    assert "https://client.example/header-only" not in nav_urls

    header = discover_structure(HOST, FakeTransport({HOME_HTTPS: HEADER_HTML}))
    assert [row["url"] for row in header["pages"]] == [
        "https://client.example/from-header",
        "https://client.example/more",
    ]

    body = discover_structure(HOST, FakeTransport({HOME_HTTPS: BODY_HTML}))
    assert [row["url"] for row in body["pages"]] == ["https://client.example/from-body"]


def test_nothing_found_is_source_none() -> None:
    result = discover_structure(HOST, FakeTransport())
    assert result == {"available": False, "source": "none"}


def test_caps_pages_at_50() -> None:
    locs = "".join(
        f"<url><loc>https://client.example/p{i}</loc></url>" for i in range(80)
    )
    xml = f"<urlset>{locs}</urlset>"
    result = discover_structure(HOST, FakeTransport({SITEMAP_HTTPS: xml}))
    assert len(result["pages"]) == MAX_PAGES == 50
    assert result["pages"][0]["url"] == "https://client.example/p0"
    assert result["pages"][-1]["url"] == "https://client.example/p49"


def test_does_not_fetch_robots() -> None:
    transport = FakeTransport({SITEMAP_HTTPS: SITEMAP_XML})
    discover_structure(HOST, transport)
    assert not any("robots.txt" in url for url in transport.calls)


def test_homepage_http_fallback_and_page_response() -> None:
    transport = FakeTransport(
        {HOME_HTTP: PageResponse(status_code=200, body=BODY_HTML, headers={})}
    )
    result = discover_structure(HOST, transport)
    assert result["source"] == "menu_crawl"
    assert result["pages"][0]["url"] == "https://client.example/from-body"
    assert HOME_HTTP in transport.calls


def test_no_transport_is_none() -> None:
    assert discover_structure(HOST, None) == {"available": False, "source": "none"}
