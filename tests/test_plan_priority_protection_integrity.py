"""Priority membership and TOP-1-3 protection across allocation and delivery."""

from collections import Counter
from copy import deepcopy
from decimal import Decimal
from itertools import permutations

import pytest
from openpyxl import load_workbook

import linkscope.modules.plan as facade
from linkscope.plan.models import KeywordHit, SelectedPage
from linkscope.plan.month import _assign_anchors, normalise_anchor_mix
from linkscope.reporting.contracts import SHEET_NAMES, SHEET_PLAN, validate_plan
from linkscope.reporting.workbook import build_workbook
from tests.test_plan import HOME, FOO, BAR, TOP, STAMP, _checks, _kw, _raw, _tariffs


CUSTOM = {key: (Decimal(value), Decimal(value)) for key, value in
          {"unanchored": 50, "brand": 20, "exact": 20, "partial": 10}.items()}


def _plan(quantities, *, keywords, priority=(), checks=None):
    tariffs = _tariffs(*[quantities] * 4)
    # This helper's financial placeholder is not a workbook oracle.
    for block in tariffs["tariffs"].values():
        block["total"] = sum(Decimal(str(block["unit_prices"].get(key, 0))) * count
                             for key, count in block["quantities"].items())
    plan = facade.build_plan(
        _raw(keywords=keywords, priority=list(priority)), tariffs,
        page_checks=checks, produced_at=STAMP,
    )
    return plan, tariffs


def _totals(rows):
    totals = Counter()
    for row in rows:
        totals[row["link_type"]] += row["quantity"]
    return +totals


def test_protected_priority_survives_full_automatic_pipeline_and_workbook(tmp_path):
    from tests.test_report_pipeline_repair import _raw as report_raw, _classified, _checks as report_checks
    from linkscope.modules.analysis import analyze
    from linkscope.modules.tariffs import compute_tariffs
    from linkscope.modules.forecast import run_forecast

    raw = report_raw()
    raw["settings"].pop("tariff_targets")
    priority = "https://client.example/registration"
    fast = "https://client.example/tax"
    raw["settings"]["priority_pages"] = [priority]
    raw["client"]["organic_keywords"] = [
        {"keyword": "protected priority", "best_position_url": priority, "best_position": 2, "volume": 1},
        {"keyword": "eligible opportunity", "best_position_url": fast, "best_position": 4, "volume": 100000},
    ]
    analysis = analyze(raw, _classified(raw, accepted=True), produced_at=STAMP).schema
    tariffs = compute_tariffs(analysis, raw["settings"]).document
    forecast = run_forecast(analysis, tariffs).document
    before = deepcopy(raw)
    plan = facade.build_plan(raw, tariffs, analysis=analysis, page_checks=report_checks(raw), produced_at=STAMP)
    assert raw == before
    validate_plan(plan, tariffs)
    for tariff_id, month in plan["first_month"].items():
        priority_rows = [row for row in month["rows"] if row["url"] == priority]
        assert priority_rows and all(row["anchor_class"] == "unanchored" for row in priority_rows)
        assert _totals(month["rows"]) == +Counter(tariffs["tariffs"][tariff_id]["quantities"])
        assert all(row["anchor_class"] == "exact" and row["anchor"] == "eligible opportunity"
                   for row in month["rows"] if row["link_type"] == "articles")
    assert priority in {page["url"] for page in plan["strategy"]["months"][0]["pages"]}
    destination = build_workbook(analysis, tariffs, forecast, plan, tmp_path / "synthetic.xlsx", raw["settings"])
    workbook = load_workbook(destination, data_only=True)
    try:
        assert tuple(workbook.sheetnames) == SHEET_NAMES
        placed = [row for row in workbook[SHEET_PLAN].iter_rows() if row[1].value == priority]
        assert placed and sum(row[3].value for row in placed) >= 4
        assert all(row[2].value == priority for row in placed)
    finally:
        workbook.close()


