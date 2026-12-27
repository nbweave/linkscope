# -*- coding: utf-8 -*-
"""The context a DOM reading was computed from (contract LIVE-DONOR-READS-20261004 section 12.3).

A reading is a function of the bytes (its capture) and of exactly these inputs: the requested url_from and the
effective final URL (the base of relative links), the subject, the transport encoding label and the targets. The
producer (dom_reading), the session and final admission each build the same context from the row's own inputs and
compare it, and context_sha256 binds it to the capture. This module is a leaf: stdlib and linkscope.pagereads.evidence.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from typing import Any

from linkscope.pagereads.evidence import exact_key


def _key(url: Any) -> str | None:
    """The exact key of a URL string (the string itself when it has none); None for anything else."""
    return (exact_key(url) or url) if isinstance(url, str) else None


def reading_context(url_from: Any, final_url: Any, subject: Any, transport_encoding: Any,
                    targets: Iterable[Any], *, vendor_page_context: Mapping[str, Any] | None = None) -> dict[str, Any]:
    keys = {key for key in map(_key, targets) if key is not None}
    context = {"url_from": _key(url_from), "final_url": _key(final_url), "subject": subject,
               "transport_encoding": transport_encoding if isinstance(transport_encoding, str) else None,
               "targets": sorted(keys)}
    if vendor_page_context is not None:
        # The optional versioned extension is omitted entirely for legacy callers, preserving their hashes.
        context["vendor_page_context"] = json.loads(json.dumps(dict(vendor_page_context), allow_nan=False))
    return context


def context_sha256(capture: Any, context: Any) -> str:
    text = json.dumps({"capture": capture, **context}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
