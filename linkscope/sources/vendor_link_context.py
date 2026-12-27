"""Bounded collection-time vendor context and source/run-scoped receipts.

This module consumes one already returned response. It has no transport,
provider, key access, page parser invocation or durable writer.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import math
from threading import RLock
from typing import Any, Iterator, Mapping
from urllib.parse import parse_qsl, unquote, urlsplit

from linkscope.pagereads.evidence import _brackets_ok, _canonical_host, _clean, exact_key
from linkscope.sources.base import CLASSIFICATION_FIELDS, parse_classification_backlink
from linkscope.sources.classification_profiles import ClassificationProfile


_RECEIPT_CONTRACT = {"id": "vendor-classification-response", "version": 1}
_PACKET_BYTES = 8 * 1024 * 1024
_SNIPPET_CHARS = 500
_ABSENT = object()
_CREDENTIAL_NAMES = frozenset({
    "apikey", "accesstoken", "password", "token", "authorization", "oauthtoken",
})


class _Refused(ValueError):
    """Internal finite reason only; never a vendor value or parser detail."""

    def __init__(self, reason: str, *, field: str | None = None, row_index: int | None = None):
        super().__init__(reason)
        self.field = field
        self.row_index = row_index


def _require(condition: bool, reason: str = "wrong_type", *, field: str | None = None) -> None:
    if not condition:
        raise _Refused(reason, field=field)


def _uri_privacy(value: Any) -> None:
    if not isinstance(value, str) or not value:
        return
    try:
        cleaned = _clean(value)
        parts = urlsplit(cleaned)
        # Browser-special HTTP(S) forms without an unambiguous authority may
        # hide userinfo in urlsplit's path. Refuse instead of retaining them.
        if parts.scheme.lower() in {"http", "https"}:
            _require(bool(parts.netloc) and bool(parts.hostname), "privacy_unknown_uri")
            # urlsplit removes tabs/newlines before exposing netloc. Inspect
            # the original cleaned authority as well, without changing it.
            authority = cleaned.partition(":")[2].removeprefix("//")
            authority = authority.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
            _require(not any(char.isspace() or ord(char) <= 32 or ord(char) == 127
                             for char in authority), "privacy_unknown_uri")
            host = parts.hostname or ""
            _require(_brackets_ok(parts.netloc, host), "privacy_unknown_uri")
            forbidden = "%#/<>?@[\\]^|" + ("" if "[" in parts.netloc else ":")
            _require(not any(char in forbidden or char.isspace() or ord(char) <= 32 or ord(char) == 127
                             for char in unquote(host)), "privacy_unknown_uri")
        # Accessing the property validates syntax and range; its exception
        # text must never become a receipt or source error.
        _ = parts.port
        userinfo = unquote(parts.username or "") + unquote(parts.password or "")
        pairs = parse_qsl(parts.query, keep_blank_values=True)
    except ValueError:
        raise _Refused("privacy_unknown_uri") from None
    _require(not userinfo, "credential_in_uri")
    for name, item in pairs:
        normalized = "".join(char for char in name.casefold() if char not in "_-")
        _require(not item or normalized not in _CREDENTIAL_NAMES, "credential_in_uri")


def _labels(host: str) -> tuple[str, ...] | None:
    name = host.lower().removesuffix(".")
    labels = tuple(name.split("."))
    return labels if name and all(labels) else None


def _in_scope(url: str, subject: str) -> bool:
    try:
        host = urlsplit(exact_key(url) or _clean(url)).hostname or ""
    except ValueError:
        return False
    canonical = _canonical_host(host) if host else None
    have, want = _labels(canonical or ""), _labels(subject)
    return bool(have and want) and len(have) >= len(want) and have[-len(want):] == want


def _string_fields(row: Mapping[str, Any]) -> None:
    for name, limit in (("url_from", 2048), ("url_to", 2048), ("root_name_source", 253)):
        value = row.get(name)
        _require(value is None or type(value) is str, field=name)
        _require(value is None or len(value) <= limit, "oversized", field=name)
    for name in ("url_from", "root_name_source"):
        _require(type(row.get(name)) is str and bool(row[name].strip()), "missing_identity", field=name)
    for name in ("link_type", "page_type_source", "page_category_source", "snippet_left", "snippet_right"):
        _require(row.get(name) is None or type(row[name]) is str, field=name)


def _metadata(row: Mapping[str, Any]) -> None:
    for name in ("is_content", "is_dofollow", "is_spam"):
        _require(row.get(name) is None or type(row[name]) is bool, field=name)
    powered = row.get("powered_by")
    _require(powered is None or (type(powered) is list and all(type(item) is str for item in powered)), field="powered_by")
    _require(powered is None or sum(len(item) for item in powered) <= 256, "oversized", field="powered_by")
    rating = row.get("domain_rating_source")
    if rating is not None:
        _require(type(rating) in (int, float), field="domain_rating_source")
        try:
            _require(math.isfinite(rating), field="domain_rating_source")
        except OverflowError:
            raise _Refused("wrong_type", field="domain_rating_source") from None


def _validate_row(row: Any, subject: str) -> None:
    _require(isinstance(row, Mapping), "malformed")
    _string_fields(row)
    _metadata(row)
    # Read every original URI before scope checks or text truncation. The
    # reviewed browser preprocessing applies only to reading, not retention.
    for name in ("url_from", "url_to"):
        try:
            _uri_privacy(row.get(name))
        except _Refused as exc:
            exc.field = name
            raise
    target = row.get("url_to")
    _require(not isinstance(target, str) or not target.strip() or _in_scope(target, subject), "out_of_scope", field="url_to")


def _status(value: Any) -> str:
    if value is _ABSENT:
        return "missing"
    if value is None:
        return "null"
    return "present" if value.strip() else "empty"


def _target(row: Mapping[str, Any]) -> dict[str, Any]:
    value = row.get("url_to", _ABSENT)
    status = _status(value)
    return {"field": "url_to", "status": status, "value": value.strip() if status == "present" else None}


def _side(row: Mapping[str, Any], side: str) -> dict[str, Any]:
    field = f"snippet_{side}"
    value = row.get(field, _ABSENT)
    status = _status(value)
    if status != "present":
        return {"field": field, "status": status, "text": None, "chars": 0, "truncated": False}
    original = value.strip()
    text = original[:_SNIPPET_CHARS]
    return {"field": field, "status": status, "text": text,
            "chars": len(text), "truncated": len(original) > _SNIPPET_CHARS}


def _kept_row(row: Mapping[str, Any], subject: str, source: dict[str, Any]) -> dict[str, Any]:
    parsed = parse_classification_backlink(row, CLASSIFICATION_FIELDS)
    fields = {name: getattr(parsed, name) for name in CLASSIFICATION_FIELDS}
    if parsed.powered_by is not None:
        fields["powered_by"] = list(parsed.powered_by)
    target = _target(row)
    context = {
        "kind": "vendor_link_context_diagnostic", "evidence_class": "vendor_record_context",
        "not_verified": ["current_href", "dom_placement"], "subject": subject,
        "url_from": parsed.url_from, "url_to": target,
        "record_identity": {"scope": "vendor_record", "url_from": parsed.url_from, "url_to": target["value"]},
        "root_name_source": parsed.root_name_source, "source": dict(source),
        "sides": {side: _side(row, side) for side in ("left", "right")},
    }
    return {"fields": fields, "context": context}


def _fingerprint(endpoint: str, params: Mapping[str, Any], profile: ClassificationProfile) -> str:
    encoded = json.dumps(
        {"version": 1, "endpoint": endpoint, "fields": list(profile.fields), "params": dict(params)},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _retain_rows(body: Any, receipt: dict[str, Any], limit: int) -> None:
    _require(isinstance(body, Mapping) and "error" not in body, "malformed", field="response")
    rows = body.get("backlinks")
    _require(type(rows) is list, "malformed", field="backlinks")
    _require(len(rows) <= min(limit, 100), "oversized", field="backlinks")
    for index, row in enumerate(rows):
        try:
            _validate_row(row, receipt["subject"])
        except _Refused as exc:
            exc.row_index = index
            raise
    source = {name: receipt[name] for name in ("endpoint", "collected_at", "request_fingerprint")}
    receipt["rows"] = [_kept_row(row, receipt["subject"], source) for row in rows]
    receipt["outcome"] = "zero_rows" if not rows else "limit_reached" if len(rows) == limit else "rows"
    try:
        encoded = json.dumps(receipt, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                             allow_nan=False).encode("utf-8")
    except (ValueError, UnicodeError):
        raise _Refused("malformed", field="receipt") from None
    _require(len(encoded) <= _PACKET_BYTES, "packet_limit", field="receipt")


def response_receipt(body: Any, *, profile: ClassificationProfile, subject: str,
                     run_id: str | None, endpoint: str, params: Mapping[str, Any],
                     limit: int) -> dict[str, Any]:
    """Validate the entire raw response before parser normalization or dedup."""
    raw_rows = body.get("backlinks") if isinstance(body, Mapping) else None
    receipt = {
        "contract": dict(_RECEIPT_CONTRACT), "profile_id": profile.id, "profile_sha256": profile.sha256,
        "subject": subject, "run_id": run_id, "endpoint": endpoint,
        "request_fingerprint": _fingerprint(endpoint, params, profile),
        "collected_at": datetime.now(timezone.utc).isoformat(), "outcome": "refused",
        "received_rows": len(raw_rows) if type(raw_rows) is list else None, "rows": [],
    }
    try:
        _retain_rows(body, receipt, limit)
    except _Refused as exc:
        receipt.update(outcome="refused", rows=[], reason=str(exc))
        receipt["diagnostic"] = dict(category=str(exc), field=exc.field, row_index=exc.row_index,
                                     received_rows=min(receipt["received_rows"], 101)
                                     if receipt["received_rows"] is not None else None)
    return receipt


class _Capture:
    """One run's receipts; copied worker contexts share this locked object."""

    def __init__(self, source: Any, run_id: str) -> None:
        self.source = source
        self.run_id = run_id
        self._lock = RLock()
        self._records: list[dict[str, Any]] = []
        self._closed = False

    def append(self, receipt: dict[str, Any]) -> None:
        with self._lock:
            if not self._closed:
                self._records.append(deepcopy(receipt))

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return deepcopy(self._records)

    def close(self) -> None:
        with self._lock:
            self._closed = True


_CAPTURE: ContextVar[_Capture | None] = ContextVar("vendor_classification_context", default=None)


def current_capture(source: Any) -> _Capture | None:
    active = _CAPTURE.get()
    if active is None:
        return None
    with active._lock:
        return active if not active._closed and active.source is source else None


@contextmanager
def capture_scope(source: Any, *, run_id: str) -> Iterator[_Capture]:
    """Refuse nesting and reset source/run scope even after a failed response."""
    if type(run_id) is not str or not run_id.strip() or len(run_id) > 128:
        raise ValueError("invalid classification capture run")
    inherited = _CAPTURE.get()
    if inherited is not None:
        with inherited._lock:
            if not inherited._closed:
                raise ValueError("nested classification capture")
    active = _Capture(source, run_id)
    token = _CAPTURE.set(active)
    try:
        yield active
    finally:
        active.close()
        _CAPTURE.reset(token)