@pytest.mark.parametrize("total", [0, 1, 2, 3, 4, 5, 20, 100])
def test_multiple_protected_priorities_conserve_sparse_and_sufficient_baskets(total):
    plan, tariffs = _plan(
        {"submits": total}, keywords=[_kw("high demand", FOO, 4, 100000),
                                     _kw("protected first", TOP, 2, 1),
                                     _kw("protected second", BAR, 3, 1)],
        priority=[TOP.rstrip("/"), TOP, BAR], checks=_checks(HOME, FOO, TOP, BAR),
    )
    for month in plan["first_month"].values():
        assert _totals(month["rows"]) == +Counter({"submits": total})
        assert all(row["anchor_class"] == "unanchored" for row in month["rows"] if row["url"] in (TOP, BAR))
        if total >= 3:
            assert all(any(row["url"] == url for row in month["rows"]) for url in (HOME, TOP, BAR))
        if total == 2:
            assert any(row["url"] == TOP for row in month["rows"])
            assert not any(row["url"] == BAR for row in month["rows"])
        if total == 100:
            assert sum(row["quantity"] for row in month["rows"] if row["url"] == HOME) == 15
    if total:
        validate_plan(plan, tariffs)


@pytest.mark.parametrize("bad", [{"response_code": 404}, {"indexable": False}, {"has_redirect": True}])
def test_rejected_protected_priority_never_reenters_the_plan(bad):
    checks = _checks(HOME, FOO, TOP)
    next(check for check in checks if check["url"] == TOP).update(bad)
    plan, _ = _plan({"submits": 100}, keywords=[_kw("eligible", FOO, 4, 100000),
                                               _kw("protected", TOP, 2, 1)], priority=[TOP], checks=checks)
    assert all(row["url"] != TOP for month in plan["first_month"].values() for row in month["rows"])
    assert all(page["url"] != TOP for month in plan["strategy"]["months"] for page in month["pages"])


@pytest.mark.parametrize("role", ["homepage", "priority", "push", "defence"])
@pytest.mark.parametrize("custom", [False, True])
def test_protected_only_pages_use_unanchored_links_regardless_of_role(role, custom):
    page = SelectedPage(HOME, role, Decimal(1), [KeywordHit("protected home query", HOME, 2, 1000)])
    rows, realised, _ = _assign_anchors(
        allocations=[("crowd", HOME, 100)], pages=[page],
        mix=normalise_anchor_mix(CUSTOM if custom else None), brand="example", existing_anchors=set(),
        visibility=True, total=100, language_code="en",
    )
    assert sum(row["quantity"] for row in rows) == 100
    assert all(row["anchor_class"] == "unanchored" for row in rows)
    assert realised == {"unanchored": Decimal(1), "brand": Decimal(0), "exact": Decimal(0), "partial": Decimal(0)}


def test_supported_custom_protected_homepage_matches_reopened_placement_sheet(monkeypatch, tmp_path):
    from openpyxl import Workbook
    from linkscope.reporting.delivery import render_plan, render_strategy

    monkeypatch.setattr(facade, "ANCHOR_BANDS", CUSTOM)
    plan, tariffs = _plan({"crowd": 100}, keywords=[_kw("protected home query", HOME, 2, 1000)], checks=_checks(HOME))
    validate_plan(plan, tariffs)
    assert all(row["anchor_class"] == "unanchored" for block in plan["first_month"].values() for row in block["rows"])
    workbook = Workbook()
    workbook.remove(workbook.active)
    render_plan(workbook, plan, tariffs, {})
    render_strategy(workbook, {}, plan)
    destination = tmp_path / "synthetic-protection.xlsx"
    workbook.save(destination)
    reopened = load_workbook(destination, data_only=True)
    try:
        assert all("protected home query" not in str(row[2].value) for row in reopened[SHEET_PLAN].iter_rows())
        assert sum(row[3].value for row in reopened[SHEET_PLAN].iter_rows() if row[1].value == HOME) == 400
    finally:
        reopened.close()


