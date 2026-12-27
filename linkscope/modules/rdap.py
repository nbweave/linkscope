# -*- coding: utf-8 -*-
"""Domain age through the IANA RDAP bootstrap and the authoritative registry.

The bootstrap maps a TLD to its registry RDAP base URL. A registry can omit a
registration event or a TLD can be absent from the bootstrap; both are normal
unavailable-data outcomes and return ``None`` so collect emits
``MISSING_DOMAIN_AGE``. Tests inject ``FakeTransport``. Constructing
``HttpxRdapTransport`` is the explicit CLI opt-in for live HTTP only.
"""

from __future__ import annotations

import json
import time
import weakref
from dataclasses import dataclass
from datetime import date
from typing import Any, Mapping
from urllib.parse import quote

from linkscope.fetch import (
    FakeTransport as FakeTransport,
    HttpxTransport,
    PageResponse as PageResponse,
    fetch_with_retry,
)
from linkscope.pipeline.deadline import local_deadline
from linkscope.sources.base import normalize_host

IANA_BOOTSTRAP_URL = "https://data.iana.org/rdap/dns.json"
"""IANA DNS bootstrap, whose ``services`` entries select the registry."""

# Retained as an import compatibility constant. It is deliberately not used:
# rdap.org is an aggregator, while the specification requires the authority
# advertised by IANA for the queried TLD.
RDAP_URL = "https://rdap.org/domain/{host}"

BOOTSTRAP_TTL_SECONDS = 6 * 60 * 60
_REG_ACTIONS = frozenset({"registration", "registered", "create"})
RDAP_BUDGET_SECONDS = 20.0


@dataclass(frozen=True)
class _Bootstrap:
    """A parsed IANA service map bound to one injected transport."""

    expires_at: float
    registries: Mapping[str, str]


_BOOTSTRAP_CACHE: weakref.WeakKeyDictionary[Any, _Bootstrap] = weakref.WeakKeyDictionary()


class HttpxRdapTransport(HttpxTransport):
    """Live GET transport for IANA and registry RDAP; never create it in tests."""

    def __init__(
        self,
        *,
        timeout: float = 8.0,
        follow_redirects: bool = True,
        client: Any = None,
    ) -> None:
        super().__init__(
            timeout=timeout,
            follow_redirects=follow_redirects,
            json_body=True,
            client=client,
        )
        self.supports_concurrent_fetches = self._owns or bool(
            getattr(client, "supports_concurrent_fetches", False)
        )


def lookup_domain_age(
    host: str,
    transport: Any,
    *,
    today: date,
) -> dict[str, Any] | None:
    """Return authoritative RDAP registration age, or ``None`` when unavailable."""
    with local_deadline("rdap", RDAP_BUDGET_SECONDS):
        return _lookup_domain_age(host, transport, today=today)


def _lookup_domain_age(
    host: str,
    transport: Any,
    *,
    today: date,
) -> dict[str, Any] | None:
    """Implementation under the run-shared RDAP wall-clock budget."""
    host_n = _rdap_host(normalize_host(host))
    if not host_n or transport is None:
        return None
    registry = _registry_for(host_n, transport)
    if registry is None:
        return None
    url = f"{registry.rstrip('/')}/domain/{quote(host_n, safe='.')}"
    resp = fetch_with_retry(transport, url, retries=1, pause_seconds=3.0)
    if resp is None or resp.status_code != 200:
        return None
    payload = _as_json(resp.body)
    reg = _registration_date(payload)
    if reg is None:
        return None
    return {
        "available": True,
        "registration_date": reg.isoformat(),
        "age_years": _years_between(reg, today),
        "source": "rdap",
    }


def _registration_date(payload: Any) -> date | None:
    """Select the earliest valid registration event from a registry payload."""
    if not isinstance(payload, Mapping):
        return None
    events = payload.get("events")
    if not isinstance(events, list):
        return None
    reg: date | None = None
    for event in events:
        if not isinstance(event, Mapping):
            continue
        action = str(event.get("eventAction") or event.get("action") or "").strip().lower()
        if action not in _REG_ACTIONS:
            continue
        parsed = _date_part(event.get("eventDate") or event.get("date"))
        if parsed is None:
            continue
        if reg is None or parsed < reg:
            reg = parsed
    return reg


def _registry_for(host: str, transport: Any) -> str | None:
    """Resolve a host's TLD to an IANA-advertised registry base URL."""
    tld = _tld(host)
    if tld is None:
        return None
    registries = _bootstrap_registries(transport)
    return registries.get(tld) if registries is not None else None


def _bootstrap_registries(transport: Any) -> Mapping[str, str] | None:
    """Fetch and cache the IANA bootstrap for six hours per transport instance."""
    now = time.monotonic()
    cached = _cache_get(transport)
    if cached is not None and cached.expires_at > now:
        return cached.registries

    response = fetch_with_retry(
        transport,
        IANA_BOOTSTRAP_URL,
        retries=1,
        pause_seconds=3.0,
    )
    if response is None or response.status_code != 200:
        return None
    payload = _as_json(response.body)
    registries = _parse_bootstrap(payload)
    if registries is None:
        return None
    _cache_set(transport, _Bootstrap(now + BOOTSTRAP_TTL_SECONDS, registries))
    return registries


def _parse_bootstrap(payload: Any) -> dict[str, str] | None:
    """Parse IANA's ``services`` table without inventing a fallback authority."""
    if not isinstance(payload, Mapping):
        return None
    services = payload.get("services")
    if not isinstance(services, list):
        return None
    registries: dict[str, str] = {}
    for service in services:
        if not isinstance(service, list) or len(service) < 2:
            continue
        tlds, urls = service[0], service[1]
        if not isinstance(tlds, list) or not isinstance(urls, list):
            continue
        registry = _registry_url(urls)
        if registry is None:
            continue
        for raw_tld in tlds:
            tld = str(raw_tld).strip().lower().lstrip(".")
            if tld:
                registries.setdefault(tld, registry)
    return registries


def _registry_url(urls: list[Any]) -> str | None:
    for raw_url in urls:
        url = str(raw_url).strip()
        if url.startswith(("https://", "http://")):
            return url
    return None


def _cache_get(transport: Any) -> _Bootstrap | None:
    try:
        return _BOOTSTRAP_CACHE.get(transport)
    except TypeError:
        return None


def _cache_set(transport: Any, value: _Bootstrap) -> None:
    try:
        _BOOTSTRAP_CACHE[transport] = value
    except TypeError:
        # Transport protocols may use unhashable or non-weak-referenceable
        # objects. Correctness does not depend on caching in that case.
        return


def _rdap_host(host: str) -> str | None:
    host = (host or "").rstrip(".")
    if not host or "." not in host:
        return None
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return None


def _tld(host: str) -> str | None:
    parts = host.rsplit(".", 1)
    return parts[1].lower() if len(parts) == 2 and parts[1] else None


def _years_between(reg: date, today: date) -> float:
    return max(0.0, (today - reg).days / 365.25)


def _date_part(value: Any) -> date | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _as_json(body: Any) -> Any:
    if isinstance(body, (Mapping, list)):
        return body
    if isinstance(body, (bytes, bytearray)):
        body = body.decode("utf-8", errors="replace")
    if isinstance(body, str):
        text = body.strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except ValueError:
            return None
    return None
