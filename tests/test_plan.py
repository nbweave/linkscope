# -*- coding: utf-8 -*-
"""TZ 9: first-month plan per tariff and six-month strategy."""

from __future__ import annotations

import re
import json
from decimal import Decimal
from pathlib import Path

import pytest

from linkscope.modules.plan import (
    ANCHOR_BANDS,
    DEFAULT_HOMEPAGE_SHARE_HIGH,
    DEFAULT_HOMEPAGE_SHARE_LOW,
    REFERENCE_ANCHOR_MIX_PERCENT,
    SOLD_TYPES,
    TARIFF_IDS,
    build_plan,
    homepage_share,
    normalise_anchor_mix,
    proximity_to_top,
    zone_potential,
)
from linkscope.pipeline.status import DiagnosticCode

STAMP = "2026-08-17T00:00:00Z"
HOME = "https://example.com/"
FOO = "https://example.com/foo"
BAR = "https://example.com/bar"
BAZ = "https://example.com/baz"
QUX = "https://example.com/qux"
TOP = "https://example.com/top"
SCHEMA_PATH = Path(__file__).resolve().parents[1] / "design" / "schemas" / "plan.schema.json"
YUMMY_FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "manual_example" / "plan.json"
)


def test_public_facade_keeps_historical_import_surface() -> None:
    """The OE-04 split must preserve every formerly public plan symbol."""

    import linkscope.modules.plan as facade
    from linkscope.plan import constants, models

    expected_public = {
        "ANCHOR_BANDS",
        "ANCHOR_CLASSES",
        "AnchorMix",
        "DEFAULT_HOMEPAGE_SHARE_HIGH",
        "DEFAULT_HOMEPAGE_SHARE_LOW",
        "DEFAULT_MAX_PAGES",
        "DEFENCE_WEIGHT_FACTOR",
        "DiagnosticCode",
        "EXACT_PER_PAGE_CAP",
        "FAST_WIN_HI",
        "HOMEPAGE_BACKLINKS_THRESHOLD",
        "KeywordHit",
        "PageCheck",
        "REFERENCE_ANCHOR_MIX_PERCENT",
        "SCHEMA_VERSION",
        "SOLD_TYPES",
        "STRATEGY_PAGES_MAX",
        "STRATEGY_PAGES_MIN",
        "SelectedPage",
        "TARIFF_ALIASES",
        "TARIFF_IDS",
        "TOP_DEFENCE_HI",
        "TYPE_ALIASES",
        "ZONE_HI",
        "ZONE_LO",
        "build_plan",
        "homepage_share",
        "normalise_anchor_mix",
        "proximity_to_top",
        "zone_potential",
    }
    expected_constants = {
        name for name in expected_public if name.isupper()
    }

    assert set(facade.__all__) == expected_public
    assert all(hasattr(facade, name) for name in expected_public)
    for name in expected_constants:
        assert getattr(facade, name) is getattr(constants, name)
    for name in ("AnchorMix", "KeywordHit", "PageCheck", "SelectedPage"):
        assert getattr(facade, name) is getattr(models, name)
    assert facade.DiagnosticCode is DiagnosticCode

    # Internal consumers still import these directly, but star imports never did.
    for name in (
        "_extract_keywords",
        "_extract_structure_urls",
        "_homepage_and_domain",
        "_merge_settings",
        "_norm_url",
    ):
        assert hasattr(facade, name)
        assert name not in facade.__all__


def _qty(**kwargs: int) -> dict[str, int]:
    base = {kind: 0 for kind in SOLD_TYPES}
    base.update(kwargs)
    return base


def _tariffs(
    minimum: dict[str, int],
    basic: dict[str, int],
    maximum: dict[str, int],
    real: dict[str, int],
) -> dict:
    def block(quantities: dict[str, int]) -> dict:
        return {
            "quantities": _qty(**quantities),
            "unit_prices": {
                "crowd": 6,
                "articles": 270,
                "submits": 2.5,
                "regional_directory": 6,
            },
            "total": 1,
            "in_budget_range": True,
        }

    return {
        "schema_version": "1.0.0",
        "run_id": "test-plan",
        "produced_at": STAMP,
        "settings": {
            "geography": {"price_geo": "tier1", "country_code": "US", "language_code": "en"},
            "currency": "USD",
            "vertical": "standard",
            "horizon_months": 12,
            "monotonicity": True,
        },
        "tariffs": {
            "starter": block(minimum), "standard": block(basic), "growth": block(maximum), "scale": block(real),
        },
    }


def _kw(keyword: str, url: str, position: int, volume: int) -> dict:
    return {
        "keyword": keyword,
        "best_position": position,
        "best_position_url": url,
        "volume": volume,
    }


def _raw(
    *,
    keywords: list[dict] | None = None,
    backlinks: int = 200,
    structure: list[str] | None = None,
    priority: list[str] | None = None,
    domain: str = "example.com",
    competitors: int = 4,
    anchors: list[str] | None = None,
) -> dict:
    client = {
        "domain": domain,
        "metrics": {"backlinks": backlinks},
        "top_pages": [{"url": f"https://{domain}/", "url_rating": 12}],
        "organic_keywords": keywords or [],
    }
    if structure is not None:
        client["site_structure"] = {
            "available": bool(structure),
            "source": "sitemap" if structure else "none",
            "pages": [{"url": url, "depth": 0 if url.rstrip("/").count("/") <= 2 else 1} for url in structure],
        }
    if anchors:
        client["anchors"] = [{"anchor": text, "links_to_target": 10} for text in anchors]
    settings = {
        "geography": {"price_geo": "tier1", "country_code": "US", "language_code": "en"},
        "currency": "USD",
        "vertical": "standard",
        "horizon_months": 12,
        "monotonicity": True,
    }
    if priority:
        settings["priority_pages"] = priority
    return {
        "schema_version": "1.0.0",
        "run_id": "test-plan",
        "produced_at": STAMP,
        "settings": settings,
        "client": client,
        "competitors": [
            {
                "domain": f"comp{index}.com",
                "top_pages": [{"url": f"https://comp{index}.com/", "url_rating": 20}],
            }
            for index in range(competitors)
        ],
    }


def _checks(*urls: str, **overrides: dict) -> list[dict]:
    rows = []
    for url in urls:
        item = {
            "url": url,
            "response_code": 200,
            "indexable": True,
            "has_redirect": False,
            "checked_at": STAMP,
        }
        extra = overrides.get(url)
        if extra:
            item.update(extra)
        rows.append(item)
    return rows


VISIBLE_KEYWORDS = [
    _kw("buy foo", FOO, 8, 1300),
    _kw("best foo", FOO, 9, 400),
    _kw("buy bar", BAR, 5, 60),
    _kw("bar online", BAR, 6, 80),
    _kw("baz deal", BAZ, 12, 500),
    _kw("qux offer", QUX, 15, 220),
    _kw("top brand", TOP, 1, 900),
    _kw("home brand", HOME, 4, 300),
]

VISIBLE_URLS = (HOME, FOO, BAR, BAZ, QUX, TOP)


def _visible_plan(**kwargs):
    tariffs = kwargs.pop(
        "tariffs",
        _tariffs(
            {"crowd": 4, "articles": 2, "submits": 10, "regional_directory": 4},
            {"crowd": 8, "articles": 4, "submits": 20, "regional_directory": 8},
            {"crowd": 12, "articles": 6, "submits": 30, "regional_directory": 12},
            {"crowd": 16, "articles": 8, "submits": 40, "regional_directory": 16},
        ),
    )
    raw = kwargs.pop("raw", None) or _raw(keywords=VISIBLE_KEYWORDS, backlinks=kwargs.pop("backlinks", 200))
    checks = kwargs.pop("page_checks", _checks(*VISIBLE_URLS))
    return build_plan(
        raw,
        tariffs,
        page_checks=checks,
        produced_at=STAMP,
        **kwargs,
    )


def _qty_by_type(rows: list[dict]) -> dict[str, int]:
    out = {kind: 0 for kind in SOLD_TYPES}
    for row in rows:
        out[row["link_type"]] = out.get(row["link_type"], 0) + int(row["quantity"])
    return out


def _class_qty(rows: list[dict]) -> dict[str, int]:
    out = {key: 0 for key in ("unanchored", "brand", "exact", "partial")}
    for row in rows:
        out[row["anchor_class"]] += int(row["quantity"])
    return out


