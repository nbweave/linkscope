"""Finite diagnostics only: never copy vendor values or exception messages."""

from __future__ import annotations

from typing import Any, Mapping

from linkscope.sources.base import SourceError, SourceHttpError, SourceTimeout, as_int

RECEIPT_CATEGORIES = frozenset({
    "malformed", "wrong_type", "oversized", "missing_identity", "out_of_scope",
    "privacy_unknown_uri", "credential_in_uri", "packet_limit",
})
RECEIPT_FIELDS = frozenset({
    "response", "backlinks", "receipt", "url_from", "url_to", "root_name_source",
    "link_type", "page_type_source", "page_category_source", "snippet_left", "snippet_right",
    "is_content", "is_dofollow", "is_spam", "powered_by", "domain_rating_source",
})
BALANCE_FIELDS = ("workspace_limit", "workspace_usage", "key_limit", "key_usage")
_BALANCE_SOURCE_FIELDS = ("units_limit_workspace", "units_usage_workspace",
                          "units_limit_api_key", "units_usage_api_key")
BALANCE_CATEGORIES = frozenset({
    "source_unavailable", "http_error", "transport_timeout", "transport_connection",
    "response_decode_error", "source_error", "unexpected_error", "response_malformed",
    "provider_error", "parsed_balance_unknown", "balance_known",
})
EXCEPTION_CLASSES = frozenset({"SourceHttpError", "SourceTimeout", "TimeoutError",
                               "ConnectionError", "ValueError", "TypeError", "SourceError", "OtherError"})


def receipt_diagnostic(value: Any) -> dict[str, Any] | None:
    """Validate a complete projection; reject unknown strings and extra keys."""
    keys = {"category", "field", "row_index", "received_rows"}
    if type(value) is not dict or set(value) != keys:
        return None
    if type(value["category"]) is not str or value["category"] not in RECEIPT_CATEGORIES:
        return None
    if value["field"] is not None and (type(value["field"]) is not str or value["field"] not in RECEIPT_FIELDS):
        return None
    for name, maximum in (("row_index", 99), ("received_rows", 101)):
        item = value[name]
        if item is not None and (type(item) is not int or not 0 <= item <= maximum):
            return None
    return dict(value)


def refused_receipt(receipt: Any) -> dict[str, Any] | None:
    """Legacy receipts retain their finite reason even without new metadata."""
    if type(receipt) is not dict or receipt.get("outcome") != "refused":
        return None
    supplied = receipt_diagnostic(receipt.get("diagnostic"))
    if supplied is not None and supplied["category"] == receipt.get("reason"):
        return supplied
    reason = receipt.get("reason")
    if type(reason) is not str or reason not in RECEIPT_CATEGORIES:
        return None
    count = receipt.get("received_rows")
    return dict(category=reason, field=None, row_index=None,
                received_rows=min(count, 101) if type(count) is int and count >= 0 else None)


def balance_diagnostic(value: Any) -> dict[str, Any] | None:
    if type(value) is not dict or set(value) != {"category", "http_status", "exception_class", "fields"}:
        return None
    if type(value["category"]) is not str or value["category"] not in BALANCE_CATEGORIES:
        return None
    name, status, fields = value["exception_class"], value["http_status"], value["fields"]
    if name is not None and (type(name) is not str or name not in EXCEPTION_CLASSES):
        return None
    if status is not None and (type(status) is not int or not 100 <= status <= 599):
        return None
    if fields is not None:
        if type(fields) is not dict or set(fields) != set(BALANCE_FIELDS):
            return None
        if any(type(item) is not str or item not in {"missing", "null", "invalid", "present"}
               for item in fields.values()):
            return None
    return dict(category=value["category"], http_status=status, exception_class=name,
                fields=None if fields is None else dict(fields))


def balance_result(category: str, *, fields=None, exception_class=None, http_status=None):
    return balance_diagnostic(dict(category=category, fields=fields,
                                   exception_class=exception_class, http_status=http_status))


def balance_exception(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, SourceHttpError):
        status = exc.status_code
        return balance_result("http_error", exception_class="SourceHttpError",
                              http_status=status if type(status) is int and 100 <= status <= 599 else None)
    # The request owner wraps an exhausted connection in SourceTimeout.
    if isinstance(exc, ConnectionError) or isinstance(exc.__cause__, ConnectionError):
        return balance_result("transport_connection", exception_class="ConnectionError")
    if isinstance(exc, TimeoutError):
        return balance_result("transport_timeout", exception_class="SourceTimeout" if isinstance(exc, SourceTimeout) else "TimeoutError")
    if isinstance(exc, (ValueError, TypeError)):
        return balance_result("response_decode_error", exception_class="ValueError" if isinstance(exc, ValueError) else "TypeError")
    if isinstance(exc, SourceError):
        return balance_result("source_error", exception_class="SourceError")
    return balance_result("unexpected_error", exception_class="OtherError")


def parsed_balance(body: Any, remaining: Any) -> dict[str, Any]:
    if isinstance(body, Mapping) and "error" in body:
        return balance_result("provider_error")
    if not isinstance(body, Mapping) or not isinstance(body.get("limits_and_usage"), Mapping):
        return balance_result("response_malformed")
    inner = body["limits_and_usage"]
    states = {}
    for alias, name in zip(BALANCE_FIELDS, _BALANCE_SOURCE_FIELDS):
        value = inner.get(name)
        states[alias] = ("missing" if name not in inner else "null" if value is None
                        else "present" if as_int(value) is not None else "invalid")
    return balance_result("balance_known" if remaining is not None else "parsed_balance_unknown", fields=states)
