"""Durable refusal projection, bound to one existing classification queue."""

from __future__ import annotations

import re

from linkscope.pipeline import _vendor_classification_jobs as jobs
from linkscope.sources._safe_diagnostics import receipt_diagnostic

NAME = "collection-diagnostic.json"
CONTRACT = {"id": "collection-failure-diagnostic", "version": 1}
MAX_BYTES = 2048


def read_collection_diagnostic(queue):
    """Absence, legacy queues and invalid sidecars never imply recovery."""
    try:
        root = jobs._path(queue)
        value = jobs._json(root / NAME, MAX_BYTES)
        if type(value) is not dict or set(value) != {"contract", "session_sha256", "diagnostic"}:
            return None
        session = value["session_sha256"]
        if (type(value["contract"]) is not dict or value["contract"] != CONTRACT
                or type(value["contract"].get("version")) is not int or type(session) is not str
                or re.fullmatch(r"[0-9a-f]{64}", session) is None):
            return None
        state = jobs._json(root / "state.json", jobs.MAX_STATE_BYTES)
        if (type(state) is not dict or state.get("contract") != jobs.CONTRACT
                or state.get("session_sha256") != session
                or type(state.get("binding")) is not dict
                or jobs.context.digest(state["binding"]) != session):
            return None
        diagnostic = receipt_diagnostic(value["diagnostic"])
        if diagnostic is None:
            return None
        return dict(contract=dict(CONTRACT), session_sha256=session, diagnostic=diagnostic)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return None


def persist_collection_diagnostic(queue, diagnostic):
    """Serialize only allowlisted metadata before collection unwinds."""
    safe = receipt_diagnostic(diagnostic)
    if safe is None:
        raise ValueError("invalid collection diagnostic")
    with jobs._locked(queue) as root:
        state = jobs._load(root)
        if read_collection_diagnostic(root) is not None:
            return
        record = dict(contract=dict(CONTRACT), session_sha256=state["session_sha256"], diagnostic=safe)
        payload = jobs._bytes(record)
        if len(payload) > MAX_BYTES:
            raise ValueError("collection diagnostic limit")
        jobs._atomic(root / NAME, payload)