def test_anchor_mix_reference_values() -> None:
    mix = normalise_anchor_mix()
    assert mix.adjusted is False
    assert mix.percent == REFERENCE_ANCHOR_MIX_PERCENT
    assert sum(mix.percent.values()) == Decimal("100")
    assert mix.percent["unanchored"] == Decimal("77.50")
    assert mix.percent["brand"] == Decimal("0.00")
    assert mix.percent["exact"] == Decimal("22.50")
    assert mix.percent["partial"] == Decimal("0.00")
    for key, (lo, hi) in ANCHOR_BANDS.items():
        assert lo <= mix.percent[key] <= hi


def test_anchor_mix_clamp_sets_adjusted() -> None:
    bands = {
        "unanchored": (Decimal("90"), Decimal("92")),
        "brand": (Decimal("1"), Decimal("2")),
        "exact": (Decimal("1"), Decimal("2")),
        "partial": (Decimal("1"), Decimal("2")),
    }
    mix = normalise_anchor_mix(bands)
    assert mix.adjusted is True
    assert mix.percent["unanchored"] >= Decimal("92")
    assert mix.percent["brand"] == Decimal("2.00")
    assert mix.percent["exact"] == Decimal("2.00")
    assert mix.percent["partial"] == Decimal("2.00")
    assert sum(mix.percent.values()) == Decimal("100")


def test_zone_8_1300_beats_5_60() -> None:
    assert zone_potential(8, 1300) > zone_potential(5, 60)
    assert proximity_to_top(8) < proximity_to_top(5)
    assert proximity_to_top(1) == Decimal("1")
    assert proximity_to_top(20) == Decimal("1") / Decimal("20")


def test_homepage_share_uses_links_not_donors() -> None:
    assert homepage_share(0) == DEFAULT_HOMEPAGE_SHARE_LOW
    assert homepage_share(100) == DEFAULT_HOMEPAGE_SHARE_LOW
    assert homepage_share(101) == DEFAULT_HOMEPAGE_SHARE_HIGH
    assert homepage_share(None) == DEFAULT_HOMEPAGE_SHARE_LOW


def test_four_tariffs_are_keys_not_scalar() -> None:
    plan = _visible_plan()
    assert set(plan["first_month"]) == set(TARIFF_IDS)
    assert "tariff" not in plan
    assert "tariff" not in plan["first_month"]
    lengths = {
        key: sum(row["quantity"] for row in plan["first_month"][key]["rows"])
        for key in TARIFF_IDS
    }
    assert lengths["starter"] < lengths["standard"] < lengths["growth"] < lengths["scale"]


def test_rejects_scalar_tariff_prototype() -> None:
    raw = _raw(keywords=VISIBLE_KEYWORDS)
    tariffs = {
        "tariff": "basic",
        "quantities": _qty(crowd=5, submits=10),
        "settings": {"geography": {"price_geo": "tier1"}},
    }
    with pytest.raises(ValueError, match="scalar"):
        build_plan(raw, tariffs, produced_at=STAMP)


def test_quantities_match_each_tariff() -> None:
    tariffs = _tariffs(
        {"crowd": 3, "articles": 1, "submits": 9, "regional_directory": 2},
        {"crowd": 5, "articles": 2, "submits": 12, "regional_directory": 3},
        {"crowd": 7, "articles": 3, "submits": 15, "regional_directory": 4},
        {"crowd": 9, "articles": 4, "submits": 18, "regional_directory": 5},
    )
    plan = _visible_plan(tariffs=tariffs)
    for key in TARIFF_IDS:
        expected = tariffs["tariffs"][key]["quantities"]
        got = _qty_by_type(plan["first_month"][key]["rows"])
        assert got == expected


def test_homepage_always_in_visible_plan() -> None:
    plan = _visible_plan()
    for key in TARIFF_IDS:
        urls = {row["url"] for row in plan["first_month"][key]["rows"]}
        assert HOME in urls


def test_homepage_share_low_backlinks() -> None:
    tariffs = _tariffs(
        {"submits": 20, "crowd": 5},
        {"submits": 30, "crowd": 10},
        {"submits": 40, "crowd": 15},
        {"submits": 50, "crowd": 20},
    )
    plan = _visible_plan(tariffs=tariffs, backlinks=80)
    rows = plan["first_month"]["scale"]["rows"]
    total = sum(row["quantity"] for row in rows)
    home = sum(row["quantity"] for row in rows if row["url"] == HOME)
    assert total == 70
    assert home / total == pytest.approx(0.40, abs=0.08)


def test_homepage_share_high_backlinks() -> None:
    tariffs = _tariffs(
        {"submits": 20, "crowd": 5},
        {"submits": 30, "crowd": 10},
        {"submits": 40, "crowd": 15},
        {"submits": 50, "crowd": 20},
    )
    plan = _visible_plan(tariffs=tariffs, backlinks=250)
    rows = plan["first_month"]["scale"]["rows"]
    total = sum(row["quantity"] for row in rows)
    home = sum(row["quantity"] for row in rows if row["url"] == HOME)
    assert home / total == pytest.approx(0.15, abs=0.08)
    assert home / total < 0.30


def test_foo_outranks_bar_in_first_month_volume() -> None:
    tariffs = _tariffs(
        {"crowd": 20},
        {"crowd": 20},
        {"crowd": 20},
        {"crowd": 20},
    )
    plan = _visible_plan(tariffs=tariffs, backlinks=500)
    rows = [row for row in plan["first_month"]["standard"]["rows"] if row["url"] != HOME]
    by_url: dict[str, int] = {}
    for row in rows:
        by_url[row["url"]] = by_url.get(row["url"], 0) + row["quantity"]
    assert by_url.get(FOO, 0) > by_url.get(BAR, 0)


def test_top_1_3_defence_is_unanchored() -> None:
    plan = _visible_plan()
    defence = [
        row
        for row in plan["first_month"]["standard"]["rows"]
        if row["url"] == TOP
    ]
    assert defence
    assert all(row["anchor_class"] == "unanchored" for row in defence)


def test_articles_require_exact_even_when_the_fixed_basket_exceeds_the_mix() -> None:
    tariffs = _tariffs(
        {"articles": 10},
        {"articles": 10},
        {"articles": 10},
        {"articles": 10},
    )
    plan = _visible_plan(tariffs=tariffs)
    rows = plan["first_month"]["standard"]["rows"]
    classes = _class_qty(rows)
    assert sum(row["quantity"] for row in rows if row["link_type"] == "articles") == 10
    assert classes["exact"] == 10
    assert classes["partial"] + classes["brand"] + classes["unanchored"] == 0
    assert "несовместимы с целевой долей" in plan["strategy"]["final_comment"]


def test_submits_and_catalogs_are_url_or_brand() -> None:
    tariffs = _tariffs(
        {"articles": 12, "crowd": 20, "submits": 20, "regional_directory": 10},
        {"articles": 12, "crowd": 20, "submits": 20, "regional_directory": 10},
        {"articles": 12, "crowd": 20, "submits": 20, "regional_directory": 10},
        {"articles": 12, "crowd": 20, "submits": 20, "regional_directory": 10},
    )
    plan = _visible_plan(tariffs=tariffs)
    rows = [
        row
        for row in plan["first_month"]["scale"]["rows"]
        if row["link_type"] in {"submits", "regional_directory"}
    ]
    total = sum(row["quantity"] for row in rows)
    url_brand = sum(
        row["quantity"]
        for row in rows
        if row["anchor_class"] in {"unanchored", "brand"}
    )
    assert total == 30
    assert url_brand / total >= 0.85


def test_exact_needs_an_own_ranking_query_without_the_superseded_page_cap() -> None:
    plan = _visible_plan()
    exacts: dict[str, list[str]] = {}
    for row in plan["first_month"]["growth"]["rows"]:
        if row["anchor_class"] != "exact":
            continue
        exacts.setdefault(row["url"], []).append(row["anchor"])
        assert row["quantity"] > 0
    for url, texts in exacts.items():
        qty = sum(
            row["quantity"]
            for row in plan["first_month"]["growth"]["rows"]
            if row["url"] == url and row["anchor_class"] == "exact"
        )
        assert qty > 0
        for text in texts:
            assert text != url
            assert any(hit["best_position_url"] == url and hit["keyword"] == text for hit in VISIBLE_KEYWORDS)
    assert any(sum(row["quantity"] for row in plan["first_month"]["growth"]["rows"]
                   if row["url"] == url and row["anchor_class"] == "exact") > 2 for url in exacts)


