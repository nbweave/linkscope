# -*- coding: utf-8 -*-
"""Shared HTTP fetch for pagecheck, sitemap and RDAP.

Not Ahrefs. Tests inject FakeTransport. Do not construct HttpxTransport
against the network in a test.
"""

from __future__ import annotations

import datetime
import email.utils
import math
import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol

from linkscope.pipeline.concurrency import (
    ConcurrentWorkCancelled as _ConcurrentWorkCancelled,
    check_concurrent_cancellation as _check_concurrent_cancellation,
)
from linkscope.pipeline.deadline import DeadlineExceeded, current_deadline

RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


@dataclass
class PageResponse:
    """One fetched document. FakeTransport and HttpxTransport both build these."""

    status_code: int | None = 200
    headers: Mapping[str, str] = field(default_factory=dict)
    body: Any = ""
    url: str | None = None


class FetchTransport(Protocol):
    """Anything with fetch(url) -> PageResponse."""

    def fetch(self, url: str) -> PageResponse: ...


class FakeTransport:
    """In-memory transport. Tests inject this. No sockets."""

    def __init__(
        self,
        pages: Mapping[str, PageResponse | Mapping[str, Any] | str] | None = None,
        *,
        default: PageResponse | Mapping[str, Any] | str | None = None,
    ) -> None:
        self._pages = {_url_key(url): _coerce_response(spec) for url, spec in (pages or {}).items()}
        self._default = None if default is None else _coerce_response(default)
        self.calls: list[str] = []

    def fetch(self, url: str) -> PageResponse:
        self.calls.append(url)
        page = self._pages.get(_url_key(url))
        if page is not None:
            return page
        if self._default is not None:
            return self._default
        return PageResponse(status_code=404, headers={}, body="", url=url)


class HttpxTransport:
    """Live GET. Do not construct this against the network in tests."""

    def __init__(
        self,
        *,
        timeout: float = 10.0,
        follow_redirects: bool = False,
        json_body: bool = False,
        client: Any = None,
    ) -> None:
        self._timeout = float(timeout)
        if client is None:
            import httpx

            self._client = httpx.Client(
                timeout=timeout,
                follow_redirects=follow_redirects,
                trust_env=False,
            )
            self._owns = True
        else:
            self._client = client
            self._owns = False
        self._json_body = json_body

    def fetch(self, url: str) -> PageResponse:
        active = current_deadline()
        try:
            if active is None:
                resp = self._client.get(url)
            else:
                active.check("aux-http:before-call")
                if self._owns:
                    timeout = min(self._timeout, active.remaining())
                    resp = self._client.get(url, timeout=timeout)
                else:
                    # Injected clients historically needed only get(url).
                    # Cooperative checks still reject a late return, but a
                    # caller-owned adapter cannot be forced to accept timeout.
                    resp = self._client.get(url)
                active.check("aux-http:after-call")
        except DeadlineExceeded:
            raise
        except Exception as exc:
            # Normalize only transport failures. Programmer/data errors remain
            # visible to the caller and are never treated as retryable.
            try:
                import httpx
            except ImportError:
                httpx = None  # type: ignore[assignment]
            if httpx is not None and isinstance(exc, httpx.TimeoutException):
                raise TimeoutError("auxiliary HTTP request timed out") from exc
            if httpx is not None and isinstance(exc, httpx.NetworkError):
                raise ConnectionError("auxiliary HTTP connection failed") from exc
            raise
        if self._json_body:
            try:
                body: Any = resp.json()
            except Exception:
                body = resp.text
        else:
            body = resp.text
        return PageResponse(
            status_code=resp.status_code,
            headers={key: value for key, value in resp.headers.items()},
            body=body,
            url=str(resp.url),
        )

    def close(self) -> None:
        if self._owns:
            closer = getattr(self._client, "close", None)
            if callable(closer):
                closer()

    def __enter__(self) -> HttpxTransport:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def url_key(url: str) -> str:
    return (url or "").strip()


def _url_key(url: str) -> str:
    return url_key(url)


def as_response(raw: Any, request_url: str) -> PageResponse:
    """Normalize anything a transport might return into PageResponse."""
    if isinstance(raw, PageResponse):
        return raw
    if isinstance(raw, (Mapping, str)):
        return _coerce_response(raw)
    status = getattr(raw, "status_code", None)
    if status is None:
        status = getattr(raw, "response_code", 200)
    headers = getattr(raw, "headers", None) or {}
    body = getattr(raw, "body", None)
    if body is None:
        body = getattr(raw, "text", "") or getattr(raw, "html", "") or ""
    final = getattr(raw, "url", None) or getattr(raw, "final_url", None)
    return PageResponse(
        status_code=_as_int(status),
        headers=dict(headers) if isinstance(headers, Mapping) else {},
        body=body,
        url=_as_str(final) or request_url,
    )


