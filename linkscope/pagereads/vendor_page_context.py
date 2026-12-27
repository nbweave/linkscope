# -*- coding: utf-8 -*-
"""Optional row-bound vendor page metadata for the deterministic DOM reader.

This leaf never reads a source or fetches a page. The session and final admission
rebuild the context from the same donor snapshot; ``reading_context`` then binds
it to the actual fetched capture. A vendor page type is corroboration only: the
reader still has to observe the exact target href and its location.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any, TypedDict
from urllib.parse import urlsplit

from linkscope.pagereads.evidence import exact_key, target_safety

CONTRACT = "dom-vendor-page-type"
VERSION = 1
VENDOR_BASIS = "page:vendor_type_bound"
_SHA256 = re.compile(r"[0-9a-f]{64}")


class VendorPageContext(TypedDict):
    contract: str
    version: int
    subject: str
    donor_index: int
    row_sha256: str
    url_from: str
    url_to: str
    page_type_source: str
    is_content: bool | None
    source: dict[str, Any]


def row_sha256(row: Mapping[str, Any]) -> str:
    """Hash every original row field, including explicit nulls and any extras."""
    text = json.dumps(dict(row), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _subject_target(url: Any, subject: str) -> str | None:
    if not isinstance(url, str) or target_safety(url) is not None:
        return None
    key = exact_key(url) if isinstance(url, str) else None
    host = (urlsplit(key).hostname or "").lower() if key else ""
    return key if host == subject or host.endswith("." + subject) else None


def _bind_vendor_page_context(row: Mapping[str, Any], *, subject: str, donor_index: int,
                             target: Any, source: Mapping[str, Any]) -> VendorPageContext | None:
    """Internal constructor; receipt adapters must validate the source before using its target."""
    if not isinstance(row, Mapping):
        return None
    page_type = row.get("page_type_source")
    if (type(subject) is not str or not subject or subject != subject.lower()
            or type(donor_index) is not int or donor_index < 0
            or type(page_type) is not str or not page_type.strip()
            or len(page_type) > 2048 or row.get("is_lost") is True or row.get("is_redirect_lost") is True):
        return None
    url_from = exact_key(row.get("url_from")) if isinstance(row.get("url_from"), str) else None
    url_to = _subject_target(target, subject)
    placement = row.get("is_content")
    if (url_from is None or target_safety(row["url_from"]) is not None or url_to is None
            or (placement is not None and type(placement) is not bool)):
        return None
    try:
        digest = row_sha256(row)
    except (TypeError, ValueError, UnicodeError):
        return None
    return {"contract": CONTRACT, "version": VERSION, "subject": subject, "donor_index": donor_index,
            "row_sha256": digest, "url_from": url_from, "url_to": url_to, "page_type_source": page_type,
            "is_content": placement, "source": dict(source)}


def build_vendor_page_context(row: Mapping[str, Any], *, subject: str,
                              donor_index: int) -> VendorPageContext | None:
    """Bind an explicitly supplied row target; missing/unsafe/wrong-subject targets cannot corroborate."""
    if not isinstance(row, Mapping):
        return None
    return _bind_vendor_page_context(row, subject=subject, donor_index=donor_index, target=row.get("url_to"),
                                     source={"kind": "raw_row"})


def validate_vendor_page_context(value: Any, *, url_from: Any, subject: str,
                                 targets: Sequence[Any]) -> VendorPageContext:
    """Validate reader inputs; authoritative row/receipt equality is rechecked by the session and admission.

    No free page-type string is accepted as a bound context. Only the exact row
    target can inherit this metadata; additional subject links keep their own
    unassisted DOM readings. A malformed provided context refuses the read.
    """
    keys = set(VendorPageContext.__annotations__)
    if not isinstance(value, Mapping) or set(value) != keys:
        raise ValueError("invalid vendor page context")
    source = value.get("source")
    if (value.get("contract") != CONTRACT or type(value.get("version")) is not int or value["version"] != VERSION
            or value.get("subject") != subject or type(value.get("donor_index")) is not int
            or value["donor_index"] < 0 or type(value.get("row_sha256")) is not str
            or not _SHA256.fullmatch(value["row_sha256"])
            or not isinstance(source, Mapping) or type(source.get("kind")) is not str
            or source["kind"] not in {"raw_row", "vendor-context-v1"}
            or (source.get("kind") == "raw_row" and dict(source) != {"kind": "raw_row"})
            or type(value.get("page_type_source")) is not str or not value["page_type_source"].strip()
            or len(value["page_type_source"]) > 2048
            or (value.get("is_content") is not None and type(value["is_content"]) is not bool)):
        raise ValueError("invalid vendor page context")
    if source["kind"] == "vendor-context-v1":
        expected_source = {"kind", "receipt_sha256", "receipt_row", "request_fingerprint", "run_id",
                           "collected_at", "profile_sha256"}
        if (set(source) != expected_source or type(source.get("receipt_row")) is not int
                or source["receipt_row"] != value["donor_index"]
                or any(type(source.get(name)) is not str or not _SHA256.fullmatch(source[name])
                       for name in ("receipt_sha256", "request_fingerprint", "profile_sha256"))
                or type(source.get("run_id")) is not str or not 0 < len(source["run_id"]) <= 128
                or type(source.get("collected_at")) is not str or len(source["collected_at"]) > 64):
            raise ValueError("invalid vendor page context")
    own_from = exact_key(url_from) if isinstance(url_from, str) else None
    target = _subject_target(value.get("url_to"), subject)
    target_keys = {exact_key(item) for item in targets if isinstance(item, str)}
    if (own_from is None or target_safety(url_from) is not None or value.get("url_from") != own_from or target is None
            or value["url_to"] != target or target not in target_keys):
        raise ValueError("vendor page context does not match the reading")
    # Canonical JSON copying prevents later mutation of the caller's nested source object.
    try:
        return json.loads(json.dumps(dict(value), ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError, UnicodeError):
        raise ValueError("invalid vendor page context") from None