def test_page_checks_absent_nulls_and_diagnostic() -> None:
    raw = _raw(keywords=VISIBLE_KEYWORDS)
    tariffs = _tariffs(
        {"crowd": 5, "submits": 10},
        {"crowd": 5, "submits": 10},
        {"crowd": 5, "submits": 10},
        {"crowd": 5, "submits": 10},
    )
    plan = build_plan(raw, tariffs, produced_at=STAMP)
    codes = [item["code"] for item in plan["diagnostics"]]
    assert DiagnosticCode.API_PARTIAL_DATA.value in codes
    for key in TARIFF_IDS:
        for row in plan["first_month"][key]["rows"]:
            assert row["response_code"] is None
            assert row["indexable"] is None
            assert row["has_redirect"] is None
            assert row["checked_at"] is None
            assert row["response_code"] != 200


def test_page_checks_filter_non_200_noindex_redirect() -> None:
    checks = _checks(*VISIBLE_URLS)
    for row in checks:
        if row["url"] == BAR:
            row["response_code"] = 404
        if row["url"] == BAZ:
            row["indexable"] = False
        if row["url"] == QUX:
            row["has_redirect"] = True
            row["redirect_target"] = "https://example.com/other"
    plan = _visible_plan(page_checks=checks)
    urls = {row["url"] for row in plan["first_month"]["standard"]["rows"]}
    assert BAR not in urls
    assert BAZ not in urls
    assert QUX not in urls
    assert HOME in urls
    assert FOO in urls


def test_page_checks_do_not_invent_200_for_unchecked_url() -> None:
    checks = _checks(HOME, FOO)
    plan = _visible_plan(page_checks=checks)
    unchecked = [
        row
        for row in plan["first_month"]["standard"]["rows"]
        if row["url"] not in {HOME, FOO}
    ]
    for row in unchecked:
        assert row["response_code"] is None
    checked = [
        row
        for row in plan["first_month"]["standard"]["rows"]
        if row["url"] in {HOME, FOO}
    ]
    assert checked
    assert all(row["response_code"] == 200 for row in checked)


def test_commercial_from_page_checks_is_tiebreak() -> None:
    raw = _raw(
        keywords=[
            _kw("alpha", FOO, 8, 100),
            _kw("beta", BAR, 8, 100),
            _kw("home", HOME, 4, 10),
        ],
        backlinks=500,
    )
    tariffs = _tariffs(
        {"crowd": 20},
        {"crowd": 20},
        {"crowd": 20},
        {"crowd": 20},
    )
    checks = _checks(
        HOME,
        FOO,
        BAR,
        **{FOO: {"is_commercial": True}, BAR: {"is_commercial": False}},
    )
    plan = build_plan(raw, tariffs, page_checks=checks, produced_at=STAMP)
    by_url: dict[str, int] = {}
    for row in plan["first_month"]["standard"]["rows"]:
        if row["url"] == HOME:
            continue
        by_url[row["url"]] = by_url.get(row["url"], 0) + row["quantity"]
    assert by_url.get(FOO, 0) >= by_url.get(BAR, 0)


def test_page_gap_used_when_supplied() -> None:
    raw = _raw(
        keywords=[
            _kw("alpha", FOO, 8, 1000),
            _kw("beta", BAR, 8, 10),
            _kw("home", HOME, 4, 10),
        ],
        backlinks=500,
    )
    tariffs = _tariffs(
        {"crowd": 30},
        {"crowd": 30},
        {"crowd": 30},
        {"crowd": 30},
    )
    checks = _checks(
        HOME,
        FOO,
        BAR,
        **{FOO: {"page_gap": 1}, BAR: {"page_gap": 50}},
    )
    plan = build_plan(raw, tariffs, page_checks=checks, produced_at=STAMP)
    by_url: dict[str, int] = {}
    for row in plan["first_month"]["standard"]["rows"]:
        if row["url"] == HOME:
            continue
        by_url[row["url"]] = by_url.get(row["url"], 0) + row["quantity"]
    assert by_url.get(BAR, 0) > by_url.get(FOO, 0)


def test_page_gap_absent_not_invented() -> None:
    raw = _raw(
        keywords=[
            _kw("alpha", FOO, 8, 1000),
            _kw("beta", BAR, 8, 10),
            _kw("home", HOME, 4, 10),
        ],
        backlinks=500,
    )
    tariffs = _tariffs(
        {"crowd": 30},
        {"crowd": 30},
        {"crowd": 30},
        {"crowd": 30},
    )
    plan = build_plan(raw, tariffs, page_checks=_checks(HOME, FOO, BAR), produced_at=STAMP)
    by_url: dict[str, int] = {}
    for row in plan["first_month"]["standard"]["rows"]:
        if row["url"] == HOME:
            continue
        by_url[row["url"]] = by_url.get(row["url"], 0) + row["quantity"]
    assert by_url.get(FOO, 0) > by_url.get(BAR, 0)


def test_no_visibility_uses_site_structure() -> None:
    raw = _raw(
        keywords=[],
        structure=[HOME, FOO, BAR, BAZ, QUX],
        backlinks=40,
    )
    tariffs = _tariffs(
        {"crowd": 4, "submits": 8},
        {"crowd": 4, "submits": 8},
        {"crowd": 4, "submits": 8},
        {"crowd": 4, "submits": 8},
    )
    plan = build_plan(
        raw,
        tariffs,
        page_checks=_checks(HOME, FOO, BAR, BAZ, QUX),
        produced_at=STAMP,
    )
    urls = {row["url"] for row in plan["first_month"]["standard"]["rows"]}
    assert HOME in urls
    assert urls <= {HOME, FOO, BAR, BAZ, QUX}
    assert _qty_by_type(plan["first_month"]["standard"]["rows"])["submits"] == 8


def test_no_visibility_no_structure_empty_plan() -> None:
    raw = _raw(keywords=[], backlinks=10)
    raw["client"].pop("site_structure", None)
    tariffs = _tariffs(
        {"crowd": 5},
        {"crowd": 5},
        {"crowd": 5},
        {"crowd": 5},
    )
    plan = build_plan(raw, tariffs, produced_at=STAMP)
    for key in TARIFF_IDS:
        assert plan["first_month"][key]["rows"] == []
    details = " ".join(item.get("detail", "") for item in plan["diagnostics"])
    assert "site_structure" in details
    assert all("peer-alpha" not in json.dumps(plan["first_month"][key]) for key in TARIFF_IDS)


def test_priority_pages_taken_first() -> None:
    extra = "https://example.com/priority"
    raw = _raw(keywords=VISIBLE_KEYWORDS, priority=[extra], backlinks=200)
    tariffs = _tariffs(
        {"crowd": 10},
        {"crowd": 10},
        {"crowd": 10},
        {"crowd": 10},
    )
    plan = build_plan(
        raw,
        tariffs,
        page_checks=_checks(*VISIBLE_URLS, extra),
        produced_at=STAMP,
        max_pages=4,
    )
    urls = {row["url"] for row in plan["first_month"]["standard"]["rows"]}
    assert extra in urls
    assert HOME in urls


def test_strategy_six_months_4_to_8_pages() -> None:
    plan = _visible_plan()
    months = plan["strategy"]["months"]
    assert len(months) == 6
    assert [item["month_index"] for item in months] == [1, 2, 3, 4, 5, 6]
    for month in months:
        assert 4 <= len(month["pages"]) <= 8
        assert month["comment"]
        for page in month["pages"]:
            assert page["url"]
            assert page["queries"]
    assert plan["strategy"]["intro"]
    assert plan["strategy"]["final_comment"]
    assert "гарант" not in plan["strategy"]["intro"].lower()


def test_strategy_month_1_opens_the_queue_with_home_and_best_push() -> None:
    plan = _visible_plan()
    first = plan["strategy"]["months"][0]
    urls = [page["url"] for page in first["pages"]]
    assert urls[0] == HOME
    # FOO carries the strongest zone potential, so it opens the page queue.
    assert urls[1] == FOO
    assert first["comment"].startswith("Первый месяц:")
    assert "4-10" in first["comment"]


