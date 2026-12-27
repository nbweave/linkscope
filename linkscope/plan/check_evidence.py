# -*- coding: utf-8 -*-
"""Conservative reconciliation of caller-supplied page-check evidence.

The operational ``PageChecker`` already emits one reconciled outcome per
candidate URL. Direct callers may instead inject arbitrary ``page_checks``
rows into ``build_plan``. SA-05 must not make the safety result depend on row
order, so duplicate observations are reduced here before the existing plan
index is built.

A conflicting duplicate is represented as unavailable evidence (all mandatory
check facts become ``None``). This is intentionally fail-closed: a later good
row cannot erase an earlier contradictory observation merely by appearing last.
"""

from __future__ import annotations

from datetime import datetime
import re
from typing import Any, Mapping, Sequence

from linkscope.plan.models import PageCheck
from linkscope.plan.support import _as_bool, _as_str, _norm_url

_MANDATORY_FIELDS = ("response_code", "indexable", "has_redirect")
_OPTIONAL_FIELDS = (
    "checked_at",
    "redirect_target",
    "is_commercial",
    "is_informational",
    "page_gap",
)
_RFC3339_CHECKED_AT = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?"
    r"(?:[Zz]|(?P<offset_sign>[+-])(?P<offset_hour>\d{2}):"
    r"(?P<offset_minute>\d{2}))$"
)


def reconcile_supplied_page_checks(
    rows: Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, Any]] | None:
    """Return order-independent check evidence for direct/injected callers.

    ``None`` and an empty sequence keep their historical meaning (no checks
    supplied). A non-empty but unusable sequence remains non-empty so the plan
    still knows that a checker dataset was supplied and therefore excludes all
    pages rather than falling back to demo ``not_checked`` behavior.
    """
    if rows is None:
        return None
    source_rows = list(rows)
    if not source_rows:
        return []

    groups: dict[str, list[Mapping[str, Any]]] = {}
    for row in source_rows:
        if not isinstance(row, Mapping) or not row.get("url"):
            continue
        key = _norm_url(str(row["url"]))
        if not key:
            continue
        groups.setdefault(key, []).append(row)

    reconciled = [_reconcile_group(url, group) for url, group in groups.items()]
    # Preserve "checks were supplied" even when every row was malformed.
    return reconciled or [{}]


def is_valid_checked_at(value: Any) -> bool:
    """Validate the strict RFC3339 subset admitted by the delivery gate.

    ``jsonschema.FormatChecker`` accepts ISO-8601 extensions such as a space
    separator, a missing timezone and invalid calendar/time fields on some
    dependency versions. Client evidence must instead carry an unambiguous
    instant: ``T``/``t`` plus ``Z``/``z`` or an explicit numeric offset.
    Calendar, clock and offset ranges are then checked by ``datetime``.

    Leap-second timestamps are rejected conservatively because Python cannot
    validate whether a particular date has an announced leap second. That is
    safe for this admission boundary: a checker can emit the next ordinary
    representable instant instead of authorizing ambiguous evidence.
    """
    if not isinstance(value, str):
        return False
    text = value
    match = _RFC3339_CHECKED_AT.fullmatch(text)
    if match is None:
        return False
    if match["offset_hour"] is not None and (
        int(match["offset_hour"]) > 23 or int(match["offset_minute"]) > 59
    ):
        return False
    normalized = text.replace("t", "T", 1)
    if normalized.endswith(("Z", "z")):
        normalized = f"{normalized[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return False
    return parsed.tzinfo is not None


def page_check_allows_client_plan(check: PageCheck | None) -> bool:
    """Return whether one observed check may participate in a client plan.

    Keep this predicate close to evidence normalization so page selection can
    apply it *before* ranking/truncation. Otherwise an invalid high-ranked page
    can occupy a ``max_pages`` slot and prevent a lower-ranked valid page from
    being considered even though a valid plan could still be assembled.
    """
    return (
        check is not None
        and type(check.response_code) is int
        and check.response_code == 200
        and check.indexable is True
        and check.has_redirect is False
        and is_valid_checked_at(check.checked_at)
    )


def _reconcile_group(
    url: str,
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    normalized = [_normalized_row(url, row) for row in rows]
    signatures = {
        tuple(row[field] for field in _MANDATORY_FIELDS) for row in normalized
    }
    if len(signatures) != 1:
        return _conflict_row(url)

    result: dict[str, Any] = {"url": url}
    for field in _MANDATORY_FIELDS:
        result[field] = normalized[0][field]
    for field in _OPTIONAL_FIELDS:
        result[field] = _consensus([row[field] for row in normalized])
    return result


def _normalized_row(url: str, row: Mapping[str, Any]) -> dict[str, Any]:
    response_code = row.get("response_code")
    checked_at = row.get("checked_at")
    return {
        "url": url,
        # HTTP status is admission evidence, not a generic numeric metric. Do
        # not coerce strings/floats (for example 200.9 -> 200): malformed input
        # must remain unavailable and fail closed.
        "response_code": response_code if type(response_code) is int else None,
        "indexable": _as_bool(row.get("indexable")),
        "has_redirect": _as_bool(row.get("has_redirect")),
        # A timestamp is admission evidence. Preserve the caller's exact text
        # so surrounding whitespace cannot be normalised into a valid instant
        # before the strict RFC3339 predicate sees it.
        "checked_at": checked_at if isinstance(checked_at, str) else None,
        "redirect_target": _as_str(row.get("redirect_target")),
        "is_commercial": _as_bool(row.get("is_commercial")),
        "is_informational": _as_bool(row.get("is_informational")),
        # ``_index_checks`` owns Decimal coercion and validation for page_gap.
        # Here we only require duplicate rows to agree on the raw observation.
        "page_gap": row.get("page_gap"),
    }


def _conflict_row(url: str) -> dict[str, Any]:
    return {
        "url": url,
        "response_code": None,
        "indexable": None,
        "has_redirect": None,
        "checked_at": None,
        "redirect_target": None,
        "is_commercial": None,
        "is_informational": None,
        "page_gap": None,
    }


def _consensus(values: Sequence[Any]) -> Any:
    if not values:
        return None
    first = values[0]
    return first if all(value == first for value in values[1:]) else None
