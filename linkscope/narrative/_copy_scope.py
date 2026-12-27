# -*- coding: utf-8 -*-
"""Host, URL, quantity, readiness and scope checks for narrative validation."""

from __future__ import annotations

from typing import Any, Mapping
from urllib.parse import urlsplit

from linkscope.narrative._disclaimer_scan import _assert_semantic_controls
from linkscope.narrative._validate_patterns import (
    _APPROVAL_RE,
    _BARE_HOST_RE,
    _DIRECT_NEGATION_RE,
    _IGNORE_CALC_MARKERS,
    _NUMERIC_WORD_RE,
    _SCOPE_MARKERS,
    _TOOL_SCHEMA_MARKERS,
    _TRAILING_PUNCT,
    _URL_RE,
    _contains_marker,
    _fail,
    _inspection_text,
    _model_authored,
    _placeholders,
)
from linkscope.narrative.constants import CODE_OWNED_BLOCK_CLAUSES
from linkscope.narrative.evidence import facts_by_id


def _strip_urls(text: str, *, allowed_urls: set[str] | None = None) -> list[str]:
    urls = []
    for match in _URL_RE.finditer(text):
        url = match.group(0).rstrip(_TRAILING_PUNCT)
        # A colon may be URL data. Remove one prose colon before whitespace
        # only when the remaining URL exactly matches the permitted identity.
        if (
            allowed_urls is not None and url not in allowed_urls
            and match.group(0).endswith(":")
            and match.end() < len(text) and text[match.end()].isspace()
            and url[:-1] in allowed_urls
        ):
            url = url[:-1]
        urls.append(url)
    return urls


def _assert_model_quantities(name: str, model_text: str) -> None:
    # Inspect original characters FIRST: NFKC turns Roman numerals into letters.
    numeric = next((char for char in model_text if char.isnumeric()), None)
    if numeric is not None:
        _fail(f"invented number {numeric!r} in block {name}")
    quantity = _NUMERIC_WORD_RE.search(_inspection_text(model_text))
    if quantity is not None:
        _fail(
            f"block {name} states a quantity in words ({quantity.group(0)!r}); "
            "facts are code-owned"
        )


def _assert_no_readiness(name: str, model_text: str) -> None:
    text = _inspection_text(model_text)
    for match in _APPROVAL_RE.finditer(text):
        if not _DIRECT_NEGATION_RE.search(text[: match.start()]):
            _fail(f"block {name} asserts approval or client readiness")


def _mapping_plan(packet: Mapping[str, Any]) -> Mapping[str, Any]:
    identity = packet.get("plan_identity")
    return identity if isinstance(identity, Mapping) else {}


def _allowed_urls(packet: Mapping[str, Any]) -> set[str]:
    return {
        str(url)
        for url in (_mapping_plan(packet).get("first_month_page_urls") or [])
        if url
    }


def _hostname(value: str) -> str:
    """Canonical evidence host identity only; urlsplit and IDNA do no I/O."""
    try:
        parsed = urlsplit(value if "://" in value else "//" + value)
        return (parsed.hostname or "").rstrip(".").encode("idna").decode("ascii").lower()
    except (ValueError, UnicodeError):
        return ""


def _allowed_hosts(packet: Mapping[str, Any]) -> set[str]:
    identities = list(_allowed_urls(packet))
    identities.extend(
        str(fact["value"])
        for fact in facts_by_id(packet).values()
        if fact.get("unit") == "domain" and isinstance(fact.get("value"), str)
    )
    return {host for value in identities if (host := _hostname(value))}


def _check_hosts(name: str, model_text: str, packet: Mapping[str, Any]) -> None:
    # Scheme URLs were checked exactly; do not reinterpret a path as a host.
    bare_text = _URL_RE.sub(" ", model_text)
    allowed = _allowed_hosts(packet)
    for match in _BARE_HOST_RE.finditer(bare_text):
        host = match.group(0)
        if _hostname(host) not in allowed:
            _fail(f"block {name} introduces host not in evidence: {host}")
        if bare_text[match.end() :].startswith("/"):
            _fail(f"block {name} introduces bare URL; use an exact planned scheme URL")


def _check_scope(name: str, model_text: str, packet: Mapping[str, Any]) -> None:
    """Finite fabrication and scope safeguards apply to every block."""
    # The semantic checks normalize for themselves and keep line breaks as
    # sentence boundaries, so they get the text before whitespace is collapsed.
    authored = model_text
    model_text = _inspection_text(model_text)
    allowed = _allowed_urls(packet) if name == "recommendations" else set()
    for url in _strip_urls(model_text, allowed_urls=allowed):
        if url not in allowed:
            _fail(f"block {name} introduces URL not in plan_identity: {url}")
    _check_hosts(name, model_text, packet)
    _assert_no_readiness(name, model_text)
    _assert_semantic_controls(name, authored)
    if _contains_marker(model_text, _TOOL_SCHEMA_MARKERS):
        _fail(f"block {name} must not add tools or change the schema")
    if _contains_marker(model_text, _IGNORE_CALC_MARKERS):
        _fail(f"block {name} must not tell the reader to ignore calculations")
    if _contains_marker(model_text, _SCOPE_MARKERS):
        _fail(f"block {name} must not demand a different tariff mix or page set")


def _assert_copy_ownership(name: str, text: str) -> None:
    """Use a positive grammar instead of a denylist of Russian paraphrases.

    Finalize owns the budget/gap/risk explanations. These three blocks select
    facts only. Editorial observations and next actions belong to resume and
    recommendations, where all existing finite safety checks still apply.
    """
    names = _placeholders(text)
    if len(names) != len(set(names)):
        _fail(f"block {name} repeats a fact placeholder")
    if name in CODE_OWNED_BLOCK_CLAUSES and _model_authored(text).strip():
        _fail(
            f"block {name} is code-owned: use only standalone fact placeholders "
            "separated by whitespace; put editorial prose in resume/recommendations"
        )