def test_strategy_months_advance_the_queue_and_say_what_changes() -> None:
    plan = _visible_plan()
    months = plan["strategy"]["months"]
    sets = [tuple(page["url"] for page in month["pages"]) for month in months]
    # Consecutive months must differ while unstarted pages remain in the queue.
    assert sets[0] != sets[1]
    assert sets[1] != sets[2]
    assert sets[2] != sets[3]
    # Every selected page reaches the schedule at least once.
    covered = {url for month in sets for url in month}
    assert covered == set(VISIBLE_URLS)
    for index, month in enumerate(months[1:], start=2):
        assert month["comment"].startswith(f"Месяц {index}:")
        assert (
            "продолжаем" in month["comment"]
            or "не меняется" in month["comment"]
        )


def test_strategy_month_6_closes_with_a_remeasure() -> None:
    plan = _visible_plan()
    months = plan["strategy"]["months"]
    assert "Сравниваем новые позиции целевых запросов с текущими" in months[5]["comment"]
    assert "Сравниваем новые позиции" not in months[3]["comment"]
    assert HOME in {page["url"] for page in months[5]["pages"]}


def test_strategy_page_count_follows_the_smallest_tariff_volume() -> None:
    small = _visible_plan(
        tariffs=_tariffs(
            {"crowd": 4, "submits": 8},
            {"crowd": 40, "submits": 80},
            {"crowd": 40, "submits": 80},
            {"crowd": 40, "submits": 80},
        )
    )
    large = _visible_plan(
        tariffs=_tariffs(
            {"crowd": 40, "submits": 80},
            {"crowd": 40, "submits": 80},
            {"crowd": 40, "submits": 80},
            {"crowd": 40, "submits": 80},
        )
    )
    # Version 2 opens with the allocation union; capacity applies to later months.
    small_pages = len(small["strategy"]["months"][5]["pages"])
    large_pages = len(large["strategy"]["months"][5]["pages"])
    assert small_pages == 4
    assert large_pages > small_pages


def test_strategy_follows_the_operator_priority_order() -> None:
    raw = _raw(keywords=[], structure=[HOME, FOO, BAR, BAZ, QUX], priority=[BAZ, QUX, FOO])
    tariffs = _tariffs(
        {"crowd": 10, "submits": 10},
        {"crowd": 10, "submits": 10},
        {"crowd": 10, "submits": 10},
        {"crowd": 10, "submits": 10},
    )
    plan = build_plan(
        raw,
        tariffs,
        page_checks=_checks(HOME, FOO, BAR, BAZ, QUX),
        produced_at=STAMP,
    )
    first = [page["url"] for page in plan["strategy"]["months"][0]["pages"]]
    assert first[0] == HOME
    assert first[1:4] == [BAZ, QUX, FOO]


def test_strategy_single_priority_page_may_repeat_every_month() -> None:
    raw = _raw(keywords=[], structure=[HOME, FOO], priority=[FOO])
    tariffs = _tariffs(
        {"crowd": 6},
        {"crowd": 6},
        {"crowd": 6},
        {"crowd": 6},
    )
    plan = build_plan(
        raw,
        tariffs,
        page_checks=_checks(HOME, FOO),
        produced_at=STAMP,
    )
    months = plan["strategy"]["months"]
    sets = [tuple(page["url"] for page in month["pages"]) for month in months]
    assert all(len(month["pages"]) >= 4 for month in months)
    assert {url for month in sets for url in month} == {HOME, FOO}
    # Repetition is legitimate here; the comment has to say so, not pretend
    # the month covers something new.
    assert sets[0] == sets[-1]
    for month in months[1:]:
        assert "не меняется" in month["comment"]
        assert "добавляем" not in month["comment"]


def test_strategy_stays_empty_without_structure_or_visibility() -> None:
    raw = _raw(keywords=[], structure=[])
    tariffs = _tariffs({"crowd": 6}, {"crowd": 6}, {"crowd": 6}, {"crowd": 6})
    plan = build_plan(raw, tariffs, produced_at=STAMP)
    months = plan["strategy"]["months"]
    assert len(months) == 6
    assert all(month["pages"] == [] for month in months)
    assert all(row == [] for row in [plan["first_month"][key]["rows"] for key in ("starter", "scale")])


def test_zero_quantity_types_have_no_rows() -> None:
    plan = _visible_plan()
    for row in plan["first_month"]["starter"]["rows"]:
        assert row["link_type"] != "pbn"
        assert row["quantity"] >= 1


def test_competitor_count_is_not_hardcoded() -> None:
    for count in (4, 5, 6):
        raw = _raw(keywords=VISIBLE_KEYWORDS, competitors=count)
        tariffs = _tariffs(
            {"crowd": 6, "submits": 8},
            {"crowd": 6, "submits": 8},
            {"crowd": 6, "submits": 8},
            {"crowd": 6, "submits": 8},
        )
        plan = build_plan(raw, tariffs, page_checks=_checks(*VISIBLE_URLS), produced_at=STAMP)
        assert sum(row["quantity"] for row in plan["first_month"]["standard"]["rows"]) == 14


def test_does_not_attach_peer_alpha_plan_to_other_domains() -> None:
    fixture = json.loads(YUMMY_FIXTURE.read_text(encoding="utf-8"))
    yummy_urls = {
        row["url"]
        for block in fixture["separate_plan_example"]["plans_by_tariff"]["basic"]["blocks"]
        for row in block["rows"]
    }
    assert any("peer-alpha.example" in url for url in yummy_urls)
    plan = _visible_plan()
    dumped = json.dumps(plan)
    assert "peer-alpha" not in dumped
    assert "client-gaming" not in dumped


def test_schema_valid_when_checks_present() -> None:
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    plan = _visible_plan()
    jsonschema.Draft202012Validator(schema).validate(plan)


def test_realised_mix_near_target_on_large_basket() -> None:
    tariffs = _tariffs(
        {"crowd": 25, "articles": 20, "submits": 50, "regional_directory": 5},
        {"crowd": 25, "articles": 20, "submits": 50, "regional_directory": 5},
        {"crowd": 25, "articles": 20, "submits": 50, "regional_directory": 5},
        {"crowd": 25, "articles": 20, "submits": 50, "regional_directory": 5},
    )
    plan = _visible_plan(tariffs=tariffs, max_pages=8)
    mix = plan["first_month"]["scale"]["anchor_mix"]
    assert .75 <= mix["unanchored"] <= .80
    assert mix["brand"] == mix["partial"] == 0
    assert .20 <= mix["exact"] <= .25
    assert abs(sum(mix.values()) - 1.0) < 1e-9


def test_uses_diagnostic_code_enum() -> None:
    raw = _raw(keywords=VISIBLE_KEYWORDS)
    tariffs = _tariffs(
        {"crowd": 3},
        {"crowd": 3},
        {"crowd": 3},
        {"crowd": 3},
    )
    plan = build_plan(raw, tariffs, produced_at=STAMP)
    assert plan["diagnostics"][0]["code"] == DiagnosticCode.API_PARTIAL_DATA.value
    assert plan["diagnostics"][0]["code"] == "API_PARTIAL_DATA"


def _analysis_with_ur(
    client_ur: float | dict | None,
    competitor_urs: list[float | dict | None],
) -> dict:
    return {
        "client": {
            "domain": "example.com",
            "metrics": {"url_rating": client_ur},
        },
        "competitors": [
            {
                "domain": f"comp{index}.com",
                "metrics": {"url_rating": value},
            }
            for index, value in enumerate(competitor_urs)
        ],
    }


def test_homepage_ur_below_competitors_signal_true() -> None:
    plan = _visible_plan(analysis=_analysis_with_ur(10, [20, 22, 18]))
    assert plan["signals"] == {"homepage_ur_below_competitors": True}


def test_homepage_ur_at_or_above_mean_is_false() -> None:
    equal = _visible_plan(analysis=_analysis_with_ur(20, [20, 20, 20]))
    above = _visible_plan(analysis=_analysis_with_ur(30, [20, 22]))
    assert equal["signals"]["homepage_ur_below_competitors"] is False
    assert above["signals"]["homepage_ur_below_competitors"] is False


def test_homepage_ur_signal_reads_available_value_wrapper() -> None:
    plan = _visible_plan(
        analysis=_analysis_with_ur(
            {"available": True, "value": 8},
            [
                {"available": True, "value": 20},
                {"available": False, "value": None},
                {"available": True, "value": 24},
            ],
        )
    )
    assert plan["signals"]["homepage_ur_below_competitors"] is True


