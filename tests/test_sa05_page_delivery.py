# -*- coding: utf-8 -*-
"""SA-05 regressions for mandatory page checks on client delivery."""

from __future__ import annotations

import json
from pathlib import Path

from linkscope.modules.plan import build_plan
from linkscope.pipeline.delivery import evaluate_artifact_disposition
from linkscope.pipeline.page_delivery import (
    client_page_checks_ready,
    load_page_check_readiness,
)
from linkscope.pipeline.status import ResultStatus
from tests.test_plan import (
    BAR,
    BAZ,
    FOO,
    HOME,
    QUX,
    STAMP,
    TOP,
    VISIBLE_KEYWORDS,
    VISIBLE_URLS,
    _checks,
    _raw,
    _tariffs,
)


def _tariff_document() -> dict:
    quantities = {"crowd": 5, "articles": 2, "submits": 10, "regional_directory": 3}
    return _tariffs(quantities, quantities, quantities, quantities)


def _first_month_urls(plan: dict) -> set[str]:
    urls: set[str] = set()
    for block in plan["first_month"].values():
        urls.update(row["url"] for row in block["rows"])
    return urls


def _strategy_urls(plan: dict) -> set[str]:
    return {
        page["url"]
        for month in plan["strategy"]["months"]
        for page in month["pages"]
    }


def test_missing_checks_remain_demo_shaped_but_are_not_client_ready() -> None:
    plan = build_plan(
        _raw(keywords=VISIBLE_KEYWORDS),
        _tariff_document(),
        produced_at=STAMP,
    )

    rows = [
        row
        for block in plan["first_month"].values()
        for row in block["rows"]
    ]
    assert rows
    assert all(row["check_status"] == "not_checked" for row in rows)
    assert client_page_checks_ready(plan) is False


def test_partial_injected_checks_exclude_every_unchecked_selected_page() -> None:
    # Historical behavior kept BAR/BAZ/QUX/TOP because check=None was treated
    # as "not known to fail". SA-05 requires the opposite once a check dataset
    # exists: absence of evidence is an unchecked page and cannot enter a
    # client-shaped checked plan.
    plan = build_plan(
        _raw(keywords=VISIBLE_KEYWORDS),
        _tariff_document(),
        page_checks=_checks(HOME, FOO),
        produced_at=STAMP,
    )

    allowed = {HOME, FOO}
    assert _first_month_urls(plan)
    assert _first_month_urls(plan) <= allowed
    assert _strategy_urls(plan) <= allowed
    assert not ({BAR, BAZ, QUX, TOP} & _first_month_urls(plan))
    assert client_page_checks_ready(plan) is True


def test_timeout_noindex_redirect_and_missing_rows_cannot_enter_plan() -> None:
    checks = _checks(HOME, FOO, BAR, BAZ)
    for row in checks:
        if row["url"] == FOO:
            row["response_code"] = 408
            row["indexable"] = None
            row["has_redirect"] = None
        elif row["url"] == BAR:
            row["indexable"] = False
        elif row["url"] == BAZ:
            row["has_redirect"] = True
            row["redirect_target"] = "https://example.com/elsewhere"
    # QUX and TOP are intentionally absent from the supplied check dataset.
    plan = build_plan(
        _raw(keywords=VISIBLE_KEYWORDS),
        _tariff_document(),
        page_checks=checks,
        produced_at=STAMP,
    )

    assert _first_month_urls(plan) == {HOME}
    assert _strategy_urls(plan) == {HOME}
    assert client_page_checks_ready(plan) is True


def test_invalid_high_ranked_pages_do_not_consume_max_page_slots() -> None:
    checks = _checks(*VISIBLE_URLS)
    # With max_pages=3 the historical ranking chooses HOME, FOO and BAZ first.
    # If exclusions happen only after truncation, the two invalid rows disappear
    # and BAR/QUX/TOP are never considered even though valid checked alternatives
    # exist. SA-05 must exclude before truncation so the plan can backfill.
    for row in checks:
        if row["url"] in {FOO, BAZ}:
            row["response_code"] = 404

    plan = build_plan(
        _raw(keywords=VISIBLE_KEYWORDS),
        _tariff_document(),
        page_checks=checks,
        produced_at=STAMP,
        max_pages=3,
    )

    first = _first_month_urls(plan)
    assert FOO not in first
    assert BAZ not in first
    assert HOME in first
    assert len(first) == 3
    assert first & {BAR, QUX, TOP}
    assert client_page_checks_ready(plan) is True


def test_missing_check_timestamp_is_not_replaced_by_plan_timestamp() -> None:
    checks = _checks(*VISIBLE_URLS)
    for row in checks:
        if row["url"] == HOME:
            row["checked_at"] = None

    plan = build_plan(
        _raw(keywords=VISIBLE_KEYWORDS),
        _tariff_document(),
        page_checks=checks,
        produced_at=STAMP,
    )

    # Before this regression, first-month stamping could substitute produced_at
    # for missing observed evidence, and strategy could independently seed the
    # excluded homepage back into later months.
    assert HOME not in _first_month_urls(plan)
    assert HOME not in _strategy_urls(plan)
    assert client_page_checks_ready(plan) is False


def test_padded_check_timestamp_is_excluded_end_to_end() -> None:
    checks = _checks(*VISIBLE_URLS)
    for row in checks:
        if row["url"] == HOME:
            row["checked_at"] = f" {STAMP} "

    plan = build_plan(
        _raw(keywords=VISIBLE_KEYWORDS),
        _tariff_document(),
        page_checks=checks,
        produced_at=STAMP,
    )

    assert HOME not in _first_month_urls(plan)
    assert HOME not in _strategy_urls(plan)
    assert client_page_checks_ready(plan) is False


