# -*- coding: utf-8 -*-
"""SA-05 client-delivery policy for selected page-check evidence.

The published plan schema already contains the evidence needed by the delivery
boundary, so SA-05 does not add a parallel readiness flag to ``plan.json``.
``client_page_checks_ready`` is the pure policy function: it consumes one plan
document and returns a deterministic boolean.

The current SA-01 disposition API predates SA-05 and receives only the workbook
path, not the in-memory plan document. ``load_page_check_readiness`` is a narrow
local-artifact adapter for that legacy seam. It never performs network I/O and
fails closed once a real workbook exists but its sibling ``plan.json`` is
missing or invalid.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from linkscope.plan.check_evidence import is_valid_checked_at
from linkscope.plan.support import _host_of, _is_homepage_url, _norm_url

_EXPECTED_STRATEGY_MONTHS = 6


def _expected_client_homepage(plan: Mapping[str, Any]) -> str | None:
    settings = plan.get("settings")
    if not isinstance(settings, Mapping):
        return None
    expected_homepage = settings.get("client_homepage_url")
    if (
        not isinstance(expected_homepage, str)
        or not _host_of(expected_homepage)
        or not _is_homepage_url(expected_homepage, _host_of(expected_homepage))
    ):
        return None
    return _norm_url(expected_homepage)


def _first_month_ready(first_month: Any, expected_homepage: str) -> bool:
    if not isinstance(first_month, Mapping) or not first_month:
        return False

    first_rows: list[Mapping[str, Any]] = []
    for block in first_month.values():
        if not isinstance(block, Mapping):
            return False
        rows = block.get("rows")
        if not isinstance(rows, list) or not rows:
            return False
        if not all(isinstance(row, Mapping) for row in rows):
            return False
        if not any(
            _first_month_row_passes(row)
            and isinstance(row.get("url"), str)
            and _norm_url(str(row["url"])) == expected_homepage
            for row in rows
        ):
            return False
        first_rows.extend(rows)
    return all(_first_month_row_passes(row) for row in first_rows)


def _strategy_ready(strategy: Any) -> bool:
    if not isinstance(strategy, Mapping):
        return False
    months = strategy.get("months")
    if not isinstance(months, list) or len(months) != _EXPECTED_STRATEGY_MONTHS:
        return False

    strategy_pages: list[Mapping[str, Any]] = []
    for month in months:
        if not isinstance(month, Mapping):
            return False
        pages = month.get("pages")
        if not isinstance(pages, list) or not pages:
            return False
        if not all(isinstance(page, Mapping) for page in pages):
            return False
        strategy_pages.extend(pages)
    return all(_observed_page_passes(page) for page in strategy_pages)


def client_page_checks_ready(plan: Any) -> bool:
    """Return whether every serialized client-plan page has complete evidence.

    This is intentionally stricter than "all rows I happened to find pass".
    The four tariff blocks and six strategy months must actually be present,
    and every selected page must prove URL identity, HTTP 200,
    ``indexable=True``, ``has_redirect=False`` and a valid timezone-aware
    ``checked_at`` timestamp. Partial structure, ``not_checked``, missing
    evidence, timeouts, contradictory rows and an empty post-exclusion plan all
    fail closed.
    """
    if not isinstance(plan, Mapping):
        return False
    expected_homepage = _expected_client_homepage(plan)
    if expected_homepage is None:
        return False
    return _first_month_ready(
        plan.get("first_month"), expected_homepage
    ) and _strategy_ready(plan.get("strategy"))


def load_page_check_readiness(workbook_path: Path | None) -> bool | None:
    """Load SA-05 evidence for the existing path-based disposition seam.

    ``None`` means no real workbook artifact exists, so this is a standalone
    disposition call rather than a normal pipeline artifact. Once a workbook
    exists, missing/unreadable/invalid ``plan.json`` is negative evidence and
    returns ``False``.
    """
    if workbook_path is None or not workbook_path.is_file():
        return None
    plan_path = workbook_path.with_name("plan.json")
    if not plan_path.is_file():
        return False
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    return client_page_checks_ready(plan)


def _first_month_row_passes(row: Mapping[str, Any]) -> bool:
    return row.get("check_status") == "passed" and _observed_page_passes(row)


def _observed_page_passes(row: Mapping[str, Any]) -> bool:
    url = row.get("url")
    code = row.get("response_code")
    return (
        isinstance(url, str)
        and bool(url.strip())
        and type(code) is int
        and code == 200
        and row.get("indexable") is True
        and row.get("has_redirect") is False
        and is_valid_checked_at(row.get("checked_at"))
    )