def test_homepage_ur_signal_false_when_data_missing() -> None:
    no_analysis = _visible_plan()
    no_client = _visible_plan(analysis=_analysis_with_ur(None, [20, 22]))
    no_comps = _visible_plan(
        analysis=_analysis_with_ur(
            5,
            [
                {"available": False, "value": None},
                {"available": False, "value": None},
            ],
        )
    )
    assert no_analysis["signals"]["homepage_ur_below_competitors"] is False
    assert no_client["signals"]["homepage_ur_below_competitors"] is False
    assert no_comps["signals"]["homepage_ur_below_competitors"] is False


def test_homepage_ur_signal_does_not_change_homepage_share() -> None:
    tariffs = _tariffs(
        {"submits": 20, "crowd": 5},
        {"submits": 30, "crowd": 10},
        {"submits": 40, "crowd": 15},
        {"submits": 50, "crowd": 20},
    )
    plan = _visible_plan(
        tariffs=tariffs,
        backlinks=250,
        analysis=_analysis_with_ur(5, [20, 20, 20]),
    )
    assert plan["signals"]["homepage_ur_below_competitors"] is True
    rows = plan["first_month"]["scale"]["rows"]
    total = sum(row["quantity"] for row in rows)
    home = sum(row["quantity"] for row in rows if row["url"] == HOME)
    assert home / total == pytest.approx(0.15, abs=0.08)
    assert homepage_share(250) == DEFAULT_HOMEPAGE_SHARE_HIGH


def test_strategy_no_visibility_emits_truthful_comments_and_intro() -> None:
    raw = _raw(
        keywords=[],
        structure=[HOME, FOO, BAR, BAZ, QUX],
        backlinks=40,
    )
    tariffs = _tariffs(
        {"crowd": 4, "submits": 8},
        {"crowd": 4, "submits": 8},
        {"crowd": 4, "submits": 8},
        {"crowd": 4, "submits": 8},
    )
    plan = build_plan(
        raw,
        tariffs,
        page_checks=_checks(HOME, FOO, BAR, BAZ, QUX),
        produced_at=STAMP,
    )
    strat = plan["strategy"]
    intro = strat["intro"]
    assert intro.startswith(
        "В сохранённом сборе нет измеренных органических запросов; "
        "страницы взяты из структуры сайта."
    )
    assert "Органической видимости нет" not in intro
    assert "близки к первым позициям" not in intro
    assert "первом месте" not in intro

    months = strat["months"]
    for idx in (0, 1):
        c = months[idx]["comment"]
        assert "4-10" not in c
        assert "Быстрые победы" not in c
        assert "первом месте" not in c
        assert "измеренных органических запросов для них нет" in c
        assert "органической видимости нет" not in c
        assert "Работаем с перечисленными страницами" in c

    for idx in (4, 5):
        c = months[idx]["comment"]
        assert "вышли в первые позиции" not in c
        assert "измеренных органических запросов для них нет" in c
        assert "органической видимости нет" not in c
    assert "измеренных запросов по этим страницам нет" in strat["final_comment"]


def test_strategy_empty_or_out_of_zone_positions_no_quick_win_claims() -> None:
    deep_keywords = [
        _kw("deep query foo", FOO, 15, 500),
        _kw("deep query bar", BAR, 25, 400),
    ]
    raw = _raw(keywords=deep_keywords, backlinks=100)
    tariffs = _tariffs(
        {"crowd": 4, "submits": 8},
        {"crowd": 4, "submits": 8},
        {"crowd": 4, "submits": 8},
        {"crowd": 4, "submits": 8},
    )
    plan = build_plan(
        raw,
        tariffs,
        page_checks=_checks(HOME, FOO, BAR),
        produced_at=STAMP,
    )
    strat = plan["strategy"]
    intro = strat["intro"]
    assert "уже близки к первым позициям" not in intro
    assert "защищаем запросы на первом месте" not in intro
    months = strat["months"]
    for idx in (0, 1):
        c = months[idx]["comment"]
        assert "4-10" not in c
        assert "Быстрые победы" not in c
        assert "первом месте" not in c
        assert "запросов с измеренной позицией в первой десятке для них нет" in c

    for idx in (4, 5):
        c = months[idx]["comment"]
        assert "вышли в первые позиции" not in c
        assert "запросов с измеренной позицией в первой десятке для них нет" in c



# --- Anchors: no transliterated slug may reach a client anchor (TZ 9.3) ---

RU_HOME = "https://demo-site.example/"
RU_SERVICE_ALPHA = "https://demo-site.example/services/alpha"
RU_SERVICE_BETA = "https://demo-site.example/services/beta"
RU_OPAQUE = "https://demo-site.example/case-studies"

_LATIN_RUN = re.compile(r"[А-Яа-яЁё]+\s+[a-z][a-z0-9]*")
_TRANSLIT = re.compile(r"(services|alpha|beta|case-studies)", re.IGNORECASE)


def _measured(urls) -> list[dict]:
    """A measured ranking query per page, the only basis for an exact anchor."""
    return [_kw(f"запрос {index}", url, 5 + index, 500) for index, url in enumerate(urls, 1)]


def _ru_plan(*, structure, priority, quantities, keywords=None):
    raw = _raw(
        keywords=keywords or [],
        structure=structure,
        priority=priority,
        domain="demo-site.example",
        backlinks=40,
    )
    tariffs = _tariffs(quantities, quantities, quantities, quantities)
    return build_plan(
        raw,
        tariffs,
        page_checks=_checks(*structure),
        produced_at=STAMP,
    )


def _all_anchors(plan) -> list[tuple[str, str]]:
    return [
        (row["anchor_class"], row["anchor"])
        for block in plan["first_month"].values()
        for row in block["rows"]
    ]


def test_anchors_never_glue_russian_to_a_latin_slug() -> None:
    plan = _ru_plan(
        structure=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA, RU_OPAQUE],
        priority=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA, RU_OPAQUE],
        quantities={"crowd": 30, "articles": 0, "submits": 20},
    )
    for _, anchor in _all_anchors(plan):
        assert not _LATIN_RUN.search(anchor), anchor
        if anchor.startswith("http"):
            continue
        assert not _TRANSLIT.search(anchor), anchor


def test_authored_russian_anchor_replaces_the_slug_with_explicit_custom_bands(monkeypatch) -> None:
    import linkscope.modules.plan as facade
    monkeypatch.setattr(facade, "ANCHOR_BANDS", {
        "unanchored": (Decimal("55"), Decimal("60")), "brand": (Decimal("15"), Decimal("20")),
        "exact": (Decimal("10"), Decimal("15")), "partial": (Decimal("8"), Decimal("12")),
    })
    plan = _ru_plan(
        structure=[RU_HOME, RU_SERVICE_ALPHA],
        priority=[RU_HOME, RU_SERVICE_ALPHA],
        quantities={"crowd": 10, "articles": 0, "submits": 40},
    )
    # Authored wording serves diluted anchors only; with no measured query there
    # is no exact anchor at all.
    assert not [anchor for cls, anchor in _all_anchors(plan) if cls == "partial"]
    assert not [anchor for cls, anchor in _all_anchors(plan) if cls == "exact"]


def test_uncovered_slug_keeps_url_and_brand_anchors_only() -> None:
    plan = _ru_plan(
        structure=[RU_HOME, RU_OPAQUE],
        priority=[RU_HOME, RU_OPAQUE],
        quantities={"crowd": 30, "articles": 0, "submits": 20},
    )
    for block in plan["first_month"].values():
        for row in block["rows"]:
            if row["url"] == RU_OPAQUE:
                assert row["anchor_class"] in {"unanchored", "brand"}, row


def test_zero_article_plan_without_measured_queries_has_no_exact_anchor() -> None:
    plan = _ru_plan(
        structure=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA],
        priority=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA],
        quantities={"crowd": 60, "articles": 0, "submits": 40},
    )
    for block in plan["first_month"].values():
        used: dict[str, int] = {}
        for row in block["rows"]:
            if row["anchor_class"] == "exact":
                used[row["url"]] = used.get(row["url"], 0) + row["quantity"]
        assert not used


