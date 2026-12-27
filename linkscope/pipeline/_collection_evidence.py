"""Private collection evidence, independent of the replaceable continuation log.

This artifact never authorizes resume, delivery or requests. Missing evidence
stays unknown. Only typed scalars and closed identifiers cross this boundary.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Mapping, Sequence

from linkscope.sources._exact_run import DIAGNOSTIC_REASONS
from linkscope.sources._safe_diagnostics import balance_diagnostic

NAME = "collection-diagnostics.json"
_LIMIT = 256
_NUMBERS = ("requested_rows", "returned_rows", "per_row_units", "planned_upper_units",
            "measured_units", "modeled_units")
_ENDPOINTS = frozenset({"domain-rating", "backlinks-stats", "metrics", "url-rating",
                        "top-pages", "all-backlinks", "organic-keywords", "anchors",
                        "refdomains-exact-nonspam"})
_CALLS = frozenset({"domain_rating", "backlink_stats", "organic_metrics", "homepage_url_rating",
                    "top_pages", "classification_backlinks", "organic_keywords", "anchors",
                    "url_rating_history", "exact_non_spam_refdomains"})
_PREFLIGHT = frozenset({"ok", "skipped_by_operator", "unknown_balance", "insufficient_after_dept",
                        "dept_reservation_exceeds_balance"})


def _integer(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**63 - 1 else None


def _host(value: Any) -> str | None:
    if type(value) is str and len(value) <= 253 and re.fullmatch(r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+", value):
        return value.lower()
    return None


def snapshot(source: Any) -> dict[str, Any]:
    """Optional capability; diagnostic access cannot replace a source failure."""
    try:
        reader = getattr(source, "_exact_nonspam_diagnostics", None)
        value = reader() if callable(reader) else None
        return value if type(value) is dict else {}
    except Exception:
        return {}


def begin(dest: Path, source: Any) -> dict[str, Any]:
    # Recollection invalidates stale evidence; continuation never calls here.
    try:
        dest.with_name(NAME).unlink(missing_ok=True)
    except OSError:
        pass
    return snapshot(source)


def _exact(value: Mapping[str, Any], subjects: Sequence[str]) -> dict[str, Any]:
    result = {name: _integer(value.get(name)) for name in (
        "row_budget", "unit_budget", "attempted_rows", "attempted_units", "observed_units")}
    result.update({name: value.get(name) if type(value.get(name)) is bool else None
                   for name in ("bounded", "budget_refused")})
    reasons = value.get("reasons")
    result["reasons"] = [
        {"reason": row["reason"], "subject": row.get("subject") if row.get("subject") in subjects else None,
         "http_status": _status(row.get("http_status"))}
        for row in (reasons[:64] if type(reasons) is list else [])
        if type(row) is dict and type(row.get("reason")) is str and row["reason"] in DIAGNOSTIC_REASONS
    ]
    outcomes = value.get("reader_results")
    result["reader_results"] = {host: _integer(outcomes[host]) for host in subjects
                                if type(outcomes) is dict and host in outcomes}
    return result


def _status(value: Any) -> int | None:
    return value if type(value) is int and (value == 0 or 100 <= value <= 599) else None


def _preflight(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    row = next((row for row in rows if row.get("kind") == "preflight"), None)
    if row is None:
        return None
    return {
        "allowed": row.get("allowed") if type(row.get("allowed")) is bool else None,
        "reason": row.get("reason") if type(row.get("reason")) is str and row["reason"] in _PREFLIGHT else "unknown",
        **{name: _integer(row.get(name)) for name in (
            "needed", "measured", "effective", "operator_ceiling", "remaining_after_dept")},
        "measurement_diagnostic": balance_diagnostic(row.get("measurement_diagnostic")),
    }


def persist(*, dest: Path, run_id: str, domain: str, competitors: Sequence[str] | None,
            source: Any, before: Mapping[str, Any], telemetry: Sequence[Any], result: Any) -> None:
    """Best-effort private evidence. Collection decisions/exceptions keep priority."""
    try:
        document = result.document if result is not None else None
        profiles = ([document.get("client"), *(document.get("competitors") or [])]
                    if isinstance(document, Mapping) else [])
        hosts = ([row.get("domain") for row in profiles if isinstance(row, Mapping)]
                 if profiles else [domain, *(competitors or [])])
        all_subjects = list(dict.fromkeys(host for item in hosts if (host := _host(item))))
        subjects = all_subjects[:64]
        after = snapshot(source)
        fresh = (after.get("managed") is True and _integer(after.get("generation")) is not None
                 and after.get("generation") != before.get("generation"))
        ledger = []
        totals = {name: 0 for name in _NUMBERS}
        for entry in telemetry:
            # Never call to_dict(): it includes vendor headers and free text.
            row = entry if isinstance(entry, Mapping) else vars(entry) if hasattr(entry, "__dict__") else None
            get = row.get if row is not None else lambda name: getattr(entry, name, None)
            endpoint = get("endpoint")
            if type(endpoint) is not str or endpoint not in _ENDPOINTS:
                endpoint = "unknown"
            numbers = {name: _integer(get(name)) for name in _NUMBERS}
            for name, number in numbers.items():
                totals[name] = totals[name] + number if totals[name] is not None and number is not None else None
            ledger.append({"endpoint": endpoint, **numbers, "status_code": _status(get("status_code")),
                           "failed": get("failed") if type(get("failed")) is bool else None})
        calls = result.call_log if result is not None else []
        safe_calls = [{"call": row["call"], "subject": row.get("subject") if row.get("subject") in subjects else None,
                       "status_code": _status(row.get("status_code"))}
                      for row in calls if type(row) is dict and type(row.get("call")) is str and row["call"] in _CALLS]
        raw_hash = None
        if dest.is_file():
            with dest.open("rb") as handle:
                raw_hash = hashlib.file_digest(handle, "sha256").hexdigest()
        payload = {
            "version": 1, "kind": "private_collection_diagnostics",
            "collection_run_id": run_id if type(run_id) is str and re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", run_id) else None,
            "subjects": subjects, "subjects_omitted": max(0, len(all_subjects) - 64), "raw_sha256": raw_hash,
            "collection_returned": result is not None,
            "published_exact": {
                row["domain"]: _integer(row.get("metrics", {}).get("referring_domains_non_spam", {}).get("value"))
                for row in profiles if isinstance(row, Mapping) and row.get("domain") in subjects
            },
            "exact": _exact(after, subjects) if fresh else None,
            "preflight": _preflight(calls),
            "ledger": ledger[-_LIMIT:], "ledger_entries": len(ledger),
            "ledger_omitted": max(0, len(ledger) - _LIMIT), "recorded_totals": totals,
            "calls": safe_calls[-_LIMIT:], "calls_omitted": max(0, len(safe_calls) - _LIMIT),
            "billing_note": "Recorded ledger units only; missing/error billing remains unknown.",
        }
        data = json.dumps(payload, ensure_ascii=True, indent=2).encode() + b"\n"
        if len(data) > 160000:
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=".collection-diagnostics-", delete=False) as handle:
                temporary = Path(handle.name)
                os.fchmod(handle.fileno(), 0o600)
                handle.write(data)
            temporary.replace(dest.with_name(NAME))
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    except Exception:
        # Diagnostics must never mask the original credential/deadline/cancel failure.
        return
