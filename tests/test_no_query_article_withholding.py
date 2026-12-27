# -*- coding: utf-8 -*-
"""Owner decision 2026-10-16: no eligible measured query, no purchased articles.

Mission NO-QUERY-ARTICLE-ALLOCATION. When no page the plan
selects has an own-page measured ranking query outside TOP-1-3, the tariffs
withhold articles, keep the money targets, and assemble the remaining
permitted, priced types with the existing allocator. The plan re-checks the
same predicate, and the report explains the withholding in Russian.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Sequence

import pytest
from openpyxl import load_workbook

import linkscope.pipeline.runner as pipeline_runner
from linkscope.modules.plan import article_query_available, build_plan
from linkscope.modules.tariffs import (
    TariffsInputError,
    compute_tariffs,
    min_only_analysis,
)
from linkscope.pipeline import io
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.status import ResultStatus
from linkscope.pipeline.tariff_delivery import tariff_document_is_valid
from linkscope.plan.models import KeywordHit, SelectedPage
from linkscope.plan.month import any_article_anchor
from linkscope.reporting.tariff_options import weights_provenance, withheld_articles_note
from linkscope.sources.base import OrganicKeyword
from linkscope.sources.fixture import FixtureSource
from linkscope.tariffs.submit_cap import build_capped_option

STAMP = "2026-10-16T00:00:00Z"
PRODUCED = datetime(2026, 10, 16, tzinfo=timezone.utc)
HOME = "https://example.com/"
FOO = "https://example.com/foo"
BAR = "https://example.com/bar"
BAZ = "https://example.com/baz"
WEST = {"geo": "tier1", "vertical": "standard"}
IDS = ("starter", "standard", "growth", "scale")
KINDS = ("crowd", "articles", "submits", "regional_directory", "homepage", "pbn")
WITHHELD_SENTENCE = "Статьи в закупку не включены"
GENERIC_PROVENANCE = "могли быть заданы вручную"


def _kw(keyword: str, url: str, position: int, volume: int = 100) -> dict[str, Any]:
    return {"keyword": keyword, "best_position": position, "best_position_url": url, "volume": volume}


def _raw(
    *,
    keywords: Sequence[dict[str, Any]] = (),
    structure: Sequence[str] | None = None,
    priority: Sequence[str] = (),
    anchors: Sequence[str] = (),
    max_pages: int | None = None,
    backlinks: int = 200,
) -> dict[str, Any]:
    client: dict[str, Any] = {
        "domain": "example.com",
        "metrics": {"backlinks": backlinks},
        "top_pages": [{"url": HOME, "url_rating": 12}],
        "organic_keywords": list(keywords),
    }
    if structure is not None:
        client["site_structure"] = {
            "available": bool(structure),
            "source": "sitemap" if structure else "none",
            "pages": [{"url": url, "depth": 0 if url == HOME else 1} for url in structure],
        }
    if anchors:
        client["anchors"] = [{"anchor": text, "links_to_target": 10} for text in anchors]
    settings: dict[str, Any] = {
        "geography": {"price_geo": "tier1", "country_code": "US", "language_code": "en"},
        "currency": "USD",
        "vertical": "standard",
        "horizon_months": 12,
        "monotonicity": True,
    }
    if priority:
        settings["priority_pages"] = list(priority)
    if max_pages is not None:
        settings["max_pages_in_plan"] = max_pages
    return {
        "schema_version": "1.0.0",
        "run_id": "withholding",
        "produced_at": STAMP,
        "settings": settings,
        "client": client,
        "competitors": [
            {"domain": f"comp{i}.com", "top_pages": [{"url": f"https://comp{i}.com/", "url_rating": 20}]}
            for i in range(4)
        ],
    }


def _checks(*urls: str, **overrides: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for url in urls:
        row = {"url": url, "response_code": 200, "indexable": True, "has_redirect": False, "checked_at": STAMP}
        row.update(overrides.get(url, {}))
        rows.append(row)
    return rows


def _tariffs(settings: dict[str, Any] | None = None, *, available: bool, analysis=None):
    return compute_tariffs(
        analysis if analysis is not None else min_only_analysis(),
        {**WEST, **(settings or {})},
        run_id="withholding",
        produced_at=PRODUCED,
        article_query_available=available,
    )


def _plan(raw, tariffs_document, **kwargs):
    return build_plan(raw, tariffs_document, produced_at=STAMP, **kwargs)


# --- the predicate: the plan's own page selection ------------------------------


@pytest.mark.parametrize(
    ("raw", "checks", "expected"),
    [
        pytest.param(_raw(structure=[HOME, FOO, BAR]), None, False, id="no-query"),
        pytest.param(_raw(), None, False, id="empty-selected-pages"),
        pytest.param(_raw(keywords=[_kw("foo", FOO, 2)]), None, False, id="top-1-3-only"),
        pytest.param(_raw(keywords=[_kw("foo", FOO, 8)]), None, True, id="valid-own-page-query"),
        pytest.param(
            _raw(keywords=[_kw("foo", FOO, 8)], anchors=["foo"]), None, True,
            id="already-used-query-still-eligible",
        ),
        pytest.param(
            _raw(keywords=[_kw("home", HOME, 1), _kw("foo", FOO, 9)]), None, True,
            id="partial-visibility-eligible-alternate-page",
        ),
        pytest.param(
            # The only measured query ranks a page the selection does not keep.
            _raw(keywords=[_kw("bar", BAR, 8)], priority=[BAZ], max_pages=1), None, False,
            id="query-of-an-unselected-url",
        ),
        pytest.param(
            _raw(keywords=[_kw("foo", FOO, 8)]),
            _checks(HOME, FOO, **{FOO: {"response_code": 404}}), False,
            id="eligible-page-rejected-by-supplied-checks",
        ),
    ],
)
def test_predicate_follows_the_plan_page_selection(raw, checks, expected):
    assert article_query_available(raw, None, checks) is expected


def test_a_query_attached_to_another_url_never_makes_a_page_eligible():
    other = KeywordHit(keyword="bar", url=BAR, position=8, volume=100)
    page = SelectedPage(url=FOO, role="zone", score=Decimal("1"), keywords=[other])
    assert any_article_anchor([page], set()) is False
    assert any_article_anchor([replace(page, keywords=[replace(other, url=FOO)])], set()) is True


# --- tariffs: budget preserving withholding -------------------------------------


def _assert_integer_baskets(document: dict[str, Any]) -> None:
    prices = document["price_list"]["unit_prices"]
    priced = [Decimal(str(value)) for value in prices.values() if value]
    previous = None
    for tariff_id in IDS:
        block = document["tariffs"][tariff_id]
        quantities = block["quantities"]
        assert set(quantities) == set(KINDS)
        assert all(isinstance(count, int) and count >= 0 for count in quantities.values())
        for kind, count in quantities.items():
            price = prices.get(kind)
            assert Decimal(str(block["line_totals"][kind])) == (
                Decimal(count) * Decimal(str(price)) if price is not None else 0
            )
        total = Decimal(str(block["total"]))
        target = Decimal(str(block["target_amount"]))
        assert total == sum(Decimal(str(value)) for value in block["line_totals"].values())
        assert total <= target
        # Integer residual: either inside the band or smaller than any unit.
        assert block["in_budget_range"] or target - total < min(priced)
        if previous is not None:
            assert all(quantities[kind] >= previous[kind] for kind in KINDS)
        previous = quantities


def test_withholding_keeps_targets_and_assembles_without_articles():
    kept = _tariffs(available=True).document
    withheld = _tariffs(available=False).document
    assert all(kept["tariffs"][t]["quantities"]["articles"] > 0 for t in IDS)
    assert all(withheld["tariffs"][t]["quantities"]["articles"] == 0 for t in IDS)
    for tariff_id in IDS:
        assert withheld["tariffs"][tariff_id]["target_amount"] == kept["tariffs"][tariff_id]["target_amount"]
    assert withheld["volume"] == kept["volume"]
    assert withheld["purchase_adjustments"] == [
        {
            "type": "articles",
            "reason": "no_eligible_measured_query",
            "withheld_share": kept["type_proportions"]["articles"],
        }
    ]
    assert "articles" not in withheld["type_proportions"]
    assert {k: v for k, v in kept["type_proportions"].items() if k != "articles"} == withheld["type_proportions"]
    _assert_integer_baskets(withheld)
    assert tariff_document_is_valid(withheld)


@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"client_budget": 700},
        {"tariff_targets": {"starter": 500, "standard": 900, "growth": 1800, "scale": 4000}},
        {"shares": {"articles": 0.3, "crowd": 0.2, "submits": 0.4, "regional_directory": 0.1}},
    ],
    ids=["floor-budget", "client-budget", "operator-targets", "supplied-shares"],
)
def test_four_tariffs_stay_integer_monotone_and_article_free(settings):
    # A growing competitor set raises Real above the floor, so a budget fits.
    analysis = min_only_analysis(n_competitors=6, client_rd=1000, competitor_rd=3000, growth=240)
    document = _tariffs(settings, available=False, analysis=analysis).document
    assert all(document["tariffs"][t]["quantities"]["articles"] == 0 for t in IDS)
    _assert_integer_baskets(document)
    assert tariff_document_is_valid(document)


def test_default_reproduces_the_eligible_basket_byte_for_byte():
    for settings in ({}, {"tariff_targets": {"starter": 500, "standard": 900, "growth": 1800, "scale": 4000}}):
        default = compute_tariffs(
            min_only_analysis(), {**WEST, **settings}, run_id="withholding", produced_at=PRODUCED
        )
        eligible = _tariffs(settings, available=True).document
        assert json.dumps(default.document, sort_keys=True) == json.dumps(eligible, sort_keys=True)
        assert default.shares == _tariffs(settings, available=True).shares
        assert "purchase_adjustments" not in eligible


def test_client_exclusion_of_articles_keeps_only_client_provenance():
    excluded = _tariffs({"excluded_link_types": ["articles"]}, available=False).document
    reference = _tariffs({"excluded_link_types": ["articles"]}, available=True).document
    assert "purchase_adjustments" not in excluded
    assert excluded["settings"]["excluded_link_types"] == ["articles"]
    assert excluded["tariffs"] == reference["tariffs"]


@pytest.mark.parametrize(
    "settings",
    [
        {"excluded_link_types": ["crowd", "submits", "regional_directory", "homepage"]},
        {"shares": {"articles": 1, "pbn": 0.5}},
    ],
    ids=["client-excludes-every-other-receiver", "articles-only-priced-share"],
)
def test_no_priced_receiver_left_fails_closed(settings):
    with pytest.raises(TariffsInputError, match="no other permitted link type with a positive share and a price"):
        _tariffs(settings, available=False)


def test_unpriced_receiver_is_never_purchased():
    document = _tariffs(
        {"shares": {"articles": 0.3, "pbn": 0.3, "crowd": 0.2, "submits": 0.2}}, available=False
    ).document
    assert all(document["tariffs"][t]["quantities"]["pbn"] == 0 for t in IDS)
    assert all(document["tariffs"][t]["quantities"]["articles"] == 0 for t in IDS)
    assert all(document["tariffs"][t]["quantities"]["crowd"] > 0 for t in IDS)


def test_one_receiver_takes_the_proportional_budget():
    document = _tariffs({"shares": {"articles": 0.5, "crowd": 0.5}}, available=False).document
    for tariff_id in IDS:
        quantities = document["tariffs"][tariff_id]["quantities"]
        assert quantities["articles"] == 0 and quantities["crowd"] > 0
    assert document["type_proportions"] == {"crowd": 0.5}
    _assert_integer_baskets(document)


def test_tiny_operator_targets_give_an_empty_but_recorded_basket():
    document = _tariffs(
        {"tariff_targets": {"starter": 1, "standard": 1, "growth": 1, "scale": 1}}, available=False
    ).document
    assert all(sum(document["tariffs"][t]["quantities"].values()) == 0 for t in IDS)
    assert [item["type"] for item in document["purchase_adjustments"]] == ["articles"]
    _assert_integer_baskets(document)


def _cap_shares_document(available: bool) -> dict[str, Any]:
    return _tariffs(
        {
            "shares": {"articles": 0.3, "submits": 0.6, "crowd": 0.1},
            "tariff_targets": {"starter": 500, "standard": 1000, "growth": 2000, "scale": 30000},
        },
        available=available,
    ).document


def test_cap200_alternative_never_receives_withheld_articles():
    withheld = _cap_shares_document(False)
    eligible = _cap_shares_document(True)
    real = build_capped_option(withheld, "scale")
    assert real["cap_binding"] is True
    assert "articles" not in real["variant"]["receivers"]
    assert real["variant"]["quantities"]["articles"] == 0
    # The eligible, AdvisoryCo-shaped basket still lets articles receive freed money.
    assert "articles" in build_capped_option(eligible, "scale")["variant"]["receivers"]


# --- serialized contract ----------------------------------------------------------


def test_schema_accepts_the_record_only_on_the_current_version():
    document = _tariffs(available=False).document
    assert document["schema_version"] == "1.2.0"
    assert tariff_document_is_valid(document)
    legacy = {**document, "schema_version": "1.1.0"}
    assert not tariff_document_is_valid(legacy)
    legacy.pop("purchase_adjustments")
    assert tariff_document_is_valid(legacy)
    for bad in (
        [{"type": "articles", "reason": "no_eligible_measured_query", "withheld_share": 0}],
        [{"type": "articles", "reason": "manual", "withheld_share": 0.2}],
        [{"type": "crowd", "reason": "no_eligible_measured_query", "withheld_share": 0.2}],
        [],
    ):
        assert not tariff_document_is_valid({**document, "purchase_adjustments": bad})


def test_current_version_without_target_mapping_stays_invalid():
    document = _tariffs(available=False).document
    document.pop("target_mapping")
    assert not tariff_document_is_valid(document)


def test_operator_tariffs_with_the_record_are_reusable_on_resume(tmp_path):
    document = _tariffs(
        {"tariff_targets": {"starter": 500, "standard": 900, "growth": 1800, "scale": 4000}}, available=False
    ).document
    path = tmp_path / "tariffs.json"
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    assert io.is_valid_stage_json(path, "tariffs") is True
    path.write_text(json.dumps({**document, "schema_version": "1.1.0"}), encoding="utf-8")
    assert io.is_valid_stage_json(path, "tariffs") is False


# --- plan: consistency with the tariffs basis -------------------------------------


def test_plan_builds_the_withheld_basket_and_says_why():
    raw = _raw(keywords=[_kw("home", HOME, 2)], structure=[HOME, FOO, BAR])
    assert article_query_available(raw) is False
    document = _tariffs(available=False).document
    plan = _plan(raw, document)
    for tariff_id in IDS:
        rows = plan["first_month"][tariff_id]["rows"]
        assert not any(row["link_type"] == "articles" for row in rows)
        assert sum(row["quantity"] for row in rows) == sum(document["tariffs"][tariff_id]["quantities"].values())
    assert WITHHELD_SENTENCE in plan["strategy"]["final_comment"]
    unrecorded = {key: value for key, value in document.items() if key != "purchase_adjustments"}
    assert WITHHELD_SENTENCE not in _plan(raw, unrecorded)["strategy"]["final_comment"]


def test_plan_refuses_a_withholding_record_its_pages_contradict():
    raw = _raw(keywords=[_kw("foo", FOO, 8)])
    with pytest.raises(ValueError, match="stale or inconsistent") as refused:
        _plan(raw, _tariffs(available=False).document)
    # The hint names the live page-check cause, not only a recompute.
    assert str(refused.value).endswith(
        "inconsistent with the plan inputs. Tariff-time page selection uses "
        "request-supplied page checks only, so live page checks can differ: "
        "supply the page checks with the request, or recompute tariffs with them"
    )


def test_plan_refuses_a_record_that_still_carries_articles():
    document = _tariffs(available=True).document
    document["purchase_adjustments"] = [
        {"type": "articles", "reason": "no_eligible_measured_query", "withheld_share": 0.5}
    ]
    with pytest.raises(ValueError, match="still allocate article units"):
        _plan(_raw(structure=[HOME, FOO]), document)


def test_direct_build_plan_refusal_is_unchanged_without_a_record():
    with pytest.raises(ValueError, match="articles require an eligible own-page measured ranking query"):
        _plan(_raw(structure=[HOME, FOO, BAR]), _tariffs(available=True).document)


def test_supplied_checks_that_differ_from_the_tariff_basis_are_refused():
    raw = _raw(keywords=[_kw("foo", FOO, 8)])
    rejected = _checks(HOME, FOO, **{FOO: {"response_code": 404}})
    assert article_query_available(raw, None, rejected) is False
    withheld = _tariffs(available=False).document
    assert _plan(raw, withheld, page_checks=rejected)["first_month"]["scale"]["rows"]
    with pytest.raises(ValueError, match="stale or inconsistent"):
        _plan(raw, withheld, page_checks=_checks(HOME, FOO))


def test_homepage_only_query_keeps_articles_and_the_quota_refusal():
    # The homepage is the only eligible page; FOO is selected but defended.
    raw = _raw(keywords=[_kw("home", HOME, 8), _kw("foo top", FOO, 1)], backlinks=50)
    assert article_query_available(raw) is True
    # Five articles exceed the homepage quota of a five-link basket with other pages.
    tariffs = _tariffs({"geo": "emerging", "shares": {"articles": 0.9, "crowd": 0.1}, "tariff_targets": {"starter": 600, "standard": 900, "growth": 1800, "scale": 4000}}, available=True).document
    assert tariffs["tariffs"]["starter"]["quantities"]["articles"] == 5
    assert "purchase_adjustments" not in tariffs
    with pytest.raises(ValueError, match="within the homepage quota"):
        _plan(raw, tariffs)


# --- report and pipeline ------------------------------------------------------------


def test_report_note_is_present_only_when_withheld():
    withheld = _tariffs(available=False).document
    assert WITHHELD_SENTENCE in withheld_articles_note(withheld)
    assert "50,00%" in withheld_articles_note(withheld)
    assert withheld_articles_note(_tariffs(available=True).document) == ""
    assert withheld_articles_note(_tariffs({"excluded_link_types": ["articles"]}, available=False).document) == ""


# The exact client sentences. They must stay true whenever the predicate is
# false: no query at all (RTE shape) and a defended TOP-1-3 page that also
# ranks outside TOP-1-3 (its position-35 query still takes no exact anchor).
PLAN_WITHHELD_TEXT = (
    " Статьи в закупку не включены: точный анкор статьи мы составляем только из "
    "собственного измеренного поискового запроса страницы с позицией вне первой "
    "тройки, а в плане нет страницы, где такой анкор допустим (страницы, которые "
    "мы защищаем из-за запросов в первой тройке, точных анкоров не получают). "
    "Доля бюджета, которая приходилась на статьи, распределена между остальными "
    "разрешёнными типами ссылок с известной ценой по тем же правилам расчёта."
)
REPORT_WITHHELD_TEXT = (
    "Статьи в закупку не включены: точный анкор статьи можно составить только из "
    "собственного измеренного поискового запроса страницы с позицией вне первой "
    "тройки, а в плане нет страницы, где такой анкор допустим (страницы, которые "
    "мы защищаем из-за запросов в первой тройке, точных анкоров не получают). "
    "Исходный вес статей в расчёте (50,00%) распределён между остальными "
    "разрешёнными типами с известной ценой по тем же правилам расчёта, поэтому в "
    'столбце "Исходная доля для распределения" у статей ноль. Средние доли статей '
    "в выборке со спамом и без спама показаны без изменений. "
)


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(_raw(structure=[HOME, FOO, BAR]), id="rte-shaped-zero-queries"),
        pytest.param(
            _raw(keywords=[_kw("foo top", FOO, 2), _kw("foo deep", FOO, 35)], structure=[HOME, FOO]),
            id="defence-page-with-a-position-35-query",
        ),
    ],
)
def test_client_text_is_exact_and_true_when_no_page_can_take_an_article(raw):
    from linkscope.plan.engine import _select_plan_page_set

    pages = _select_plan_page_set(raw, raw["settings"], None, max_pages=None).pages
    if any(page.keywords for page in pages):
        # The defended page really carries a measured query outside TOP-1-3.
        foo = next(page for page in pages if page.url == FOO)
        assert foo.role == "defence"
        assert any(hit.position == 35 and hit.url == FOO for hit in foo.keywords)
    assert article_query_available(raw) is False
    document = _tariffs(available=False).document
    comment = _plan(raw, document)["strategy"]["final_comment"]
    assert comment.endswith(PLAN_WITHHELD_TEXT)
    assert comment.count(WITHHELD_SENTENCE) == 1
    assert withheld_articles_note(document) == REPORT_WITHHELD_TEXT
    for text in (PLAN_WITHHELD_TEXT, REPORT_WITHHELD_TEXT):
        assert not set(text) & set("«»—–“”")


class _ProtectedOrganicSource(FixtureSource):
    """Every measured client query is in TOP-1-3, so no page can take an article."""

    def organic_keywords(
        self, domain: str, *, country: str | None = "us", on: date | None = None, limit: int = 250,
    ) -> Sequence[OrganicKeyword]:
        return tuple(
            replace(hit, best_position=2)
            for hit in super().organic_keywords(domain, country=country, on=on, limit=limit)
        )


@pytest.fixture(scope="module")
def withheld_run(tmp_path_factory) -> dict[str, Any]:
    outdir = tmp_path_factory.mktemp("withheld-run")
    plans: list[Any] = []
    real_run_plan = pipeline_runner.run_plan

    def record(*args, **kwargs):
        plans.append(kwargs["tariffs"])
        return real_run_plan(*args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pipeline_runner, "run_plan", record)
        result = run_pipeline(
            "client.example",
            ["comp1.example", "comp2.example", "comp3.example"],
            outdir=outdir,
            source=_ProtectedOrganicSource(),
            geo="emerging",
            vertical="standard",
            country_code="RU",
            language_code="ru",
        )
    return {"result": result, "outdir": outdir, "plan_tariffs": plans}


def test_pipeline_withholds_and_binds_every_stage_to_the_adjusted_basket(withheld_run):
    result, outdir = withheld_run["result"], withheld_run["outdir"]
    assert result.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}, result.error
    tariffs = json.loads((outdir / "tariffs.json").read_text(encoding="utf-8"))
    assert withheld_run["plan_tariffs"] == [tariffs]
    assert [item["type"] for item in tariffs["purchase_adjustments"]] == ["articles"]
    assert all(tariffs["tariffs"][t]["quantities"]["articles"] == 0 for t in IDS)
    forecast = json.loads((outdir / "forecast.json").read_text(encoding="utf-8"))
    assert forecast["by_tariff"].keys() == set(IDS)
    plan = json.loads((outdir / "plan.json").read_text(encoding="utf-8"))
    assert not any(row["link_type"] == "articles" for t in IDS for row in plan["first_month"][t]["rows"])


def test_workbook_states_the_withholding_and_keeps_the_observed_shares(withheld_run):
    result, outdir = withheld_run["result"], withheld_run["outdir"]
    path = result.report_path or result.provisional_report_path
    assert path is not None
    texts = [
        str(cell.value)
        for sheet in load_workbook(path, read_only=True).worksheets
        for row in sheet.iter_rows()
        for cell in row
        if isinstance(cell.value, str)
    ]
    assert any(WITHHELD_SENTENCE in text and "Средние доли статей" in text for text in texts)
    analysis = json.loads((outdir / "analysis.json").read_text(encoding="utf-8"))
    tariffs = json.loads((outdir / "tariffs.json").read_text(encoding="utf-8"))
    provenance = weights_provenance(analysis, tariffs)
    assert provenance.startswith(WITHHELD_SENTENCE)
    assert "Исходные доли остальных типов совпадают со средней долей без спама" in provenance
    assert GENERIC_PROVENANCE not in provenance
    # Without the record the same weights would be blamed on manual input.
    unrecorded = {key: value for key, value in tariffs.items() if key != "purchase_adjustments"}
    assert WITHHELD_SENTENCE not in weights_provenance(analysis, unrecorded)
    assert GENERIC_PROVENANCE in weights_provenance(analysis, unrecorded)


def test_pipeline_hands_raw_and_request_page_checks_to_tariffs(tmp_path, monkeypatch):
    """D4: live checks are not hoisted; request-supplied checks are reused as is."""
    seen: list[dict[str, Any]] = []
    real_run_tariffs = pipeline_runner.run_tariffs

    def record(*args, **kwargs):
        seen.append(kwargs)
        return real_run_tariffs(*args, **kwargs)

    monkeypatch.setattr(pipeline_runner, "run_tariffs", record)
    supplied = _checks("https://client.example/")
    run_pipeline(
        "client.example",
        ["comp1.example", "comp2.example", "comp3.example"],
        outdir=tmp_path,
        source=_ProtectedOrganicSource(),
        geo="emerging",
        vertical="standard",
        country_code="RU",
        language_code="ru",
        page_checks=supplied,
        stop_after="tariffs",
    )
    assert len(seen) == 1
    assert seen[0]["page_checks"] == supplied
    assert seen[0]["raw"] == json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))


GUIDE = "https://client.example/guide"


class _GuideOnlyEligibleSource(FixtureSource):
    """Only /guide (position 18) ranks outside TOP-1-3; every other query is TOP-3."""

    def organic_keywords(
        self, domain: str, *, country: str | None = "us", on: date | None = None, limit: int = 250,
    ) -> Sequence[OrganicKeyword]:
        return tuple(
            hit if hit.best_position_url == GUIDE else replace(hit, best_position=2)
            for hit in super().organic_keywords(domain, country=country, on=on, limit=limit)
        )


@pytest.mark.parametrize("guide_code", [404, 200], ids=["checks-reject-guide", "checks-accept-guide"])
def test_request_page_checks_decide_article_purchase_through_the_real_tariffs_step(tmp_path, guide_code):
    """steps.run_tariffs passes the request checks into the predicate, unmocked."""
    checks = _checks(
        "https://client.example/", "https://client.example/widgets", "https://client.example/pricing", GUIDE,
        **{GUIDE: {"response_code": guide_code}},
    )
    result = run_pipeline(
        "client.example", RIVALS, outdir=tmp_path, source=_GuideOnlyEligibleSource(),
        geo="emerging", vertical="standard", country_code="RU", language_code="ru",
        page_checks=checks, stop_after="plan",
    )
    assert result.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}, result.error
    tariffs = json.loads((tmp_path / "tariffs.json").read_text(encoding="utf-8"))
    plan = json.loads((tmp_path / "plan.json").read_text(encoding="utf-8"))
    planned = {row["link_type"] for t in IDS for row in plan["first_month"][t]["rows"]}
    if guide_code == 404:
        # Without the request checks /guide would count and articles would be bought.
        assert [item["type"] for item in tariffs["purchase_adjustments"]] == ["articles"]
        assert all(tariffs["tariffs"][t]["quantities"]["articles"] == 0 for t in IDS)
        assert "articles" not in planned
        assert plan["strategy"]["final_comment"].endswith(PLAN_WITHHELD_TEXT)
    else:
        assert "purchase_adjustments" not in tariffs
        assert all(tariffs["tariffs"][t]["quantities"]["articles"] > 0 for t in IDS)
        assert "articles" in planned


# --- legal receivers: remainder, monotonic pass and cap200 (root decision) ---------
#
# Only when articles are withheld, the step-3 remainder, the monotonic lift
# and the cap200 alternative may buy nothing but a legal receiver: a type with
# a positive assembly share, a positive price, no client exclusion and not
# withheld. The default allocator keeps the whole-price-list rule of TZ 7.5.

SCHEMA_TO_KEY = {
    "crowd": "crowd", "articles": "article", "submits": "submit",
    "regional_directory": "catalog", "homepage": "main", "pbn": "pbn",
}


def _legal(document: dict[str, Any]) -> set[str]:
    """Schema types a withheld document may buy, read from its own fields."""
    prices = document["price_list"]["unit_prices"]
    barred = set(document["settings"].get("excluded_link_types") or [])
    barred |= {item["type"] for item in document.get("purchase_adjustments", [])}
    return {
        kind
        for kind, share in document["type_proportions"].items()
        if share and share > 0 and (prices.get(kind) or 0) > 0 and kind not in barred
    }


def _bought(document: dict[str, Any]) -> set[str]:
    return {
        kind
        for tariff_id in IDS
        for kind, count in document["tariffs"][tariff_id]["quantities"].items()
        if count
    }


ADVERSARIAL = [
    pytest.param({"excluded_link_types": ["submits"]}, id="cheapest-client-excluded"),
    pytest.param(
        {"shares": {"articles": 0.5, "crowd": 0.25, "submits": 0.25}, "excluded_link_types": ["submits"]},
        id="cheapest-excluded-explicit-shares",
    ),
    pytest.param({"shares": {"articles": 0.5, "crowd": 0.5}}, id="cheapest-zero-share"),
    pytest.param({"shares": {"articles": 0.4, "regional_directory": 0.6}}, id="only-catalog-legal"),
    pytest.param({"shares": {"articles": 0.3, "pbn": 0.3, "crowd": 0.4}}, id="unpriced-pbn-and-zero-share-submits"),
    pytest.param(
        {"shares": {"articles": 0.5, "crowd": 0.5},
         "tariff_targets": {"starter": 500, "standard": 503, "growth": 1799, "scale": 4003}},
        id="zero-share-operator-targets",
    ),
    pytest.param(
        {"shares": {"articles": 0.5, "crowd": 0.3, "homepage": 0.2}, "excluded_link_types": ["submits"],
         "monotonicity": True,
         "tariff_targets": {"starter": 500, "standard": 505, "growth": 511, "scale": 520}},
        id="close-targets-monotonic-lift",
    ),
]


@pytest.mark.parametrize(
    ("settings", "geo"),
    [
        pytest.param(case.values[0], geo, id=f"{case.id}-{geo}")
        for case in ADVERSARIAL
        for geo in ("tier1", "tier2", "emerging")
    ],
)
def test_withheld_baskets_buy_only_legal_receivers(settings, geo):
    document = _tariffs({**settings, "geo": geo}, available=False).document
    legal = _legal(document)
    assert legal, "a withheld document always keeps a legal receiver"
    assert _bought(document) <= legal
    assert "articles" not in _bought(document)
    for tariff_id in IDS:
        block = document["tariffs"][tariff_id]
        remainder = Decimal(str(block["target_amount"])) - Decimal(str(block["total"]))
        cheapest_legal = min(Decimal(str(document["price_list"]["unit_prices"][kind])) for kind in legal)
        # Truthful residual: whatever is left cannot buy one more legal unit.
        assert Decimal(0) <= remainder < cheapest_legal
        assert block["in_budget_range"] is True
    previous = None
    for tariff_id in IDS:
        quantities = document["tariffs"][tariff_id]["quantities"]
        if previous is not None:
            assert all(quantities[kind] >= previous[kind] for kind in KINDS)
        previous = quantities


def test_cheapest_excluded_type_goes_to_the_next_legal_receiver():
    targets = {"starter": 505, "standard": 905, "growth": 1805, "scale": 4005}
    document = _tariffs({"excluded_link_types": ["submits"], "tariff_targets": targets}, available=False).document
    assert all(document["tariffs"][t]["quantities"]["submits"] == 0 for t in IDS)
    assert all(document["tariffs"][t]["quantities"]["crowd"] > 0 for t in IDS)
    # The default path is untouched: it still applies the whole-list remainder.
    kept = _tariffs({"excluded_link_types": ["submits"], "tariff_targets": targets}, available=True).document
    assert kept["tariffs"]["starter"]["quantities"]["submits"] > 0


def test_zero_share_cheapest_type_never_takes_the_remainder():
    document = _tariffs({"shares": {"articles": 0.5, "crowd": 0.5}}, available=False).document
    assert _bought(document) == {"crowd"}
    assert document["type_proportions"] == {"crowd": 0.5}


def test_monotonic_lift_and_remainder_stay_inside_receivers():
    from linkscope.tariffs.assembly import (
        _assemble,
        _enforce_monotonicity,
        price_list,
    )

    prices = price_list("tier1", "standard")
    shares = {"crowd": Decimal("1")}
    common = {"geo": "tier1", "vertical": "standard", "currency": "USD", "mix_threshold_pp": Decimal("10")}
    receivers = frozenset({"crowd"})
    previous = _assemble(Decimal("60"), prices, shares, receivers=receivers, **common)
    current = _assemble(Decimal("65"), prices, shares, receivers=receivers, **common)
    lifted = _enforce_monotonicity(
        current, previous, prices, shares, mix_threshold_pp=Decimal("10"), receivers=receivers
    )
    assert {key for key, count in lifted.quantities.items() if count} == {"crowd"}
    assert lifted.remainder == Decimal("5")
    # Without receivers the historical rule would top up with submits.
    legacy = _enforce_monotonicity(
        _assemble(Decimal("65"), prices, shares, **common), previous, prices, shares,
        mix_threshold_pp=Decimal("10"),
    )
    assert legacy.quantities["submit"] == 1


def test_empty_withheld_basket_reports_a_remainder_below_the_cheapest_legal_unit():
    document = _tariffs(
        {"shares": {"articles": 0.5, "crowd": 0.5},
         "tariff_targets": {"starter": 5, "standard": 5, "growth": 5, "scale": 5}},
        available=False,
    ).document
    for tariff_id in IDS:
        block = document["tariffs"][tariff_id]
        # 5 USD buys one submit, but submits carry no share: nothing is bought.
        assert sum(block["quantities"].values()) == 0
        assert block["total"] == 0 and block["in_budget_range"] is True


@pytest.mark.parametrize(
    "settings",
    [
        {"shares": {"articles": 0.5, "submits": 0.5}, "excluded_link_types": ["submits"]},
        {"shares": {"articles": 0.5, "pbn": 0.5}},
        {"shares": {"articles": 1}},
    ],
    ids=["only-receiver-client-excluded", "only-receiver-unpriced", "articles-only"],
)
def test_no_legal_receiver_fails_closed(settings):
    with pytest.raises(TariffsInputError, match="no other permitted link type"):
        _tariffs(settings, available=False)


def test_post_assembly_guard_rejects_an_illegal_receiver(monkeypatch):
    import linkscope.tariffs.engine as engine
    from linkscope.tariffs.assembly import assemble_tariffs

    def leaky(targets, geo, vertical, shares, receivers, *, monotonicity=True, **kwargs):
        return assemble_tariffs(
            targets, geo, vertical, shares, monotonicity=monotonicity, **kwargs
        )

    monkeypatch.setattr(engine, "assemble_tariffs_for_receivers", leaky)
    # 505 buys 50 crowd links ($500); the whole-list rule would add one submit ($5).
    targets = {"starter": 505, "standard": 905, "growth": 1805, "scale": 4005}
    with pytest.raises(RuntimeError, match="illegal receiver submit"):
        _tariffs({"shares": {"articles": 0.5, "crowd": 0.5}, "tariff_targets": targets}, available=False)


def test_monotonic_shift_remainder_stays_inside_receivers_without_the_engine_guard(monkeypatch):
    """The second _fill_remainder of _enforce_monotonicity (after the shift)."""
    import linkscope.tariffs.assembly as assembly
    import linkscope.tariffs.engine as engine

    shifted: list[str] = []
    real_enforce = assembly._enforce_monotonicity

    def spy(current, previous, prices, target_shares, **kwargs):
        lifted = {key: max(current.qty(key), previous.qty(key)) for key in assembly.TYPE_KEYS}
        if assembly._cost(lifted, prices) > current.target:
            shifted.append(current.target)
        return real_enforce(current, previous, prices, target_shares, **kwargs)

    monkeypatch.setattr(assembly, "_enforce_monotonicity", spy)
    # The assembler alone must hold the restriction: the guard is disabled.
    monkeypatch.setattr(engine, "_require_legal_receivers", lambda *args: None)
    document = _tariffs(
        {
            "geo": "emerging", "vertical": "high_competition",
            "excluded_link_types": ["submits", "regional_directory"],
            "tariff_targets": {"starter": 250, "standard": 280, "growth": 750, "scale": 1250},
        },
        available=False,
    ).document
    assert shifted, "the scenario must reach the shift path of the monotonic pass"
    legal = _legal(document)
    assert "submits" not in legal and "regional_directory" not in legal
    assert _bought(document) <= legal


# cap200 on a withheld basket: receivers are never articles or illegal types.


def _cap_document(settings: dict[str, Any]) -> dict[str, Any]:
    return _tariffs(
        {**settings, "tariff_targets": {"starter": 600, "standard": 1000, "growth": 2000, "scale": 4000}},
        available=False,
    ).document


@pytest.mark.parametrize(
    "settings",
    [
        {"shares": {"articles": 0.3, "submits": 0.6, "crowd": 0.1}},
        {"shares": {"articles": 0.3, "submits": 0.5, "crowd": 0.1, "regional_directory": 0.1},
         "excluded_link_types": ["crowd"]},
        {"shares": {"articles": 0.3, "submits": 0.5, "pbn": 0.2}},
    ],
    ids=["crowd-receiver", "crowd-excluded", "pbn-unpriced"],
)
def test_cap200_on_withheld_baskets_moves_money_only_to_legal_types(settings):
    document = _cap_document(settings)
    legal = _legal(document)
    for tariff_id in IDS:
        option = build_capped_option(document, tariff_id)
        assert "articles" not in option["variant"]["receivers"]
        assert set(option["variant"]["receivers"]) <= legal
        assert set(option["variant"]["received"]) <= legal - {"submits"}
        assert option["variant"]["quantities"]["articles"] == 0
        assert option["variant"]["quantities"]["submits"] <= 200
    assert build_capped_option(document, "scale")["cap_binding"] is True


def test_cap200_without_another_receiver_keeps_a_truthful_remainder():
    from linkscope.reporting.tariff_options import _cap_state, _received_text

    document = _cap_document({"shares": {"articles": 0.5, "submits": 0.5}})
    option = build_capped_option(document, "scale")
    assert option["cap_binding"] is True
    assert option["variant"]["receivers"] == ["submits"]
    assert option["variant"]["received"] == {}
    assert option["variant"]["redistributed_amount"] == 0
    assert option["variant"]["remainder_amount"] == option["capped"]["unspent_to_target"] > 0
    assert _received_text(option, "USD") == "Переложить деньги не во что"
    assert _cap_state(option) == "Лимит применён, переложить деньги не во что"


def test_cap200_bars_a_withheld_type_even_if_saved_weights_still_list_it():
    document = _cap_document({"shares": {"articles": 0.3, "submits": 0.6, "crowd": 0.1}})
    document["type_proportions"] = {**document["type_proportions"], "articles": 0.3}
    document["settings"] = {**document["settings"], "excluded_link_types": ["crowd"]}
    option = build_capped_option(document, "scale")
    assert option["variant"]["receivers"] == ["submits"]
    assert option["variant"]["quantities"]["articles"] == 0
    # A document without the record keeps the historical weights as is.
    unrecorded = {key: value for key, value in document.items() if key != "purchase_adjustments"}
    assert "articles" in build_capped_option(unrecorded, "scale")["variant"]["receivers"]


# --- default path: deterministic baseline digest -----------------------------------

BASE_ASSEMBLY_DIGEST = "0de07a20c4d6ed52a543bd5caa713f46031a538aa750c16541109b1c4f225fd1"


def _assembly_grid():
    shares_cases = [
        None,
        {"crowd": "1"},
        {"article": "0.5", "crowd": "0.5"},
        {"submit": "0.2", "crowd": "0.3", "catalog": "0.5"},
        {"article": "0.3", "pbn": "0.3", "crowd": "0.2", "submit": "0.2"},
        {"main": "0.4", "article": "0.6"},
        {"crowd": "0.01", "submit": "0.99"},
    ]
    target_cases = [
        {"starter": "1", "standard": "1", "growth": "1", "scale": "1"},
        {"starter": "500", "standard": "900", "growth": "1800", "scale": "4000"},
        {"starter": "300", "standard": "301", "growth": "1000", "scale": "999999"},
        {"starter": "20000", "standard": "45000", "growth": "90000", "scale": "250000"},
        {"starter": "7", "standard": "13", "growth": "270", "scale": "271"},
    ]
    for geo in ("tier1", "tier2", "emerging"):
        for vertical in ("standard", "high_competition"):
            for shares in shares_cases:
                for targets in target_cases:
                    for monotonicity in (True, False):
                        yield geo, vertical, shares, targets, monotonicity


def test_default_assembler_is_byte_identical_to_the_base_commit():
    import hashlib
    from dataclasses import asdict

    from linkscope.modules.tariffs import assemble_basket, assemble_tariffs

    rows = []
    for geo, vertical, shares, targets, monotonicity in _assembly_grid():
        tariff_set = assemble_tariffs(targets, geo, vertical, shares, monotonicity=monotonicity)
        rows.append(json.loads(json.dumps(asdict(tariff_set), default=str, sort_keys=True)))
        for target in targets.values():
            basket = assemble_basket(target, geo, vertical, shares)
            rows.append(json.loads(json.dumps(asdict(basket), default=str, sort_keys=True)))
    assert len(rows) == 2100
    digest = hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()
    assert digest == BASE_ASSEMBLY_DIGEST


# --- compute_tariffs keyword: facade, monkeypatch and signature consequences -------


def test_facade_reexports_the_engine_function():
    import linkscope.modules.tariffs as facade
    import linkscope.tariffs.engine as engine

    assert facade.compute_tariffs is engine.compute_tariffs
    assert "compute_tariffs" in facade.__all__
    assert "assemble_tariffs_for_receivers" not in vars(facade)


def test_signature_adds_only_a_trailing_keyword_only_default_true():
    import inspect

    parameters = list(inspect.signature(compute_tariffs).parameters.values())
    assert [(p.name, p.kind, p.default) for p in parameters] == [
        ("analysis", inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.empty),
        ("settings", inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.empty),
        ("run_id", inspect.Parameter.KEYWORD_ONLY, None),
        ("produced_at", inspect.Parameter.KEYWORD_ONLY, None),
        ("k", inspect.Parameter.KEYWORD_ONLY, None),
        ("shares", inspect.Parameter.KEYWORD_ONLY, None),
        ("article_query_available", inspect.Parameter.KEYWORD_ONLY, True),
    ]


def test_old_positional_and_keyword_calls_are_unchanged():
    analysis = min_only_analysis()
    positional = compute_tariffs(analysis, dict(WEST), run_id="old", produced_at=PRODUCED)
    keywords = compute_tariffs(
        analysis=analysis, settings=dict(WEST), run_id="old", produced_at=PRODUCED, k="0.625", shares=None
    )
    explicit = compute_tariffs(
        analysis, dict(WEST), run_id="old", produced_at=PRODUCED, article_query_available=True
    )
    assert positional.document == keywords.document == explicit.document
    assert "purchase_adjustments" not in positional.document
    with pytest.raises(TypeError):
        compute_tariffs(analysis, dict(WEST), "old")  # type: ignore[misc]


@pytest.mark.parametrize("available", [True, False])
def test_facade_price_list_monkeypatch_governs_both_paths(monkeypatch, available):
    import linkscope.modules.tariffs as facade

    real = facade.price_list
    calls: list[tuple[Any, Any]] = []

    def patched(geo, vertical):
        calls.append((geo, vertical))
        prices = dict(real(geo, vertical))
        prices["crowd"] = Decimal("0")
        return prices

    monkeypatch.setattr(facade, "price_list", patched)
    settings = {"shares": {"articles": 0.4, "crowd": 0.3, "regional_directory": 0.3}}
    document = _tariffs(settings, available=available).document
    assert calls, "the facade price list was not consulted"
    assert document["price_list"]["unit_prices"].get("crowd") in (None, 0)
    if available:
        assert "purchase_adjustments" not in document
    else:
        # The patched list makes crowd unpriced, so it can never receive.
        assert "crowd" not in _bought(document)
        assert _bought(document) == {"regional_directory"}
        monkeypatch.setattr(
            facade, "price_list",
            lambda geo, vertical: {**real(geo, vertical), "crowd": Decimal("0"), "catalog": Decimal("0")},
        )
        with pytest.raises(TariffsInputError, match="no other permitted link type"):
            _tariffs(settings, available=False)


def test_facade_assemble_tariffs_is_not_consulted_on_the_withheld_path(monkeypatch):
    """The receivers-restricted entry is internal, not part of the facade."""
    import linkscope.modules.tariffs as facade

    real = facade.assemble_tariffs
    calls: list[Any] = []

    def recording(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(facade, "assemble_tariffs", recording)
    withheld = _tariffs(available=False).document
    assert calls == []
    assert [item["type"] for item in withheld["purchase_adjustments"]] == ["articles"]
    # The same patch is live on the default path, so its absence above is real.
    _tariffs(available=True)
    assert len(calls) == 1


# --- resume: legacy documents are readable, never reused as a calculation basis ----


OPERATOR_TARGETS = {"starter": 20000, "standard": 45000, "growth": 90000, "scale": 250000}
RIVALS = ["comp1.example", "comp2.example", "comp3.example"]


def _operator_settings() -> dict[str, Any]:
    return {
        "geo": "tier2", "vertical": "standard", "currency": "EUR", "monotonicity": True,
        "horizon": 12, "tariff_targets": dict(OPERATOR_TARGETS),
    }


def _run_withheld(outdir, settings, **kwargs):
    return run_pipeline(
        "client.example", RIVALS, settings, outdir=outdir, source=_ProtectedOrganicSource(),
        country_code="RU", language_code="ru", **kwargs,
    )


def _legacy(document: dict[str, Any]) -> dict[str, Any]:
    """The same document as a valid 1.1.0 producer would have written it."""
    legacy = {key: value for key, value in document.items() if key != "purchase_adjustments"}
    legacy["schema_version"] = "1.1.0"
    assert tariff_document_is_valid(legacy)
    return legacy


def test_operator_exact_reuses_only_a_current_version_basis(tmp_path):
    from linkscope.pipeline.settings import parse_pipeline_settings
    from linkscope.pipeline.tariff_delivery import cached_tariffs_match_settings, operator_target_mapping_ready

    settings = _operator_settings()
    first = _run_withheld(tmp_path, settings, stop_after="plan")
    assert first.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}, first.error
    path = tmp_path / "tariffs.json"
    current = json.loads(path.read_text(encoding="utf-8"))
    assert current["purchase_adjustments"][0]["type"] == "articles"
    cfg = parse_pipeline_settings(settings, country_code="RU", language_code="ru")
    assert cached_tariffs_match_settings(path, cfg) is True
    resumed = _run_withheld(tmp_path, settings, stop_after="plan")
    assert "tariffs" in resumed.skipped and "tariffs" not in resumed.ran

    legacy = _legacy(current)
    path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
    # Readable under its own contract ...
    assert io.is_valid_stage_json(path, "tariffs") is True
    assert operator_target_mapping_ready(legacy, OPERATOR_TARGETS) is True
    # ... but never a resumable calculation basis: tariffs are regenerated.
    assert cached_tariffs_match_settings(path, cfg) is False
    regenerated = _run_withheld(tmp_path, settings, stop_after="plan")
    assert regenerated.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}
    assert {"tariffs", "forecast", "plan"} <= set(regenerated.ran)
    rebuilt = json.loads(path.read_text(encoding="utf-8"))
    assert rebuilt["schema_version"] == "1.2.0"
    assert rebuilt["purchase_adjustments"] == current["purchase_adjustments"]
    assert rebuilt["tariffs"] == current["tariffs"]


def _make_query_eligible(outdir) -> None:
    raw_path = outdir / "raw.json"
    raw = json.loads(raw_path.read_text(encoding="utf-8"))
    hit = next(item for item in raw["client"]["organic_keywords"] if item["best_position_url"] != "https://client.example/")
    hit["best_position"] = 8
    raw_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")


def test_operator_exact_bound_book_refuses_a_changed_upstream(tmp_path):
    settings = _operator_settings()
    built = _run_withheld(tmp_path, settings)
    assert built.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}, built.error
    book = (built.report_path or built.provisional_report_path).read_bytes()
    _make_query_eligible(tmp_path)
    refused = _run_withheld(tmp_path, settings)
    assert refused.status is ResultStatus.FAILED
    assert "report provenance does not match" in str(refused.error)
    assert (built.report_path or built.provisional_report_path).read_bytes() == book


def test_operator_exact_stale_withheld_basket_is_not_reused_after_inputs_change(tmp_path):
    settings = _operator_settings()
    built = _run_withheld(tmp_path, settings, stop_after="plan")
    assert built.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}, built.error
    _make_query_eligible(tmp_path)
    # A new plan never consumes the stale withholding record.
    (tmp_path / "plan.json").unlink()
    stale = _run_withheld(tmp_path, settings, stop_after="plan")
    assert stale.status is ResultStatus.FAILED
    assert "stale or inconsistent" in str(stale.error)
    assert not (tmp_path / "plan.json").exists()
    # Recomputing from tariffs follows the new evidence: articles come back.
    fresh = _run_withheld(tmp_path, settings, force_from="tariffs")
    assert fresh.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}, fresh.error
    tariffs = json.loads((tmp_path / "tariffs.json").read_text(encoding="utf-8"))
    assert "purchase_adjustments" not in tariffs
    assert all(tariffs["tariffs"][t]["quantities"]["articles"] > 0 for t in IDS)
    plan = json.loads((tmp_path / "plan.json").read_text(encoding="utf-8"))
    assert WITHHELD_SENTENCE not in plan["strategy"]["final_comment"]


def _provisional_bundle(outdir, *, relabel: bool = False):
    """A withheld provisional run at plan with a prepared narrative handoff."""
    from linkscope.narrative.protocol import prepare_handoff
    from linkscope.pipeline.io import write_json_atomic
    from linkscope.pipeline.manifest import seal_report_binding_checkpoint
    from linkscope.pipeline.report_binding import REPORT_BINDING_NAME, capture_report_basis
    from linkscope.pipeline.settings import parse_pipeline_settings

    settings = {"geo": "tier2", "vertical": "standard", "currency": "EUR", "monotonicity": True, "horizon": 12}
    result = _run_withheld(outdir, settings, stop_after="plan")
    assert result.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}, result.error
    path = outdir / "tariffs.json"
    if relabel:
        # Every later hash is taken over the legacy bytes, so only the version differs.
        write_json_atomic(path, _legacy(json.loads(path.read_text(encoding="utf-8"))))
    prepare_handoff(outdir, outdir / ".narrative-handoff", run_id=result.run_id, provider="host")
    basis = capture_report_basis(outdir)
    seal_report_binding_checkpoint(outdir, dict(basis.upstream_sha256))
    write_json_atomic(outdir / REPORT_BINDING_NAME, {
        "binding_version": "1.0.0",
        "report": {"name": "report.xlsx", "sha256": "0" * 64},
        "upstream_sha256": dict(basis.upstream_sha256),
        "manifest": {
            "fingerprint": basis.manifest_fingerprint,
            "created_by_run_id": basis.manifest_created_by_run_id,
        },
    })
    cfg = parse_pipeline_settings(settings, country_code="RU", language_code="ru")
    cfg.narrative_mode = "host"
    return path, settings, cfg


def test_provisional_report_only_route_reuses_a_current_withheld_basis(tmp_path):
    from linkscope.pipeline.tariff_delivery import cached_tariffs_match_settings, provisional_tariffs_reuse_allowed

    path, settings, cfg = _provisional_bundle(tmp_path)
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["purchase_adjustments"][0]["type"] == "articles"
    assert document["target_mapping"]["mode"] == "competitor_proposal"
    assert provisional_tariffs_reuse_allowed(path, cfg, document) is True
    assert cached_tariffs_match_settings(path, cfg) is True
    resumed = _run_withheld(tmp_path, settings, narrative_mode="host", stop_after="tariffs")
    assert "tariffs" in resumed.skipped and "tariffs" not in resumed.ran


def test_provisional_report_only_route_never_reuses_a_legacy_basis(tmp_path):
    from linkscope.pipeline.tariff_delivery import cached_tariffs_match_settings, provisional_tariffs_reuse_allowed

    path, _settings, cfg = _provisional_bundle(tmp_path, relabel=True)
    legacy = json.loads(path.read_text(encoding="utf-8"))
    assert legacy["schema_version"] == "1.1.0"
    assert tariff_document_is_valid(legacy)
    assert provisional_tariffs_reuse_allowed(path, cfg, legacy) is False
    assert cached_tariffs_match_settings(path, cfg) is False


@pytest.mark.parametrize("edit", ["drop-record", "restore-articles", "raw-query-now-eligible"])
def test_provisional_stale_basket_or_prose_basis_is_never_reused(tmp_path, edit):
    from linkscope.pipeline.io import write_json_atomic
    from linkscope.pipeline.tariff_delivery import cached_tariffs_match_settings

    path, _settings, cfg = _provisional_bundle(tmp_path)
    document = json.loads(path.read_text(encoding="utf-8"))
    if edit == "drop-record":
        document.pop("purchase_adjustments")
        assert tariff_document_is_valid(document)
        write_json_atomic(path, document)
    elif edit == "restore-articles":
        restored = _tariffs(
            {"geo": "emerging"}, available=True,
            analysis=json.loads((tmp_path / "analysis.json").read_text(encoding="utf-8")),
        ).document
        write_json_atomic(path, {**document, "tariffs": restored["tariffs"]})
    else:
        _make_query_eligible(tmp_path)
    assert cached_tariffs_match_settings(path, cfg) is False
