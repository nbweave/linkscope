"""Ahrefs billing evidence and ordered telemetry, extending the Wave 5 seam.

The source owns its lock, counters, ledger and capture context. These operations
interpret allowlisted billing headers and apply or buffer immutable charges;
they do not admit requests, retry them or decide exact-population completeness.
``api`` keeps the facade's helpers, types and context variable late-bound.
"""

from __future__ import annotations

from types import ModuleType
from typing import TYPE_CHECKING, Any, Mapping, Sequence

if TYPE_CHECKING:
    from linkscope.sources.ahrefs import AhrefsSource, RequestTelemetry


def coerce_vendor_cache_value(api: ModuleType, raw_val: Any) -> str | None:
    if not isinstance(raw_val, str):
        return None
    text = raw_val.strip().casefold()
    if text in api._VENDOR_CACHE_VALUES:
        return text
    return None


def coerce_vendor_numeric_value(raw_val: Any) -> int | None:
    if isinstance(raw_val, int) and not isinstance(raw_val, bool):
        if raw_val >= 0:
            return raw_val
        return None
    if isinstance(raw_val, str):
        text = raw_val.strip()
        if text.isdigit():
            try:
                num = int(text)
            except (ValueError, TypeError):
                return None
            if num >= 0:
                return num
    return None


def parse_vendor_headers(api: ModuleType, headers: Any) -> dict[str, int | str]:
    """Retain only normalized cache evidence and strict non-negative integers."""
    if not isinstance(headers, api.Mapping):
        return {}
    parsed: dict[str, int | str] = {}
    for raw_key, raw_val in headers.items():
        if not isinstance(raw_key, str):
            continue
        norm_key = raw_key.strip().lower()
        if norm_key not in api._ALLOWLISTED_VENDOR_HEADERS:
            continue
        if norm_key == api._VENDOR_CACHE_HEADER:
            cache_val = api._coerce_vendor_cache_value(raw_val)
            if cache_val is not None:
                parsed[norm_key] = cache_val
            continue
        num_val = api._coerce_vendor_numeric_value(raw_val)
        if num_val is not None:
            parsed[norm_key] = num_val
    return parsed


def normalize_headers(
    headers: Mapping[str, int | str] | None,
) -> tuple[tuple[str, int | str], ...]:
    if not headers:
        return ()
    return tuple(sorted(headers.items(), key=lambda item: item[0]))


def commit_collection_telemetry(
    self: AhrefsSource, entries: Sequence[RequestTelemetry]
) -> None:
    """Apply immutable charges atomically in coordinator-defined order."""
    with self._state_lock:
        for telemetry in entries:
            self.planned_upper_units += telemetry.planned_upper_units
            self.requested_rows += telemetry.requested_rows
            self.returned_rows += telemetry.returned_rows
            self.measured_units += telemetry.measured_units
            self.units_consumed = self.measured_units
            if not telemetry.failed:
                self.paid_calls += 1
            self.ledger.append(telemetry)


def charge(
    self: AhrefsSource,
    api: ModuleType,
    cost_key: str,
    requested_rows: int,
    returned_rows: int,
    per_row: int | None = None,
    headers: Mapping[str, int | str] | None = None,
) -> None:
    table = self._per_row_table()
    price = per_row if per_row is not None else table.get(cost_key, 1)
    planned = api.unit_cost(requested_rows, price)
    # A successful paid request carries the vendor's base cost even when
    # its list is empty. The multiplier, however, uses observed rows.
    modeled = max(api.unit_cost(returned_rows, price), 50)
    vendor_dict = dict(headers or {})
    actual = vendor_dict.get("x-api-units-cost-total-actual")
    if isinstance(actual, int) and not isinstance(actual, bool) and actual >= 0:
        measured = actual
    elif vendor_dict.get("x-api-cache") == "hit":
        # Documented cache hits consume no units. Actual usage, when
        # supplied, remains authoritative; modeled cost is kept separate.
        measured = 0
    else:
        measured = modeled
    telemetry = api.RequestTelemetry(
        endpoint=cost_key,
        requested_rows=requested_rows,
        returned_rows=returned_rows,
        per_row_units=price,
        planned_upper_units=planned,
        measured_units=measured,
        modeled_units=modeled,
        headers=api._normalize_headers(vendor_dict),
    )
    capture = api._TELEMETRY_CAPTURE.get()
    if capture is not None and capture[0] is self:
        capture[1].append(telemetry)
        return
    self._commit_collection_telemetry((telemetry,))


