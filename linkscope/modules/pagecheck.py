# -*- coding: utf-8 -*-
"""Live HTTP page checks before the plan. Optional.

Public: check_pages(urls, transport, now=None) -> list[dict]
  input:  URL list (candidate_page_urls from raw.json + settings)
  output: rows {url, response_code, indexable, has_redirect, checked_at,
          redirect_target} in the shape build_plan already consumes

A page stays in the plan only if it returns 200, has no noindex and
does not redirect. robots.txt Disallow is out of scope (OPEN).

Must not: open sockets unless the caller injected a live transport
(tests use FakeTransport); invent 200/indexable when unchecked
(no transport -> PageChecker returns None); implement robots.txt.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence
from urllib.parse import urljoin

from linkscope.fetch import (
    FakeTransport as FakeTransport,
    HttpxTransport,
    PageResponse,
    fetch_with_retry,
)
from linkscope.pipeline.concurrency import ordered_parallel_map as _ordered_parallel_map
from linkscope.pipeline.deadline import local_deadline

SCHEMA_FIELDS = (
    "url",
    "response_code",
    "indexable",
    "has_redirect",
    "checked_at",
    "redirect_target",
)
OWN_HTTP_BUDGET_SECONDS = 40.0
_MAX_PAGE_CHECK_CONCURRENCY = 8

_META_TAG = re.compile(r"<meta\b[^>]*>", re.IGNORECASE | re.DOTALL)
_ATTR = re.compile(
    r"""\b(name|http-equiv|content)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""",
    re.IGNORECASE,
)
_NOINDEX = re.compile(r"\bnoindex\b", re.IGNORECASE)
_ROBOTS_NAMES = frozenset({"robots", "googlebot", "bingbot", "yandex"})


@dataclass
class PageCheck:
    """One live-check row in the shape build_plan already consumes."""

    url: str
    response_code: int | None = None
    indexable: bool | None = None
    has_redirect: bool | None = None
    checked_at: str | None = None
    redirect_target: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "response_code": self.response_code,
            "indexable": self.indexable,
            "has_redirect": self.has_redirect,
            "checked_at": self.checked_at,
            "redirect_target": self.redirect_target,
        }


class HttpxPageTransport(HttpxTransport):
    """Live GET of client pages. Do not construct against the network in tests."""

    def __init__(
        self,
        *,
        timeout: float = 5.0,
        follow_redirects: bool = False,
        client: Any = None,
    ) -> None:
        super().__init__(
            timeout=timeout,
            follow_redirects=follow_redirects,
            client=client,
        )
        # The owned httpx.Client is documented as thread-safe. A caller-owned
        # legacy client remains serial unless it explicitly opts into the same
        # bounded concurrency contract.
        self.supports_concurrent_fetches = self._owns or bool(
            getattr(client, "supports_concurrent_fetches", False)
        )


class PageChecker:
    """Adapter used by the runner. No transport -> not_checked (offline)."""

    def __init__(
        self,
        transport: Any | None = None,
        *,
        now: datetime | None = None,
    ) -> None:
        self.transport = transport
        self.now = now

    def check_pages(self, urls: Sequence[str]) -> list[dict[str, Any]] | None:
        if self.transport is None:
            return None
        return check_pages(urls, self.transport, now=self.now)


def resolve_page_checker(
    checker: Any = None,
    transport: Any = None,
) -> PageChecker | Any | None:
    if transport is not None:
        return PageChecker(transport)
    if checker is None:
        return None
    if isinstance(checker, PageChecker):
        return checker
    check_fn = getattr(checker, "check_pages", None)
    if callable(check_fn) and not callable(getattr(checker, "fetch", None)):
        return checker
    if callable(getattr(checker, "fetch", None)):
        return PageChecker(checker)
    return None


def check_pages(
    urls: Sequence[str],
    transport: Any,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Fetch each URL and return dicts build_plan already accepts."""
    with local_deadline("own_http", OWN_HTTP_BUDGET_SECONDS):
        return _check_pages(urls, transport, now=now)