def test_readiness_requires_passed_homepage_in_every_tariff_block() -> None:
    plan = build_plan(
        _raw(keywords=VISIBLE_KEYWORDS),
        _tariff_document(),
        page_checks=_checks(*VISIBLE_URLS),
        produced_at=STAMP,
    )
    assert client_page_checks_ready(plan) is True

    plan["first_month"]["starter"]["rows"] = [
        row
        for row in plan["first_month"]["starter"]["rows"]
        if row["url"] != HOME
    ]

    assert plan["first_month"]["starter"]["rows"]
    assert client_page_checks_ready(plan) is False


def test_cross_domain_root_cannot_replace_excluded_client_homepage() -> None:
    foreign_root = "https://other.example/"
    checks = _checks(*VISIBLE_URLS, foreign_root)
    for row in checks:
        if row["url"] == HOME:
            row["response_code"] = 404

    plan = build_plan(
        _raw(keywords=VISIBLE_KEYWORDS, priority=[foreign_root]),
        _tariff_document(),
        page_checks=checks,
        produced_at=STAMP,
    )

    assert plan["settings"]["client_homepage_url"] == HOME
    assert HOME not in _first_month_urls(plan)
    assert foreign_root in _first_month_urls(plan)
    assert client_page_checks_ready(plan) is False


def test_conflicting_duplicate_checks_fail_closed_independent_of_row_order() -> None:
    common = _checks(HOME, BAR, BAZ, QUX, TOP)
    good = _checks(FOO)[0]
    bad = dict(good)
    bad["response_code"] = 404

    resulting_sets: list[tuple[set[str], set[str]]] = []
    for duplicates in ((good, bad), (bad, good)):
        plan = build_plan(
            _raw(keywords=VISIBLE_KEYWORDS),
            _tariff_document(),
            page_checks=[*common, *duplicates],
            produced_at=STAMP,
        )
        first = _first_month_urls(plan)
        strategy = _strategy_urls(plan)
        assert FOO not in first
        assert FOO not in strategy
        assert client_page_checks_ready(plan) is True
        resulting_sets.append((first, strategy))

    assert resulting_sets[0] == resulting_sets[1]


def test_identical_duplicate_checks_remain_valid() -> None:
    checks = _checks(*VISIBLE_URLS)
    duplicate = dict(next(row for row in checks if row["url"] == FOO))
    plan = build_plan(
        _raw(keywords=VISIBLE_KEYWORDS),
        _tariff_document(),
        page_checks=[*checks, duplicate],
        produced_at=STAMP,
    )

    assert FOO in _first_month_urls(plan)
    assert FOO in _strategy_urls(plan)
    assert client_page_checks_ready(plan) is True


def test_no_valid_page_after_exclusions_is_not_client_ready() -> None:
    checks = _checks(*VISIBLE_URLS)
    for row in checks:
        row["response_code"] = 404

    plan = build_plan(
        _raw(keywords=VISIBLE_KEYWORDS),
        _tariff_document(),
        page_checks=checks,
        produced_at=STAMP,
    )

    assert _first_month_urls(plan) == set()
    assert _strategy_urls(plan) == set()
    assert client_page_checks_ready(plan) is False


def test_real_workbook_classifies_page_evidence_without_delivery_bypass(
    tmp_path: Path,
) -> None:
    workbook = tmp_path / "report.xlsx"
    workbook.write_bytes(b"offline-placeholder")

    unchecked_plan = build_plan(
        _raw(keywords=VISIBLE_KEYWORDS),
        _tariff_document(),
        produced_at=STAMP,
    )
    (tmp_path / "plan.json").write_text(
        json.dumps(unchecked_plan, ensure_ascii=False),
        encoding="utf-8",
    )
    assert load_page_check_readiness(workbook) is False

    withheld = evaluate_artifact_disposition(
        status=ResultStatus.SUCCESS,
        requested_level="offline_handoff",
        source_provenance="named",
        workbook_path=workbook,
        workbook_available=True,
    )
    assert withheld.report_path is None
    # SA-09 never exposes an unbound placeholder through either artifact path.
    assert withheld.provisional_report_path is None
    assert withheld.withheld_reasons == ("SOURCE_ALIGNMENT_INCOMPLETE",)

    checked_plan = build_plan(
        _raw(keywords=VISIBLE_KEYWORDS),
        _tariff_document(),
        page_checks=_checks(*VISIBLE_URLS),
        produced_at=STAMP,
    )
    (tmp_path / "plan.json").write_text(
        json.dumps(checked_plan, ensure_ascii=False),
        encoding="utf-8",
    )
    assert load_page_check_readiness(workbook) is True

    # Passing SA-05 is not authority to bypass SA-06+ or expose a client path.
    still_withheld = evaluate_artifact_disposition(
        status=ResultStatus.SUCCESS,
        requested_level="offline_handoff",
        source_provenance="named",
        workbook_path=workbook,
        workbook_available=True,
    )
    assert still_withheld.report_path is None
    assert still_withheld.provisional_report_path is None
    assert still_withheld.withheld_reasons == ("SOURCE_ALIGNMENT_INCOMPLETE",)


def test_real_workbook_with_missing_or_invalid_plan_evidence_fails_closed(
    tmp_path: Path,
) -> None:
    workbook = tmp_path / "report.xlsx"
    workbook.write_bytes(b"offline-placeholder")

    assert load_page_check_readiness(workbook) is False

    (tmp_path / "plan.json").write_text("{broken", encoding="utf-8")
    assert load_page_check_readiness(workbook) is False