def test_custom_protected_homepage_survives_full_automatic_workbook(monkeypatch, tmp_path):
    from tests.test_report_pipeline_repair import _raw as report_raw, _classified, _checks as report_checks
    from linkscope.modules.analysis import analyze
    from linkscope.modules.tariffs import compute_tariffs
    from linkscope.modules.forecast import run_forecast

    monkeypatch.setattr(facade, "ANCHOR_BANDS", CUSTOM)
    raw = report_raw()
    raw["settings"].pop("tariff_targets")
    home, fast = "https://client.example/", "https://client.example/tax"
    raw["settings"]["priority_pages"] = []
    raw["client"]["organic_keywords"] = [
        {"keyword": "protected homepage", "best_position_url": home, "best_position": 2, "volume": 1000},
        {"keyword": "eligible opportunity", "best_position_url": fast, "best_position": 4, "volume": 100000},
    ]
    analysis = analyze(raw, _classified(raw, accepted=True), produced_at=STAMP).schema
    tariffs = compute_tariffs(analysis, raw["settings"]).document
    forecast = run_forecast(analysis, tariffs).document
    plan = facade.build_plan(raw, tariffs, analysis=analysis, page_checks=report_checks(raw), produced_at=STAMP)
    for tariff_id, month in plan["first_month"].items():
        home_rows = [row for row in month["rows"] if row["url"] == home]
        assert home_rows and all(row["anchor_class"] == "unanchored" for row in home_rows)
        assert _totals(month["rows"]) == +Counter(tariffs["tariffs"][tariff_id]["quantities"])
        assert all(row["anchor_class"] == "exact" and row["anchor"] == "eligible opportunity"
                   for row in month["rows"] if row["link_type"] == "articles")
    destination = build_workbook(analysis, tariffs, forecast, plan, tmp_path / "synthetic-home.xlsx", raw["settings"])
    workbook = load_workbook(destination, data_only=True)
    try:
        assert tuple(workbook.sheetnames) == SHEET_NAMES
        home_rows = [row for row in workbook[SHEET_PLAN].iter_rows() if row[1].value == home]
        assert home_rows and all(row[2].value == home for row in home_rows)
    finally:
        workbook.close()


@pytest.mark.parametrize("observations", [[], [KeywordHit("unknown position", HOME, None, 1000)],
                                        [KeywordHit("foreign protected query", FOO, 2, 1000)]])
def test_missing_or_foreign_observations_do_not_invent_protected_home_evidence(observations):
    page = SelectedPage(HOME, "homepage", Decimal(1), observations)
    rows, _, _ = _assign_anchors(
        allocations=[("crowd", HOME, 100)], pages=[page], mix=normalise_anchor_mix(CUSTOM),
        brand="example", existing_anchors=set(), visibility=bool(observations), total=100,
    )
    assert sum(row["quantity"] for row in rows) == 100
    assert any(row["anchor_class"] == "brand" for row in rows)
    assert all(row["anchor_class"] not in {"exact", "partial"} for row in rows)


def test_mixed_homepage_preserves_eligible_articles_and_priority_home_quota(monkeypatch):
    monkeypatch.setattr(facade, "ANCHOR_BANDS", CUSTOM)
    plan, _ = _plan({"articles": 1, "submits": 19}, keywords=[
        _kw("protected homepage query", HOME, 2, 1000), _kw("eligible home query", HOME, 8, 300),
        _kw("high demand", FOO, 4, 100000), _kw("protected priority", TOP, 2, 1),
    ], priority=[TOP], checks=_checks(HOME, FOO, TOP))
    for month in plan["first_month"].values():
        assert _totals(month["rows"]) == Counter({"articles": 1, "submits": 19})
        articles = [row for row in month["rows"] if row["link_type"] == "articles"]
        assert articles == [next(row for row in articles if row["url"] == HOME)]
        assert articles[0]["anchor"] == "eligible home query" and articles[0]["anchor_class"] == "exact"
        assert sum(row["quantity"] for row in month["rows"] if row["url"] == HOME) == 3
        assert any(row["url"] == TOP for row in month["rows"])