def test_authored_anchors_are_declared_as_our_recommendation() -> None:
    plan = _ru_plan(
        structure=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA],
        priority=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA],
        quantities={"crowd": 30, "articles": 0, "submits": 20},
    )
    final = plan["strategy"]["final_comment"]
    assert "предложены нами" in final
    assert "измеренных запросов по этим страницам нет" in final


def test_strategy_query_column_names_the_page_not_a_slug() -> None:
    plan = _ru_plan(
        structure=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA, RU_OPAQUE],
        priority=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA, RU_OPAQUE],
        quantities={"crowd": 30, "articles": 0, "submits": 20},
    )
    labels = {
        query["keyword"]
        for month in plan["strategy"]["months"]
        for page in month["pages"]
        for query in page["queries"]
    }
    assert "Главная страница" in labels
    assert "Название страницы не задано, адрес /services/alpha" in labels
    # An uncovered slug keeps its identity as an address, never as a name.
    assert "Название страницы не задано, адрес /case-studies" in labels
    for label in labels:
        name = label.split(", адрес ")[0]
        assert not _TRANSLIT.search(name), label
    # An authored label must never carry an invented position or frequency.
    for month in plan["strategy"]["months"]:
        for page in month["pages"]:
            for query in page["queries"]:
                assert "position" not in query
                assert "volume" not in query


def test_no_measured_keyword_is_reported_as_the_anchor_mix_shortfall() -> None:
    plan = _ru_plan(
        structure=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA],
        priority=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA],
        quantities={"crowd": 30, "articles": 0, "submits": 20},
    )
    # Missing measurements leave the zero-article basket unanchored; its actual
    # departure from the new profile remains visible.
    from linkscope.plan.month import band_overflow

    for block in plan["first_month"].values():
        mix = block["anchor_mix"]
        assert mix["exact"] == 0
        assert mix["brand"] == mix["partial"] == 0
        assert mix["unanchored"] == 1
        assert set(band_overflow(block)) == {"unanchored"}
    assert "Доля безанкорных ссылок выше целевого диапазона" in plan["strategy"]["final_comment"]


def _ru_plan_per_tariff(*, structure, priority, quantities, keywords=None):
    raw = _raw(
        keywords=keywords or [],
        structure=structure,
        priority=priority,
        domain="demo-site.example",
        backlinks=40,
    )
    return build_plan(
        raw,
        _tariffs(*quantities),
        page_checks=_checks(*structure),
        produced_at=STAMP,
    )


def test_exact_band_shortfall_states_the_rule_and_points_at_the_plan() -> None:
    plan = _ru_plan(
        structure=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA],
        priority=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA],
        quantities={"crowd": 60, "articles": 0, "submits": 40},
    )
    final = plan["strategy"]["final_comment"]
    assert "Отдельно про долю точных анкоров" in final
    assert "нет измеренного запроса с позицией" in final
    assert "не более 2" not in final
    assert 'на листе "План первого месяца"' in final
    for tariff_id, block in plan["first_month"].items():
        share = block["anchor_mix"]["exact"]
        assert share == 0, (tariff_id, share)


def test_strategy_never_restates_a_per_tariff_exact_figure() -> None:
    plan = _ru_plan_per_tariff(
        structure=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA],
        priority=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA],
        quantities=[
            {"crowd": 4, "articles": 2, "submits": 4},
            {"crowd": 4, "articles": 2, "submits": 4},
            {"crowd": 4, "articles": 2, "submits": 4},
            {"crowd": 60, "articles": 0, "submits": 40},
        ],
        keywords=_measured([RU_SERVICE_ALPHA, RU_SERVICE_BETA]),
    )
    final = plan["strategy"]["final_comment"]
    assert plan["first_month"]["starter"]["anchor_mix"]["exact"] >= 0.10
    assert .20 <= plan["first_month"]["scale"]["anchor_mix"]["exact"] <= .25
    # The realised figures belong beside the rows they describe, so no tariff
    # name and no count may appear in the strategy text.
    for fragment in ("Scale", "Starter", "Standard", "Growth", "100", "целевом минимуме"):
        assert fragment not in final


def test_no_disclosure_when_every_tariff_meets_the_exact_band() -> None:
    plan = _ru_plan(
        structure=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA],
        priority=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA],
        quantities={"crowd": 4, "articles": 2, "submits": 4},
        keywords=_measured([RU_SERVICE_ALPHA, RU_SERVICE_BETA]),
    )
    final = plan["strategy"]["final_comment"]
    assert "доля точных анкоров" not in final
    assert "целевом минимуме" not in final
    assert "выше целевого диапазона" not in final
    for block in plan["first_month"].values():
        assert block["anchor_mix"]["exact"] >= 0.10


def test_authored_wording_never_becomes_an_exact_anchor() -> None:
    plan = _ru_plan(
        structure=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA],
        priority=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA],
        quantities={"crowd": 30, "articles": 0, "submits": 20},
    )
    assert not [anchor for cls, anchor in _all_anchors(plan) if cls == "exact"]
    final = plan["strategy"]["final_comment"]
    assert "Точный анкор здесь повторяет нашу формулировку страницы" not in final
    intro = plan["strategy"]["intro"]
    assert "название главной страницы или адрес" in intro
    assert "позиция и частотность не указаны" in intro


def test_measured_pages_get_no_authored_label_notice() -> None:
    plan = _visible_plan()
    intro = plan["strategy"]["intro"]
    assert "наше название страницы" not in intro


def test_client_copy_uses_plain_punctuation() -> None:
    plan = _ru_plan(
        structure=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA],
        priority=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA],
        quantities={"crowd": 60, "articles": 0, "submits": 40},
    )
    strategy = plan["strategy"]
    texts = [strategy["intro"], strategy["final_comment"]]
    texts += [month["comment"] for month in strategy["months"]]
    for text in texts:
        for banned in ("«", "»", "—", "–", "“", "”", "\n"):
            assert banned not in text, (banned, text)
        assert "это не " not in text


RU_SECTIONS = tuple(f"https://demo-site.example/razdel-{index}" for index in range(1, 5))


def test_version_two_month_one_lists_every_allocated_page() -> None:
    structure = [RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA, RU_OPAQUE, *RU_SECTIONS]
    plan = _ru_plan(structure=structure, priority=structure,
                    quantities={"crowd": 30, "articles": 0, "submits": 20})
    first = plan["strategy"]["months"][0]
    listed = {page["url"] for page in first["pages"]}
    linked = {row["url"] for block in plan["first_month"].values() for row in block["rows"]}
    assert plan["schema_version"] == "2.0.0"
    assert listed == linked == set(structure)
    assert first["comment"].startswith("Первый месяц: в работе главная страница и 7 разделов. ")
    assert "стартовые ссылки ещё" not in first["comment"]
    final = plan["strategy"]["final_comment"]
    assert "Первый месяц перечисляет все страницы плана размещений" in final
    assert "В следующих месяцах число страниц ограничено объёмом ссылок минимального тарифа" in final
    assert "В плане первого месяца ссылки получают и страницы, которых нет" not in final
    assert all(4 <= len(month["pages"]) <= 8 for month in plan["strategy"]["months"][1:])


def test_month_1_keeps_its_wording_when_it_lists_every_plan_page() -> None:
    plan = _ru_plan(
        structure=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA],
        priority=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA],
        quantities={"crowd": 30, "articles": 0, "submits": 20},
    )
    months = plan["strategy"]["months"]
    assert months[0]["comment"].startswith(
        "Первый месяц: в работе главная страница и 2 раздела. "
    )
    assert "стартовые ссылки" not in months[0]["comment"]
    # Every month holds the same pages, so the note may not claim a rotation.
    assert len({frozenset(page["url"] for page in month["pages"]) for month in months}) == 1
    final = plan["strategy"]["final_comment"]
    assert "по очереди" not in final
    assert "стоят в очереди позже" not in final
    assert final.startswith("План первого месяца задаёт объёмы по каждому тарифу отдельно. ")


