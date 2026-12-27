"""Ahrefs response interpretation without requests, accounting or source state.

Shared report parsers remain in base.py. These functions own the adapter's
body/error decoding, observed row counts and stricter exact-population envelope.
``api`` is the live facade namespace: helper and normalization patches keep
being resolved at linkscope.sources.ahrefs, including nested helper calls.
"""

from __future__ import annotations

from types import ModuleType
from typing import Any

from linkscope.sources.fixture_catalog import ENDPOINTS


def as_json(resp: Any) -> Any:
    json_fn = getattr(resp, "json", None)
    if callable(json_fn):
        return json_fn()
    return getattr(resp, "body", None)


def error_text(api: ModuleType, resp: Any) -> str:
    try:
        body = api._as_json(resp)
    except Exception:
        body = None
    if isinstance(body, api.Mapping) and "error" in body:
        return str(body["error"])
    text = getattr(resp, "text", None)
    if isinstance(text, str) and text:
        return text[:200]
    return ""


def returned_row_count(api: ModuleType, body: Any, cost_key: str) -> int:
    """Count observed result rows without treating a requested limit as fact."""
    if not isinstance(body, api.Mapping):
        return 0
    list_field = api._RETURN_LIST_FIELDS.get(cost_key)
    if list_field is not None:
        rows = body.get(list_field)
        return len(rows) if isinstance(rows, list) else 0
    # The catalogue owns known scalar wrappers. Metadata ordering must not
    # turn an empty result into a row, or hide a populated result. Keep the
    # facade's list-field override above this lookup and retain the historical
    # fallback below for injected/unknown cost keys.
    endpoint = ENDPOINTS.get(cost_key)
    if endpoint is not None and endpoint.list_field is None:
        value = body.get(endpoint.wrapper)
        return 1 if isinstance(value, api.Mapping) and value else 0
    for value in body.values():
        if isinstance(value, api.Mapping):
            return 1 if value else 0
        if value is not None:
            return 1
    return 0


def parse_exact_refdomain_page(api: ModuleType, body: Any) -> list[str] | None:
    """Return raw vendor domains; only an explicit empty array proves exhaustion.

    This intentionally does not use the permissive inner_list report helper.
    Normalization validates a host but never replaces its raw cursor value.
    """
    if not isinstance(body, api.Mapping) or "error" in body:
        return None
    rows = body.get("refdomains")
    if not isinstance(rows, list):
        return None
    page: list[str] = []
    for row in rows:
        if not isinstance(row, api.Mapping):
            return None
        raw = row.get("domain")
        if not isinstance(raw, str) or not raw:
            return None
        if not api.normalize_host(raw):
            return None
        page.append(raw)
    return page


def parse_organic_keyword_page(api: ModuleType, body: Any) -> list[Any] | None:
    """Return keyword rows, or None for an invalid envelope or row.

    Only an explicit keywords array proves an empty result. The permissive
    inner_list helper would save a missing key, an error body or a non-list
    value as a client with no visibility.
    """
    if not isinstance(body, api.Mapping) or "error" in body:
        return None
    rows = body.get("keywords")
    if not isinstance(rows, list):
        return None
    if not all(api.organic_keyword_row_valid(row) for row in rows):
        return None
    return rows


def top_pages_snapshot(api: ModuleType, body: Any, requested_rows: int) -> str | None:
    """Snapshot a bounded JSON page envelope without manufacturing metrics.

    Empty/short arrays and nullable fields retain their original meaning.
    Missing/error envelopes, malformed rows and non-JSON injected bodies are
    not reusable. A string snapshot isolates later consumers from mutation.
    """
    if type(body) is not dict or "error" in body:
        return None
    pages = body.get("pages")
    if type(pages) is not list or len(pages) > max(0, requested_rows):
        return None
    if any(type(row) is not dict for row in pages):
        return None
    try:
        return api.json.dumps(body, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return None