@pytest.mark.parametrize("role", ["homepage", "priority", "push"])
def test_mixed_pages_never_reuse_a_protected_query_in_custom_partial_anchors(role):
    page = SelectedPage(HOME, role, Decimal(1), [
        KeywordHit("protected query", HOME, 2, 1000),
        KeywordHit("eligible query", HOME, 8, 300),
    ])
    rows, realised, _ = _assign_anchors(
        allocations=[("crowd", HOME, 100)], pages=[page], mix=normalise_anchor_mix(CUSTOM),
        brand="example", existing_anchors=set(), visibility=True, total=100, language_code="en",
    )
    assert realised == {key: Decimal(value) / 100 for key, value in
                        {"unanchored": 50, "brand": 20, "exact": 20, "partial": 10}.items()}
    anchored = [row for row in rows if row["anchor_class"] in {"exact", "partial"}]
    assert anchored and all("eligible query" in row["anchor"] for row in anchored)
    assert all("protected query" not in row["anchor"] for row in rows)


def test_last_eligible_homepage_article_is_not_stolen_by_another_priority():
    plan, _ = _plan({"articles": 1, "submits": 3}, keywords=[
        _kw("eligible home", HOME, 5, 500), _kw("eligible priority", FOO, 4, 100000),
        _kw("protected priority", TOP, 2, 1),
    ], priority=[TOP, FOO], checks=_checks(HOME, FOO, TOP))
    for month in plan["first_month"].values():
        assert _totals(month["rows"]) == Counter({"articles": 1, "submits": 3})
        assert any(row["link_type"] == "articles" and row["url"] == HOME for row in month["rows"])
        assert all(any(row["url"] == url for row in month["rows"]) for url in (HOME, TOP, FOO))


def test_article_only_basket_cannot_fabricate_support_for_protected_priority():
    plan, _ = _plan({"articles": 10}, keywords=[_kw("eligible home", HOME, 5, 500),
                                               _kw("eligible other", FOO, 4, 100000),
                                               _kw("protected priority", TOP, 2, 1)],
                    priority=[TOP], checks=_checks(HOME, FOO, TOP))
    for month in plan["first_month"].values():
        assert _totals(month["rows"]) == Counter({"articles": 10})
        assert all(row["url"] != TOP and row["anchor_class"] == "exact" for row in month["rows"])
        assert any(row["url"] == HOME for row in month["rows"])


@pytest.mark.parametrize("priorities", [[BAR, TOP], [TOP, BAR]])
@pytest.mark.parametrize("ordinary_type", ["crowd", "submits", "regional_directory"])
@pytest.mark.parametrize("articles,ordinary", [(2, 1), (3, 1), (2, 2), (5, 3)])
def test_flexible_priority_reassignment_leaves_eligible_units_for_protected_priority(
    priorities, ordinary_type, articles, ordinary,
):
    quantities = {"articles": articles, ordinary_type: ordinary}
    plan, tariffs = _plan(quantities, keywords=[
        _kw("eligible home", HOME, 5, 100), _kw("eligible priority", BAR, 6, 1),
        _kw("protected priority", TOP, 2, 1), _kw("inferred high demand", FOO, 4, 100000),
    ], priority=priorities, checks=_checks(HOME, BAR, TOP, FOO))
    validate_plan(plan, tariffs)
    for month in plan["first_month"].values():
        assert {HOME, BAR, TOP} <= {row["url"] for row in month["rows"]}
        assert _totals(month["rows"]) == Counter(quantities)
        assert all(row["anchor_class"] == "unanchored" for row in month["rows"] if row["url"] == TOP)
        assert any(row["url"] == HOME and row["link_type"] == "articles" for row in month["rows"])
        measured = {HOME: "eligible home", BAR: "eligible priority", FOO: "inferred high demand"}
        assert all(row["anchor_class"] == "exact" and row["anchor"] == measured[row["url"]]
                   for row in month["rows"] if row["link_type"] == "articles")