def consume_response(
    self: AhrefsSource,
    api: ModuleType,
    resp: Any,
    *,
    cost_key: str | None,
    rows: int,
    per_row: int | None,
    charge: bool,
) -> Any:
    """Decode, inspect headers, then charge observed rows, in that order.

    Free calls still inspect headers. Failed decoding or header access never
    reaches row counting, and successful consumption returns the body itself.
    """
    body = api._as_json(resp)
    resp_headers = getattr(resp, "headers", None)
    vendor_headers = api._parse_vendor_headers(resp_headers)
    if charge and cost_key:
        self._charge(
            cost_key,
            requested_rows=rows,
            returned_rows=api._returned_row_count(body, cost_key),
            per_row=per_row,
            headers=vendor_headers,
        )
    return body


def record_budget_refusal(self: AhrefsSource, api: ModuleType) -> None:
    """Record an already-decided aggregate refusal without paid-call units."""
    telemetry = api.RequestTelemetry(
        endpoint=api.COST_KEY_REFDOMAINS_EXACT,
        requested_rows=0,
        returned_rows=0,
        per_row_units=0,
        planned_upper_units=0,
        measured_units=0,
        modeled_units=0,
        status_code=0,
        error="exact non-spam aggregate row budget refused",
        failed=True,
    )
    capture = api._TELEMETRY_CAPTURE.get()
    if capture is not None and capture[0] is self:
        capture[1].append(telemetry)
        return
    self._commit_collection_telemetry((telemetry,))


def record_exact_refusal(
    self: AhrefsSource, api: ModuleType, status_code: int
) -> None:
    """Persist a refused request as redacted, zero-unit telemetry."""
    telemetry = api.RequestTelemetry(
        endpoint=api.COST_KEY_REFDOMAINS_EXACT,
        requested_rows=0,
        returned_rows=0,
        per_row_units=0,
        planned_upper_units=0,
        measured_units=0,
        modeled_units=0,
        status_code=int(status_code),
        error="exact non-spam refdomains request refused",
        failed=True,
    )
    capture = api._TELEMETRY_CAPTURE.get()
    if capture is not None and capture[0] is self:
        capture[1].append(telemetry)
        return
    self._commit_collection_telemetry((telemetry,))


def record_bounded_error_fee(
    self: AhrefsSource, api: ModuleType, resp: Any, *, rows: int, price: int,
) -> bool:
    """Retain explicit failed-response billing without guessing absent fees.

    Only the managed bounded path calls this helper. An error body supplies no
    usable population rows, and no error-billing model is inferred from them.
    A valid actual-cost header, including zero, is independent vendor evidence.
    """
    headers = api._parse_vendor_headers(getattr(resp, "headers", None))
    actual = headers.get("x-api-units-cost-total-actual")
    if actual is None:
        return False
    telemetry = api.RequestTelemetry(
        endpoint=api.COST_KEY_REFDOMAINS_EXACT,
        requested_rows=rows,
        returned_rows=0,
        per_row_units=price,
        planned_upper_units=api.unit_cost(rows, price),
        measured_units=actual,
        modeled_units=0,
        headers=api._normalize_headers(headers),
        status_code=int(resp.status_code),
        error="exact non-spam error response billed by vendor",
        failed=True,
    )
    capture = api._TELEMETRY_CAPTURE.get()
    if capture is not None and capture[0] is self:
        capture[1].append(telemetry)
    else:
        self._commit_collection_telemetry((telemetry,))
    return True
