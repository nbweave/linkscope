"""Cloud report features preserve the independently reviewed Oct7 policies."""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from openpyxl import Workbook

from linkscope.modules.plan import build_plan
from linkscope.plan.models import SelectedPage
from linkscope.plan.month import anchor_base, exact_base
from linkscope.reporting.contracts import validate_plan
from linkscope.reporting.delivery import render_forecast, render_forecast_links
from linkscope.reporting.errors import ReportError
from tests.test_plan import HOME, FOO, STAMP, _checks, _kw, _raw, _tariffs
from tests.test_plan_strategy_anchor_repair import page, strategy
from tests.test_report_pipeline_repair import _documents


def test_new_plan_version_preserves_exact_articles_and_homepage_priority_continuity():
    raw = _raw(keywords=[
        _kw("homepage highest", HOME, 26, 2200), _kw("homepage fast", HOME, 6, 40),
        _kw("homepage protected", HOME, 3, 50), _kw("own eligible", FOO, 5, 600),
    ], priority=[FOO], structure=[HOME, FOO])
    plan = build_plan(raw, _tariffs(*[{"articles": 10, "submits": 40}] * 4), produced_at=STAMP)
    assert plan["schema_version"] == "2.0.0"
    for month in plan["first_month"].values():
        articles = [row for row in month["rows"] if row["link_type"] == "articles"]
        assert sum(row["quantity"] for row in articles) == 10
        assert sum(row["quantity"] for row in month["rows"] if row["link_type"] == "submits") == 40
        assert all(row["anchor_class"] == "exact" for row in articles)
        assert any(row["url"] == HOME and row["anchor"] == "homepage highest" for row in articles)
        assert month["anchor_mix"]["brand"] == month["anchor_mix"]["partial"] == 0
        assert .20 <= month["anchor_mix"]["exact"] <= .25
    for month in plan["strategy"]["months"]:
        own = next(row for row in month["pages"] if row["url"] == HOME)
        assert {"keyword": "homepage highest", "position": 26, "volume": 2200} in own["queries"]
        assert "homepage highest" in month["comment"]


def test_phase_selection_and_month_basis_use_only_displayed_positions():
    observations = (("defended", 1, 900), ("fast", 5, 800),
                    ("competitive A", 12, 700), ("competitive B", 18, 600))
    pages = [page(name, observations) for name in ("x", "y", "z", "w")]
    document = strategy(pages, first_month_urls=[{item.url for item in pages}])
    for month in document["months"]:
        positions = [query.get("position") for item in month["pages"] for query in item["queries"]]
        assert "4-10" not in month["comment"] or any(p is not None and 4 <= p <= 10 for p in positions)
        assert "первой тройке" not in month["comment"] or any(p is not None and 1 <= p <= 3 for p in positions)
        assert "приоритет клиента" not in month["comment"]


def test_explicit_custom_profile_retains_authored_partial_fallback(monkeypatch):
    import linkscope.modules.plan as facade
    monkeypatch.setattr(facade, "ANCHOR_BANDS", {
        "unanchored": (55, 60), "brand": (15, 20), "exact": (10, 15), "partial": (8, 12),
    })
    url = "https://demo-site.example/services/alpha"
    authored = SelectedPage(url, "priority", Decimal("1"))
    assert anchor_base(url, authored, set()) is None
    assert exact_base(url, authored, set()) is None


def test_month_one_union_exceeds_eight_without_expanding_later_bounds():
    urls = [HOME + f"page-{n}" for n in range(12)]
    raw = _raw(keywords=[_kw(f"own query {n}", url, 5 + n, 500) for n, url in enumerate(urls)],
               priority=urls, structure=[HOME, *urls])
    tariffs = _tariffs(*[{"crowd": 200, "articles": 10, "submits": 100}] * 4)
    document = build_plan(raw, tariffs, page_checks=_checks(HOME, *urls), produced_at=STAMP)
    allocated = {row["url"] for block in document["first_month"].values() for row in block["rows"]}
    assert len(allocated) > 8
    assert {row["url"] for row in document["strategy"]["months"][0]["pages"]} == allocated
    assert all(4 <= len(month["pages"]) <= 8 for month in document["strategy"]["months"][1:])
    import json
    schema = json.loads((Path(__file__).parents[1] / "design/schemas/plan.schema.json").read_text())
    Draft202012Validator(schema).validate(document)
    validate_plan(document, tariffs)
    for version in ("1.0.0", "9.0.0"):
        changed = deepcopy(document)
        changed["schema_version"] = version
        assert not Draft202012Validator(schema).is_valid(changed)


@pytest.mark.parametrize("size", [3, 9])
def test_version_two_semantic_check_rejects_later_month_outside_four_to_eight(size):
    _, tariffs, _, plan = _documents()
    changed = deepcopy(plan)
    pages = changed["strategy"]["months"][1]["pages"]
    changed["strategy"]["months"][1]["pages"] = (pages * 3)[:size]
    assert len(changed["strategy"]["months"][1]["pages"]) == size
    with pytest.raises(ReportError):
        validate_plan(changed, tariffs)


@pytest.mark.parametrize("version", ["1.0.0", "2.0.0"])
def test_legacy_forecast_reader_keeps_finite_signed_arrays(version):
    _, _, forecast, _ = _documents()
    forecast["schema_version"] = version
    for scenarios in [forecast["baseline"], *forecast["by_tariff"].values()]:
        for scenario in scenarios.values():
            scenario["monthly_organic_traffic"][4] = -0.004
    before = deepcopy(forecast)
    for renderer in (render_forecast, render_forecast_links):
        sheet = renderer(Workbook(), forecast)
        assert any(cell.value == -0.004 for row in sheet for cell in row)
    assert forecast == before


def test_version_three_forecast_negative_array_still_refuses():
    _, _, forecast, _ = _documents()
    forecast["baseline"]["realistic"]["monthly_organic_traffic"][4] = -0.004
    with pytest.raises(ReportError):
        render_forecast(Workbook(), forecast)