@pytest.mark.parametrize(
    ("small", "expected"),
    [
        # The small tariff reaches one extra page, the others reach four.
        (
            {"crowd": 0, "articles": 0, "submits": 5},
            "План первого месяца при этом даёт стартовые ссылки ещё 1 странице, "
            "а в части тарифов и другим страницам.",
        ),
        # The small tariff stays inside month 1, the others do not.
        (
            {"crowd": 2, "articles": 0, "submits": 4},
            "В части тарифов план первого месяца при этом даёт стартовые ссылки "
            "и другим страницам.",
        ),
    ],
)
def test_month_1_count_holds_for_every_tariff_when_tariffs_reach_differently(small, expected) -> None:
    """Version 2 includes both small-tariff and larger-tariff allocation members."""
    structure = [RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA, RU_OPAQUE, *RU_SECTIONS]
    large = {"crowd": 30, "articles": 0, "submits": 20}
    plan = _ru_plan_per_tariff(structure=structure, priority=structure,
                               quantities=[small, large, large, large])
    first = plan["strategy"]["months"][0]
    linked = [{row["url"] for row in block["rows"]} for block in plan["first_month"].values()]
    assert len(linked[0]) < len(set.union(*linked)) == 8
    assert {page["url"] for page in first["pages"]} == set.union(*linked)
    assert expected not in first["comment"]
    assert "в работе главная страница и 7 разделов" in first["comment"]
    assert "В плане первого месяца ссылки получают и страницы, которых нет" not in plan["strategy"]["final_comment"]


def test_the_note_does_not_promise_several_months_to_a_page_listed_once() -> None:
    """A small minimum tariff and a long queue list most pages in one month only."""
    later = tuple(f"https://demo-site.example/razdel-{index}" for index in range(5, 18))
    structure = [RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA, RU_OPAQUE, *RU_SECTIONS, *later]
    plan = _ru_plan(
        structure=structure,
        priority=structure,
        quantities={"crowd": 10, "articles": 0, "submits": 20},
    )
    months = [{page["url"] for page in month["pages"]} for month in plan["strategy"]["months"]]
    listed_once = [url for url in set().union(*months) if sum(url in m for m in months) == 1]
    assert listed_once
    final = plan["strategy"]["final_comment"]
    assert "В следующих месяцах число страниц ограничено объёмом ссылок минимального тарифа" in final
    assert "остаются в ней несколько месяцев" not in final


# Six-month schedule coverage. Pages are generic addresses so the dictionary
# plays no part; the minimum tariff sizes the window (capacity 4 below 50 links,
# 5 at 50, 7 at 74), the homepage holds one slot every month.
def _sections(count: int) -> list[str]:
    return [f"https://demo-site.example/razdel-{index}" for index in range(1, count + 1)]


def _schedule_plan(pages: list[str], minimum: dict[str, int]):
    large = {"crowd": 30, "articles": 0, "submits": 20}
    structure = [RU_HOME, *pages]
    return _ru_plan_per_tariff(
        structure=structure, priority=structure, quantities=[minimum, large, large, large]
    )


def _listing(plan) -> tuple[list[set[str]], set[str]]:
    months = [{page["url"] for page in month["pages"]} for month in plan["strategy"]["months"]]
    return months, set().union(*months)


SMALL_MINIMUM = {"crowd": 10, "articles": 0, "submits": 20}


def test_version_two_opening_union_keeps_pages_beyond_later_focus_windows() -> None:
    plan = _schedule_plan(_sections(19), SMALL_MINIMUM)
    months, listed = _listing(plan)
    assert len(months[0] - {RU_HOME}) == 19
    assert [len(month - {RU_HOME}) for month in months[1:]] == [3] * 5
    assert listed == {RU_HOME, *_sections(19)}
    for block in plan["first_month"].values():
        assert {row["url"] for row in block["rows"]} == {RU_HOME, *_sections(19)}
    final = plan["strategy"]["final_comment"]
    assert "в таблицу не вошла" not in final
    assert "Каждая указанная страница встречается в стратегии несколько раз" not in final


def test_version_two_opening_union_and_later_windows_keep_exact_membership() -> None:
    plan = _schedule_plan(_sections(18), SMALL_MINIMUM)
    months, listed = _listing(plan)
    assert listed == months[0] == {RU_HOME, *_sections(18)}
    assert all(sum(url in month for month in months[1:]) <= 1 for url in _sections(18))
    assert any(sum(url in month for month in months) == 1 for url in _sections(18))
    final = plan["strategy"]["final_comment"]
    assert "в таблицу не вошл" not in final
    assert "Первый месяц перечисляет все страницы плана размещений" in final


def test_a_short_queue_wraps_and_keeps_every_page_for_several_months() -> None:
    # 7 queued pages, 4-slot windows advancing by 2: the last windows wrap.
    plan = _schedule_plan(_sections(7), {"crowd": 30, "articles": 0, "submits": 20})
    months, listed = _listing(plan)
    assert listed == {RU_HOME, *_sections(7)}
    assert all(sum(url in month for month in months) >= 2 for url in _sections(7))
    assert len({frozenset(month) for month in months}) > 1
    final = plan["strategy"]["final_comment"]
    assert "Каждая указанная страница встречается в стратегии несколько раз." in final
    assert "в таблицу не вошл" not in final


def test_a_single_page_holds_every_month() -> None:
    plan = _schedule_plan(_sections(1), SMALL_MINIMUM)
    months, listed = _listing(plan)
    assert listed == {RU_HOME, _sections(1)[0]}
    assert len({frozenset(month) for month in months}) == 1
    final = plan["strategy"]["final_comment"]
    assert "по очереди" not in final
    assert "в таблицу не вошл" not in final


def test_the_thirteen_page_client_shape_lists_all_thirteen_pages_twice_or_more() -> None:
    slugs = (
        "services-alpha", "services-beta", "services-gamma", "services-delta",
        "pricing-starter", "pricing-growth", "pricing-enterprise",
        "onboarding", "integrations", "catalog-core",
        "international", "support",
    )
    pages = [f"https://demo-site.example/{slug}" for slug in slugs]
    plan = _schedule_plan(pages, {"crowd": 10, "articles": 0, "submits": 64})
    months, listed = _listing(plan)
    assert listed == {RU_HOME, *pages}
    assert all(sum(url in month for month in months) >= 2 for url in pages)
    assert "в таблицу не вошл" not in plan["strategy"]["final_comment"]


# Exact-share shortfall causes on held-out inputs outside the thirteen_page_client pages.
UNKNOWN_SLUGS = [
    "https://demo-site.example/uslugi-remonta",
    "https://demo-site.example/kontakty",
    "https://demo-site.example/ceny",
]


@pytest.mark.parametrize(
    ("needed", "pages", "worded", "worded_exact", "reason"),
    [
        (5, 0, 0, 0, "home_only"),
        (5, 5, 0, 0, "wording"),
        (10, 5, 0, 0, "wording"),  # 5 x 2 = 10 would just reach the floor with wording
        (11, 5, 0, 0, "wording"),
        (5, 5, 2, 3, "wording_and_allocation"),  # a worded page holds less than the cap
        (5, 5, 2, 4, "wording_and_allocation"),
        (30, 12, 12, 24, "allocation"),
        (30, 12, 12, 23, "allocation"),
    ],
)
def test_the_shortfall_reason_names_only_the_binding_cause(
    needed, pages, worded, worded_exact, reason
) -> None:
    from linkscope.plan.month import _shortfall_reason

    assert _shortfall_reason(
        needed=needed, pages=pages, worded=worded, worded_exact=worded_exact
    ) == reason


def _cause_text(plan) -> str:
    final = plan["strategy"]["final_comment"]
    return final[final.index("Отдельно про долю точных анкоров."):]


def test_pages_without_wording_are_the_stated_cause_not_the_cap() -> None:
    plan = _ru_plan(
        structure=[RU_HOME, *UNKNOWN_SLUGS],
        priority=[RU_HOME, *UNKNOWN_SLUGS],
        quantities={"crowd": 30, "articles": 0, "submits": 20},
    )
    for block in plan["first_month"].values():
        assert block["anchor_mix"]["exact"] == 0
    cause = _cause_text(plan)
    assert cause.startswith(
        "Отдельно про долю точных анкоров. Точный анкор не из чего составить: "
        "у внутренних страниц, на которые идут ссылки, нет измеренного запроса с позицией "
        "в поиске."
    )
    assert "Даже если бы" not in cause
    # No linked page has authored wording, so no diluted anchor uses one.
    assert "Наши формулировки страниц" not in cause
    assert "ограничена правилом" not in cause
    final = plan["strategy"]["final_comment"]
    # With no exact anchor in the plan there is nothing to describe.
    assert "Точный анкор здесь повторяет нашу формулировку страницы" not in final
    intro = plan["strategy"]["intro"]
    assert "Если названия страницы у нас нет, в колонке стоит её адрес" in intro
    labels = {
        query["keyword"]
        for month in plan["strategy"]["months"]
        for page in month["pages"]
        for query in page["queries"]
    }
    assert labels == {
        "Главная страница",
        "Название страницы не задано, адрес /uslugi-remonta",
        "Название страницы не задано, адрес /kontakty",
        "Название страницы не задано, адрес /ceny",
    }


