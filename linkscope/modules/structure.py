# -*- coding: utf-8 -*-
"""Client site structure for TZ 3.5 / 9.2. Sitemap, else menu depth 1.

Ahrefs does not produce this. robots.txt is ignored (OPEN). FakeTransport
only in tests; do not construct HttpxStructureTransport against the network.
"""

from __future__ import annotations

import re
from typing import Any, Mapping
from urllib.parse import urljoin, urlsplit

from linkscope.fetch import (
    FakeTransport as FakeTransport,
    HttpxTransport,
    PageResponse,
    fetch_with_retry,
    url_key,
)
from linkscope.pipeline.deadline import local_deadline
from linkscope.sources.base import normalize_host

MAX_PAGES = 50
STRUCTURE_SOURCES = ("sitemap", "menu_crawl", "none")
OWN_HTTP_BUDGET_SECONDS = 40.0

_LOC = re.compile(r"<loc\b[^>]*>\s*([^<]+?)\s*</loc>", re.IGNORECASE)
_HREF = re.compile(
    r"""<a\b[^>]*?\bhref\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""",
    re.IGNORECASE | re.DOTALL,
)
_NAV = re.compile(r"<nav\b[^>]*>(.*?)</nav>", re.IGNORECASE | re.DOTALL)
_HEADER = re.compile(r"<header\b[^>]*>(.*?)</header>", re.IGNORECASE | re.DOTALL)
_BODY = re.compile(r"<body\b[^>]*>(.*?)</body>", re.IGNORECASE | re.DOTALL)
_SKIP_HREF = re.compile(
    r"^(?:#|javascript:|mailto:|tel:|data:)",
    re.IGNORECASE,
)


class HttpxStructureTransport(HttpxTransport):
    """Live GET for sitemap/menu. Do not construct against the network in tests."""

    def __init__(
        self,
        *,
        timeout: float = 5.0,
        follow_redirects: bool = False,
        json_body: bool = False,
        client: Any = None,
    ) -> None:
        super().__init__(
            timeout=timeout,
            follow_redirects=follow_redirects,
            json_body=json_body,
            client=client,
        )
        self.supports_concurrent_fetches = self._owns or bool(
            getattr(client, "supports_concurrent_fetches", False)
        )


def discover_structure(host: str, transport: Any) -> dict[str, Any]:
    """Return a site_structure object `_apply_site_structure` already accepts."""
    with local_deadline("own_http", OWN_HTTP_BUDGET_SECONDS):
        return _discover_structure(host, transport)


def _discover_structure(host: str, transport: Any) -> dict[str, Any]:
    """Implementation under the run-shared own-HTTP wall-clock budget."""
    host_n = normalize_host(host)
    if not host_n or transport is None:
        return {"available": False, "source": "none"}

    pages = _pages_from_sitemap(host_n, transport)
    if pages:
        return {"available": True, "source": "sitemap", "pages": pages}

    pages = _pages_from_menu(host_n, transport)
    if pages:
        return {"available": True, "source": "menu_crawl", "pages": pages}

    return {"available": False, "source": "none"}


def _pages_from_sitemap(host: str, transport: Any) -> list[dict[str, Any]]:
    https = f"https://{host}/sitemap.xml"
    http = f"http://{host}/sitemap.xml"
    resp = _fetch_prefer_https(transport, https, http)
    if resp is None or resp.status_code != 200:
        return []
    locs = [_clean_url(item) for item in _LOC.findall(resp.body or "")]
    return _structure_pages(locs, host, depth=None)


def _pages_from_menu(host: str, transport: Any) -> list[dict[str, Any]]:
    https = f"https://{host}/"
    http = f"http://{host}/"
    resp = _fetch_prefer_https(transport, https, http)
    if resp is None or resp.status_code != 200:
        return []
    html = resp.body or ""
    chunk = _menu_chunk(html)
    base = (resp.url or "").strip() or https
    hrefs: list[str] = []
    for double, single, bare in _HREF.findall(chunk):
        raw = (double or single or bare or "").strip()
        if not raw or _SKIP_HREF.match(raw):
            continue
        hrefs.append(urljoin(base, raw))
    return _structure_pages(hrefs, host, depth=1)


def _menu_chunk(html: str) -> str:
    for pattern in (_NAV, _HEADER, _BODY):
        match = pattern.search(html)
        if match:
            return match.group(1)
    return html


def _structure_pages(
    urls: list[str],
    host: str,
    *,
    depth: int | None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in urls:
        url = _clean_url(raw)
        if not url or not _same_host(url, host):
            continue
        key = url.rstrip("/") or url
        if key in seen:
            continue
        seen.add(key)
        item: dict[str, Any] = {"url": url}
        path = urlsplit(url).path or "/"
        item["path"] = path
        if depth is not None:
            item["depth"] = depth
        out.append(item)
        if len(out) >= MAX_PAGES:
            break
    return out


def _same_host(url: str, host: str) -> bool:
    return normalize_host(url) == normalize_host(host)


def _clean_url(value: str) -> str:
    return (value or "").strip()


def _fetch_prefer_https(
    transport: Any,
    https_url: str,
    http_url: str,
) -> PageResponse | None:
    pages = getattr(transport, "_pages", None)
    if isinstance(pages, Mapping):
        if url_key(https_url) in pages:
            return fetch_with_retry(transport, https_url, retries=1, pause_seconds=2.0)
        if url_key(http_url) in pages:
            return fetch_with_retry(transport, http_url, retries=1, pause_seconds=2.0)
        return fetch_with_retry(transport, https_url, retries=1, pause_seconds=2.0)
    resp = fetch_with_retry(transport, https_url, retries=1, pause_seconds=2.0)
    if resp is not None and resp.status_code == 200:
        return resp
    return fetch_with_retry(transport, http_url, retries=1, pause_seconds=2.0)