def _check_pages(
    urls: Sequence[str],
    transport: Any,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Implementation under the run-shared own-HTTP wall-clock budget."""
    checked_at = _rfc3339(now)
    cleaned = [(raw or "").strip() for raw in urls]
    cleaned = [url for url in cleaned if url]

    def worker(url: str) -> dict[str, Any]:
        return _check_one_page(url, transport, checked_at=checked_at)

    parallelism = (
        _MAX_PAGE_CHECK_CONCURRENCY
        if bool(getattr(transport, "supports_concurrent_fetches", False))
        else 1
    )
    return _ordered_parallel_map(
        worker,
        cleaned,
        max_workers=parallelism,
        thread_name_prefix="page-check",
    )


def _check_one_page(
    url: str,
    transport: Any,
    *,
    checked_at: str,
) -> dict[str, Any]:
    """Return one existing PageCheck row; callers own ordering and writes."""
    resp = fetch_with_retry(transport, url, retries=1, pause_seconds=2.0)
    if resp is None:
        # TZ 12.2: this URL's own HTTP check failed. Non-200 excludes
        # it without inventing noindex for an unfetched page.
        return PageCheck(
            url=url,
            response_code=408,
            checked_at=checked_at,
        ).as_dict()
    has_redirect, target = _redirect_of(url, resp)
    return PageCheck(
        url=url,
        response_code=resp.status_code,
        indexable=_is_indexable(resp),
        has_redirect=has_redirect,
        checked_at=checked_at,
        redirect_target=target,
    ).as_dict()


def candidate_page_urls(
    raw: Mapping[str, Any],
    settings: Mapping[str, Any] | None = None,
) -> list[str]:
    """URLs the plan will consider: homepage + keyword URLs + structure/priority."""
    from linkscope.modules.plan import (
        _extract_keywords,
        _extract_structure_urls,
        _homepage_and_domain,
        _norm_url,
    )

    merged = dict(settings or {})
    homepage, _domain = _homepage_and_domain(raw, merged)
    urls: list[str] = []
    seen: set[str] = set()

    def add(url: str | None) -> None:
        text = (url or "").strip()
        if not text:
            return
        key = _norm_url(text)
        if key and key not in seen:
            seen.add(key)
            urls.append(key)

    add(homepage)
    for hit in _extract_keywords(raw):
        add(hit.url)
    for url in _extract_structure_urls(raw):
        add(url)
    for url in merged.get("priority_pages") or []:
        add(str(url))
    return urls


def _rfc3339(now: datetime | None) -> str:
    clock = now or datetime.now(timezone.utc)
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=timezone.utc)
    return clock.isoformat().replace("+00:00", "Z")


def _is_indexable(resp: PageResponse) -> bool:
    if _NOINDEX.search(_header(resp.headers, "x-robots-tag")):
        return False
    return not _html_has_noindex(resp.body or "")


def _html_has_noindex(html: str) -> bool:
    for tag in _META_TAG.finditer(html):
        attrs: dict[str, str] = {}
        for key, double, single, bare in _ATTR.findall(tag.group(0)):
            attrs[key.lower()] = double or single or bare
        name = (attrs.get("name") or attrs.get("http-equiv") or "").strip().lower()
        content = attrs.get("content") or ""
        if not content:
            continue
        if name not in _ROBOTS_NAMES and "robots" not in name:
            continue
        if _NOINDEX.search(content):
            return True
    return False


def _redirect_of(request_url: str, resp: PageResponse) -> tuple[bool, str | None]:
    code = resp.status_code
    is_3xx = isinstance(code, int) and 300 <= code < 400
    location = _header(resp.headers, "location").strip()
    final = (resp.url or "").strip() or None
    target: str | None = None
    if location:
        target = urljoin(request_url, location)
    elif final is not None and _urls_differ(request_url, final):
        target = final
    redirected = is_3xx or (final is not None and _urls_differ(request_url, final))
    return redirected, target if redirected else None


def _urls_differ(left: str, right: str) -> bool:
    return left.strip() != right.strip()


def _header(headers: Mapping[str, Any] | None, name: str) -> str:
    if not headers:
        return ""
    want = name.lower()
    for key, value in headers.items():
        if str(key).lower() == want:
            if isinstance(value, (list, tuple)):
                return ",".join(str(item) for item in value)
            return str(value)
    return ""