@pytest.mark.parametrize("home_eligible", [False, True])
def test_priority_permutations_match_independent_type_capacity_bounds(home_eligible):
    flexible, protected = HOME + "second-flexible", HOME + "second-protected"
    priorities = (BAR, TOP, flexible, protected)
    keywords = [_kw("home query", HOME, 5 if home_eligible else 2, 100),
                _kw("eligible priority", BAR, 6, 1), _kw("protected priority", TOP, 2, 1),
                _kw("another eligible", flexible, 7, 1), _kw("another protected", protected, 3, 1),
                _kw("inferred high demand", FOO, 4, 100000)]
    checks = _checks(HOME, BAR, TOP, flexible, protected, FOO)
    required = {HOME, *priorities}
    constrained = 2 + int(not home_eligible)
    baskets = [(0, 5), (1, 4), (2, 3), (3, 2), (4, 1), (0, 0), (2, 1)]
    for order in permutations(priorities):
        for articles, ordinary in baskets:
            quantities = {"articles": articles, "crowd": ordinary}
            plan, _ = _plan(quantities, keywords=keywords, priority=order, checks=checks)
            feasible = articles + ordinary >= len(required) and ordinary >= constrained
            for month in plan["first_month"].values():
                assert _totals(month["rows"]) == +Counter(quantities)
                allocated = {row["url"] for row in month["rows"]}
                assert (required <= allocated) == feasible, (order, quantities, allocated)
                assert all(row["anchor_class"] == "unanchored" for row in month["rows"]
                           if row["url"] in ({TOP, protected} | ({HOME} if not home_eligible else set())))
                if articles and home_eligible:
                    assert any(row["url"] == HOME and row["link_type"] == "articles" for row in month["rows"])


def test_constrained_reassignment_is_visible_in_full_reopened_workbook(tmp_path):
    from tests.test_report_pipeline_repair import _raw as report_raw, _classified, _checks as report_checks
    from linkscope.modules.analysis import analyze
    from linkscope.modules.forecast import run_forecast

    raw = report_raw()
    home = "https://client.example/"
    flexible, protected, inferred = home + "registration", home + "tax", home + "licence"
    raw["settings"]["priority_pages"] = [flexible, protected]
    raw["client"]["organic_keywords"] = [
        {"keyword": text, "best_position_url": url, "best_position": position, "volume": volume}
        for text, url, position, volume in (
            ("eligible home", home, 5, 100), ("eligible priority", flexible, 6, 1),
            ("protected priority", protected, 2, 1), ("inferred high demand", inferred, 4, 100000),
        )
    ]
    analysis = analyze(raw, _classified(raw, accepted=True), produced_at=STAMP).schema
    # Explicitly synthetic fixed baskets: this probe tests allocation, not finance inference.
    tariffs = _tariffs(*[{"articles": 2, "crowd": 1}] * 4)
    tariffs["volume"] = {"k": .625}
    for block in tariffs["tariffs"].values():
        block["total"] = 546  # 2 * 270 + 1 * 6, from the fixture's supplied prices.
    forecast = run_forecast(analysis, tariffs).document
    plan = facade.build_plan(raw, tariffs, analysis=analysis, page_checks=report_checks(raw), produced_at=STAMP)
    destination = build_workbook(analysis, tariffs, forecast, plan, tmp_path / "synthetic-reassignment.xlsx", raw["settings"])
    workbook = load_workbook(destination, data_only=True)
    try:
        assert tuple(workbook.sheetnames) == SHEET_NAMES
        placements = [row for row in workbook[SHEET_PLAN].iter_rows()
                      if row[1].value in {home, flexible, protected}]
        assert Counter(row[1].value for row in placements) == Counter({home: 4, flexible: 4, protected: 4})
        assert all(row[3].value == 1 for row in placements)
        assert all(row[2].value == protected for row in placements if row[1].value == protected)
    finally:
        workbook.close()