def fetch_with_retry(
    transport: Any,
    url: str,
    *,
    retries: int = 1,
    pause_seconds: float = 0.0,
) -> PageResponse | None:
    """Fetch with the bounded retry contract used by auxiliary HTTP sources.

    Network exceptions and transient HTTP statuses are retryable. Programmer
    and local-configuration errors return as unavailable after one attempt.
    Permanent statuses return immediately. After a transient status exhausts
    its retries, retain that response for the caller's failure semantics.
    """
    fetch = getattr(transport, "fetch", None)
    if not callable(fetch):
        return None
    attempts = max(0, int(retries)) + 1
    for attempt in range(attempts):
        _check_concurrent_cancellation()
        active = current_deadline()
        ok, response = _perform_fetch(fetch, url, active)
        if not ok:
            return None
        retryable = response is None or response.status_code in RETRYABLE_STATUS
        if not retryable or attempt + 1 >= attempts:
            return response
        pause = _retry_pause(response, float(pause_seconds))
        if pause > 0:
            if active is not None and active.remaining() <= pause:
                # Do not start a retry wait which cannot fit its active budget.
                return response
            time.sleep(pause)
            _check_concurrent_cancellation()


def _perform_fetch(fetch: Any, url: str, active: Any) -> tuple[bool, PageResponse | None]:
    """Execute one fetch attempt. Returns (ok, response)."""
    try:
        if active is not None:
            active.check("aux-http:before-fetch")
        response = as_response(fetch(url), url)
        _check_concurrent_cancellation()
        if active is not None:
            active.check("aux-http:after-fetch")
        return True, response
    except DeadlineExceeded as exc:
        if exc.global_expired:
            raise
        return False, None
    except _ConcurrentWorkCancelled:
        raise
    except (TimeoutError, ConnectionError):
        return True, None
    except Exception:
        return False, None


def _retry_pause(
    response: PageResponse | None,
    default: float,
    *,
    now: float | None = None,
) -> float:
    """Use a valid Retry-After on 429 and 503, otherwise the default pause."""
    fallback = max(0.0, float(default))
    if response is None or response.status_code not in (429, 503):
        return fallback
    raw: Any = None
    for key, value in response.headers.items():
        if str(key).lower() == "retry-after":
            raw = value
            break
    if raw is None:
        return fallback
    return _parse_retry_after(raw, fallback, now=now)


def _parse_retry_after(raw: Any, default: float, *, now: float | None = None) -> float:
    """Parse a Retry-After header value per RFC 9110 §10.2.3 and §5.6.7."""
    fallback = max(0.0, float(default))
    if raw is None:
        return fallback
    text = str(raw).strip()
    if not text:
        return fallback

    # Attempt delay-seconds (non-negative integer/float)
    try:
        seconds = float(text)
        if not math.isfinite(seconds) or seconds < 0.0:
            return fallback
        return seconds
    except (TypeError, ValueError, OverflowError):
        pass

    # Attempt HTTP-date (IMF-fixdate / obs-date)
    try:
        dt = email.utils.parsedate_to_datetime(text)
        if dt.tzinfo is None:
            # RFC 9110 §5.6.7: asctime-date has no timezone; treat as UTC
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        current_ts = float(now) if now is not None else time.time()
        delta = dt.timestamp() - current_ts
        return max(0.0, float(delta))
    except (TypeError, ValueError, IndexError, OverflowError):
        return fallback


def _looks_like_envelope(spec: Mapping[str, Any]) -> bool:
    return any(
        key in spec for key in ("status_code", "response_code", "body", "html", "text", "headers")
    )


def _coerce_response(spec: PageResponse | Mapping[str, Any] | str) -> PageResponse:
    if isinstance(spec, PageResponse):
        return spec
    if isinstance(spec, str):
        return PageResponse(status_code=200, body=spec)
    if not _looks_like_envelope(spec):
        return PageResponse(status_code=200, body=spec)
    headers = spec.get("headers") or {}
    if "body" in spec:
        body: Any = spec.get("body")
    elif "html" in spec:
        body = spec.get("html")
    elif "json" in spec:
        body = spec.get("json")
    else:
        body = ""
    return PageResponse(
        status_code=_as_int(spec.get("status_code", spec.get("response_code", 200))),
        headers=dict(headers) if isinstance(headers, Mapping) else {},
        body=body,
        url=_as_str(spec.get("url") or spec.get("final_url")),
    )


def _as_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