def test_measured_pages_meet_the_new_target_without_the_superseded_cap() -> None:
    plan = _ru_plan(
        structure=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA, *UNKNOWN_SLUGS],
        priority=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA, *UNKNOWN_SLUGS],
        quantities={"crowd": 30, "articles": 10, "submits": 30},
        keywords=_measured([RU_SERVICE_ALPHA, RU_SERVICE_BETA]),
    )
    assert all(.20 <= block["anchor_mix"]["exact"] <= .25 for block in plan["first_month"].values())
    assert "не более 2" not in plan["strategy"]["final_comment"]
    exact = {anchor for cls, anchor in _all_anchors(plan) if cls == "exact"}
    assert exact <= {"запрос 1", "запрос 2"} and exact


def test_submits_can_use_measured_exact_queries_to_meet_the_new_target() -> None:
    worded = [RU_SERVICE_ALPHA, RU_SERVICE_BETA, "https://demo-site.example/permit-na-sk", "https://demo-site.example/permit-na-god"]
    plan = _ru_plan(
        structure=[RU_HOME, *worded], priority=[RU_HOME, *worded], quantities={"submits": 40},
        keywords=_measured(worded),
    )
    assert plan["first_month"]["scale"]["anchor_mix"]["exact"] == .225
    assert "Отдельно про долю точных анкоров" not in plan["strategy"]["final_comment"]
    assert "ограничена правилом" not in plan["strategy"]["final_comment"]


def test_different_causes_in_different_tariffs_are_each_scoped() -> None:
    from linkscope.plan.pages import _exact_shortfall_text
    text = _exact_shortfall_text(_synthetic_shortfalls(
        ("allocation", 5, 5), ("wording", 5, 0),
        ("wording_and_allocation", 5, 2), ("wording_and_allocation", 5, 2),
    ))
    assert "В части тарифов точный анкор можно составить только для 2 из 5 страниц" in text
    assert "В части тарифов доля ниже целевой из-за распределения ссылок" in text
    assert "В части тарифов точный анкор не из чего составить" in text
    assert "не более 2" not in text


def test_integer_shortfall_is_scoped_without_a_cap_claim() -> None:
    plan = _ru_plan_per_tariff(
        structure=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA], priority=[RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA],
        quantities=[{"submits": 2}, *[{"crowd": 40, "articles": 20, "submits": 40}] * 3],
        keywords=_measured([RU_HOME, RU_SERVICE_ALPHA, RU_SERVICE_BETA]),
    )
    cause = _cause_text(plan)
    assert "В части тарифов доля ниже целевой из-за распределения ссылок" in cause
    assert "не более 2" not in cause


def test_a_shortfall_shared_by_every_tariff_is_not_scoped_to_some() -> None:
    from linkscope.plan.pages import _exact_shortfall_text
    text = _exact_shortfall_text(_synthetic_shortfalls(*[("allocation", 5, 5)] * 4))
    assert "Доля ниже целевой из-за распределения ссылок" in text
    assert "В части тарифов" not in text
    assert "не более 2" not in text


def _synthetic_shortfalls(*items: tuple[str, int, int]):
    return [
        (f"t{index}", {"cap": 2, "reason": reason, "plan_pages": pages,
                        "plan_worded": worded, "tariffs": 4})
        for index, (reason, pages, worded) in enumerate(items)
    ]


def test_one_worded_page_is_counted_without_claiming_a_page_cap() -> None:
    from linkscope.plan.pages import _exact_shortfall_text
    text = _exact_shortfall_text(_synthetic_shortfalls(*[("wording_and_allocation", 6, 1)] * 4))
    assert "Точный анкор можно составить только для 1 из 6 страниц" in text
    assert "У остальных страниц нет измеренного запроса" in text
    assert "не более" not in text


def test_missing_wording_and_unmeasured_homepage_are_scoped_separately() -> None:
    from linkscope.plan.pages import _exact_shortfall_text
    text = _exact_shortfall_text(_synthetic_shortfalls(
        ("wording", 5, 0), ("wording", 5, 0), ("home_only", 0, 0),
    ))
    assert text.count("точный анкор не из чего составить") == 1
    assert "В части тарифов точный анкор не из чего составить" in text
    assert "В части тарифов все ссылки идут на главную страницу" in text
    assert "не более 2" not in text


@pytest.mark.parametrize(
    ("unlisted", "linked", "tail"),
    [
        (["https://s.example/a"], {"https://s.example/a"},
         "страница: https://s.example/a; ссылки в плане первого месяца она получает."),
        (["https://s.example/a"], set(),
         "страница: https://s.example/a; в плане первого месяца ссылок на неё тоже нет."),
        (["https://s.example/a", "https://s.example/b"], {"https://s.example/a", "https://s.example/b"},
         "страницы: https://s.example/a, https://s.example/b; ссылки в плане первого месяца они получают."),
        (["https://s.example/a", "https://s.example/b"], set(),
         "страницы: https://s.example/a, https://s.example/b; в плане первого месяца ссылок на них тоже нет."),
        (["https://s.example/a", "https://s.example/b"], {"https://s.example/a"},
         "страницы: https://s.example/a, https://s.example/b; ссылки в плане первого месяца получает только часть из них."),
    ],
)
def test_unlisted_pages_are_named_with_their_placement(unlisted, linked, tail) -> None:
    from linkscope.plan.pages import _unlisted_text

    text = _unlisted_text(unlisted, linked)
    assert text.endswith(tail)
    assert ("не вошли страницы:" in text) == (len(unlisted) > 1)


def test_a_missing_name_keeps_the_query_string_of_the_address() -> None:
    from linkscope.plan.support import _ru_page_title

    assert _ru_page_title("https://s.example/katalog?page=2", is_home=False) == (
        "Название страницы не задано, адрес /katalog?page=2"
    )


def test_twenty_one_worded_pages_are_counted_without_an_obsolete_cap() -> None:
    from linkscope.plan.pages import _exact_shortfall_text
    text = _exact_shortfall_text(_synthetic_shortfalls(*[("wording_and_allocation", 25, 21)] * 4))
    assert "только для 21 из 25 страниц" in text
    assert "не более 2" not in text


def test_a_homepage_with_a_measured_query_meets_the_target_and_is_not_called_unworded() -> None:
    from linkscope.reporting.delivery import _exact_share_disclosure, _home_has_measured_query
    raw = _raw(keywords=[_kw("пропуск в москву", HOME, 6, 900)], backlinks=40)
    tariffs = _tariffs(*[{"crowd": 20, "articles": 10, "submits": 20}] * 4)
    plan = build_plan(raw, tariffs, page_checks=_checks(HOME), produced_at=STAMP)
    real = plan["first_month"]["scale"]
    assert {row["url"] for row in real["rows"]} == {HOME}
    assert .20 <= real["anchor_mix"]["exact"] <= .25
    assert "не из чего" not in plan["strategy"]["final_comment"]
    assert _home_has_measured_query(plan, HOME)
    assert _exact_share_disclosure("real", real, HOME, home_measured=True) is None



def test_an_empty_plan_with_measured_queries_never_claims_they_are_absent() -> None:
    # Measured keywords exist, but every candidate page fails its page check.
    checks = _checks(*VISIBLE_URLS)
    for row in checks:
        row["response_code"] = 404
    plan = _visible_plan(page_checks=checks)
    assert all(not tariff["rows"] for tariff in plan["first_month"].values())
    intro = plan["strategy"]["intro"]
    assert intro.startswith("Ни одна страница не прошла отбор для плана первого месяца, поэтому план пустой.")
    assert "нет измеренных органических запросов" not in intro
    assert "raw.site_structure" not in intro and "TZ" not in intro
    # The internal diagnostic keeps the technical reason.
    details = [d["detail"] for d in plan["diagnostics"] if d.get("code") == "API_PARTIAL_DATA"]
    assert any("raw.site_structure" in d and "не прошли проверку страниц" in d for d in details)
