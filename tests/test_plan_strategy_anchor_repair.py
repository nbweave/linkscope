"""Offline regressions for the 2026-10-06 strategy and anchor repair.

Uses unittest so the narrow regression is executable without pytest or a live
provider.  Existing fixtures are not rewritten to disguise changed behavior.
"""

from __future__ import annotations

import json
import copy
import unittest
from collections import Counter
from decimal import Decimal
from pathlib import Path

from linkscope.plan.constants import EXACT_PER_PAGE_CAP, SCHEMA_VERSION
from linkscope.plan.engine import build_plan
from linkscope.plan.models import KeywordHit, PageCheck, SelectedPage
from linkscope.plan.month import (
    _anchor_text,
    _build_month,
    _partial_forms,
    anchor_base,
    exact_base,
    normalise_anchor_mix,
)
from linkscope.plan.pages import _build_strategy, _select_pages, _strategy_page


HOME = "https://client.example/"
STAMP = "2026-10-06T12:00:00Z"


def page(name: str, observations: tuple[tuple[str, int | None, int | None], ...] = ()) -> SelectedPage:
    url = HOME + name
    return SelectedPage(
        url=url,
        role="homepage" if not name else "push",
        score=Decimal("10"),
        keywords=[KeywordHit(text, url, position, volume) for text, position, volume in observations],
        check=PageCheck(url, 200, True, False, checked_at=STAMP),
    )


def strategy(pages: list[SelectedPage], **kwargs):
    return _build_strategy(
        pages=pages,
        keywords=[hit for item in pages for hit in item.keywords],
        homepage_url=HOME if any(item.url == HOME for item in pages) else None,
        visibility=any(item.keywords for item in pages),
        checks_supplied=True,
        monthly_links=100,
        **kwargs,
    )


def signature(month):
    return frozenset(
        (item["url"], query["keyword"], query.get("position"), query.get("volume"))
        for item in month["pages"] for query in item["queries"]
    )


class StrategyRepairTests(unittest.TestCase):
    def test_build_plan_consumes_tariff_allocations_and_existing_language_setting(self):
        pages = [page("")] + [page(f"service-{n}", ((f"open company {n}", 4 + n, 100),)) for n in range(12)]
        settings = {
            "geography": {"price_geo": "tier1", "country_code": "US", "language_code": "en"},
            "currency": "USD", "vertical": "standard", "max_pages_in_plan": 13,
            "priority_pages": [pages[10].url, pages[2].url],
        }
        raw = {
            "run_id": "repair-offline", "settings": settings,
            "client": {
                "domain": "client.example", "metrics": {"backlinks": 180},
                "top_pages": [{"url": HOME}],
                "organic_keywords": [
                    {"keyword": hit.keyword, "best_position_url": hit.url, "best_position": hit.position, "volume": hit.volume}
                    for item in pages for hit in item.keywords
                ],
            },
        }
        amounts = {
            "minimum": {"articles": 13, "submits": 7},
            "basic": {"articles": 30, "submits": 40},
            "maximum": {"articles": 60, "submits": 90},
            "real": {"articles": 100, "submits": 110},
        }
        tariffs = {"settings": settings, "tariffs": {key: {"quantities": qty} for key, qty in amounts.items()}}
        document = build_plan(raw, tariffs, page_checks=[vars(item.check) for item in pages], produced_at=STAMP)
        allocated = set()
        for key, month in document["first_month"].items():
            totals = Counter()
            for row in month["rows"]:
                totals[row["link_type"]] += row["quantity"]
                allocated.add(row["url"])
            self.assertEqual(dict(totals), amounts[key])
        self.assertEqual({row["url"] for row in document["strategy"]["months"][0]["pages"]}, allocated)
        self.assertEqual(len(allocated), 13)
        self.assertEqual(document["schema_version"], "2.0.0")
        partial = [row["anchor"] for month in document["first_month"].values() for row in month["rows"] if row["anchor_class"] == "partial"]
        self.assertEqual(partial, [])
        self.assertTrue(all(row["anchor_class"] == "exact" for month in document["first_month"].values()
                            for row in month["rows"] if row["link_type"] == "articles"))
        self.assertFalse(any("на сайте" in text for text in partial))

    def test_operator_priority_survives_defence_role_and_page_cap(self):
        priority = page("priority", (("already leading", 1, 1),))
        fast = page("fast", (("large opportunity", 4, 10000),))
        selected = _select_pages(
            keywords=priority.keywords + fast.keywords, homepage_url=None,
            priority_urls=[priority.url], structure_urls=[], max_pages=1,
            checks_index={p.url: p.check for p in (priority, fast)}, checks_supplied=True,
        )
        self.assertEqual([p.url for p in selected], [priority.url])
        self.assertEqual(selected[0].role, "defence")
        self.assertIsNone(exact_base(priority.url, selected[0], set()))

    def test_month_one_contains_the_complete_allocation_union_even_above_eight(self):
        pages = [page("")] + [page(f"service-{n}", ((f"measured query {n}", 5 + n, n * 11),)) for n in range(12)]
        allocated = [set(item.url for item in pages[:5]), set(item.url for item in pages[4:])]
        priorities = [pages[10].url, pages[2].url]
        document = strategy(pages, first_month_urls=allocated, priority_urls=priorities)
        first = document["months"][0]["pages"]
        self.assertEqual({item["url"] for item in first}, set.union(*allocated))
        self.assertEqual(len(first), 13)
        self.assertEqual([item["url"] for item in first[:3]], [HOME, *priorities])
        self.assertTrue(all(4 <= len(month["pages"]) <= 8 for month in document["months"][1:]))
        self.assertTrue(all(item["response_code"] == 200 and item["checked_at"] == STAMP for item in first))
        self.assertNotIn("которых нет в первом месяце", document["final_comment"])

    def test_first_month_does_not_claim_unallocated_pages_are_in_work(self):
        pages = [page("")] + [page(f"service-{n}", ((f"query {n}", 5, 50),)) for n in range(7)]
        allocated = {HOME, pages[3].url, pages[5].url}
        first = strategy(pages, first_month_urls=[allocated])["months"][0]["pages"]
        self.assertEqual({item["url"] for item in first}, allocated)

    def test_first_month_rejects_allocations_without_selected_page_evidence(self):
        with self.assertRaisesRegex(ValueError, "selected page"):
            strategy([page("")], first_month_urls=[{HOME, HOME + "not-selected"}])

    def test_zero_allocation_does_not_create_month_one_placements(self):
        document = strategy([page(""), page("available")], first_month_urls=[set(), set(), set(), set()])
        self.assertEqual(document["months"][0]["pages"], [])

    def test_rich_repeated_pages_have_distinct_measured_query_focuses(self):
        observations = (
            ("established leading query", 1, 400),
            ("near top high demand", 4, 800),
            ("near top lower demand", 9, 50),
            ("competitive high demand", 12, 700),
            ("competitive lower demand", 19, 20),
            ("measured without position", None, None),
            ("explicit zero demand", 24, 0),
        )
        pages = [page(f"service-{n}", observations) for n in range(4)]
        document = strategy(pages, first_month_urls=[{item.url for item in pages}])
        months = document["months"]
        self.assertGreaterEqual(len({signature(month) for month in months}), 4)
        self.assertEqual(signature(months[0]), signature(months[5]))
        self.assertTrue(all(4 <= q["position"] <= 10 for p in months[1]["pages"] for q in p["queries"]))
        self.assertTrue(all(11 <= q["position"] <= 20 for p in months[2]["pages"] for q in p["queries"]))
        observed = {(p.url, h.keyword, h.position, h.volume) for p in pages for h in p.keywords}
        self.assertTrue(all(signature(month) <= observed for month in months))
        self.assertIn("исходного", months[5]["comment"])

    def test_full_small_page_pool_uses_measured_priorities_not_only_permutations(self):
        pages = [page("")]
        pages += [page(f"near-{n}", ((f"near query {n}", 4 + n, 400 - n * 10),)) for n in range(3)]
        pages += [page(f"expand-{n}", ((f"expand query {n}", 12 + n, 300 - n * 10),)) for n in range(2)]
        pages += [page("defend", (("defence query", 1, 500),))]
        document = strategy(pages, first_month_urls=[{item.url for item in pages}])
        sets = [{item["url"] for item in month["pages"]} for month in document["months"]]
        self.assertNotEqual(sets[1], sets[2])
        self.assertLess(len(sets[1]), len(sets[0]))
        self.assertTrue(all(urls <= {item.url for item in pages} for urls in sets))

    def test_sparse_queries_repeat_honestly_without_new_metrics(self):
        only = page("only", (("one measured query", 7, None),))
        document = strategy([only], first_month_urls=[{only.url}])
        self.assertEqual(len({signature(month) for month in document["months"]}), 1)
        self.assertTrue(all("volume" not in q for month in document["months"] for p in month["pages"] for q in p["queries"]))
        self.assertIn("ограничен", " ".join(month["comment"] for month in document["months"]))
        self.assertNotIn("будет на позиции", str(document))

    def test_structure_only_copy_never_calls_placeholders_measured_queries(self):
        pages = [page(""), page("service"), page("annual-service-plan")]
        document = strategy(pages, first_month_urls=[{item.url for item in pages}])
        for month in document["months"]:
            with self.subTest(month=month["month_index"]):
                self.assertIn("измеренных запросов нет", month["comment"])
                self.assertNotIn("полный набор запросов исходного сбора", month["comment"])
                self.assertTrue(all("position" not in query and "volume" not in query for item in month["pages"] for query in item["queries"]))
        self.assertIn("Количества ссылок", document["months"][0]["comment"])
        self.assertIn("разрешённый сбор", document["months"][-1]["comment"])

    def test_foreign_query_does_not_borrow_a_pages_identity(self):
        item = page("own", (("own query", 8, 80),))
        item.keywords.insert(0, KeywordHit("foreign query", HOME + "other", 1, 999))
        result = _strategy_page(item.url, item, [], True)
        self.assertEqual(result["queries"], [{"keyword": "own query", "position": 8, "volume": 80}])

    def test_missing_query_uses_an_address_without_translating_the_slug(self):
        item = page("annual-service-plan")
        result = _strategy_page(item.url, item, [], True)
        self.assertEqual(result["queries"], [{"keyword": "Название страницы не задано, адрес /annual-service-plan"}])
        self.assertIsNone(anchor_base(item.url, item, set()))
        self.assertIsNone(exact_base(item.url, item, set()))

    def test_schema_version_makes_the_month_one_exception_explicit(self):
        self.assertEqual(SCHEMA_VERSION, "2.0.0")
        schema = json.loads((Path(__file__).parents[1] / "design/schemas/plan.schema.json").read_text())
        self.assertEqual(schema["properties"]["schema_version"]["enum"], ["1.0.0", "2.0.0"])
        legacy = schema["allOf"][0]
        self.assertEqual(legacy["if"]["properties"]["schema_version"], {"const": "1.0.0"})
        self.assertEqual(legacy["then"]["properties"]["strategy"]["properties"]["months"]["items"]["properties"]["pages"]["maxItems"], 8)
        month = schema["$defs"]["strategy_month"]
        self.assertNotIn("maxItems", month["properties"]["pages"])
        self.assertEqual(month["allOf"][0]["if"]["properties"]["month_index"], {"const": 1})
        self.assertEqual(month["allOf"][0]["else"]["properties"]["pages"]["maxItems"], 8)

    def test_schema_preserves_legacy_bounds_and_rejects_unknown_versions(self):
        try:
            from jsonschema import Draft202012Validator
        except ImportError:
            self.skipTest("jsonschema is unavailable; execute this contract check locally")
        schema = json.loads((Path(__file__).parents[1] / "design/schemas/plan.schema.json").read_text())
        validator = Draft202012Validator(schema)
        pages = [{"url": HOME + str(n), "queries": [{"keyword": f"measured {n}", "position": 5, "volume": 10}]} for n in range(9)]
        document = {
            "schema_version": "2.0.0", "run_id": "schema-boundary", "produced_at": STAMP,
            "settings": {"geography": {"price_geo": "tier1"}},
            "first_month": {
                key: {"rows": [{"link_type": "crowd", "url": HOME, "anchor": HOME, "quantity": 1, "check_status": "not_checked"}]}
                for key in ("starter", "standard", "growth", "scale")
            },
            "strategy": {
                "intro": "Synthetic schema test.", "final_comment": "Synthetic schema test.",
                "months": [{"month_index": n, "pages": copy.deepcopy(pages if n == 1 else pages[:4]), "comment": "Synthetic schema test."} for n in range(1, 7)],
            },
        }
        self.assertTrue(validator.is_valid(document))
        document["schema_version"] = "1.0.0"
        self.assertFalse(validator.is_valid(document))
        document["strategy"]["months"][0]["pages"] = copy.deepcopy(pages[:8])
        self.assertTrue(validator.is_valid(document))
        document["schema_version"] = "2.0.0"
        document["strategy"]["months"][1]["pages"] = copy.deepcopy(pages)
        self.assertFalse(validator.is_valid(document))
        document["strategy"]["months"][1]["pages"] = copy.deepcopy(pages[:4])
        document["schema_version"] = "9.9.9"
        self.assertFalse(validator.is_valid(document))


class AnchorRepairTests(unittest.TestCase):
    def test_existing_language_setting_reaches_explicit_custom_partial_profile(self):
        from unittest.mock import patch
        settings = {"geography": {"price_geo": "tier1", "language_code": "en"}}
        raw = {"settings": settings, "client": {"domain": "client.example", "metrics": {"backlinks": 180},
               "top_pages": [{"url": HOME}], "organic_keywords": [
                   {"keyword": "homepage query", "best_position_url": HOME, "best_position": 5, "volume": 100},
                   {"keyword": "own service query", "best_position_url": HOME + "service", "best_position": 5, "volume": 100},
               ]}}
        tariffs = {"settings": settings, "tariffs": {
            key: {"quantities": {"articles": 10, "crowd": 90}}
            for key in ("starter", "standard", "growth", "scale")
        }}
        bands = {"unanchored": (50, 50), "brand": (20, 20), "exact": (20, 20), "partial": (10, 10)}
        with patch("linkscope.modules.plan.ANCHOR_BANDS", bands):
            plan = build_plan(raw, tariffs, produced_at=STAMP)
        for month in plan["first_month"].values():
            partial = [row["anchor"] for row in month["rows"] if row["anchor_class"] == "partial"]
            self.assertTrue(partial)
            self.assertTrue(all(" on client.example" in text for text in partial))
            self.assertFalse(any("на сайте" in text for text in partial))
            self.assertEqual(sum(row["quantity"] for row in month["rows"] if row["link_type"] == "articles"), 10)

    def test_english_dilution_does_not_append_russian_words(self):
        for query in ("open a company", "company registration", "How to register a business?"):
            with self.subTest(query=query):
                forms = _partial_forms(query, HOME + "service", "Client", language_code="en")
                self.assertTrue(all(query in text and "client.example" in text for text in forms))
                self.assertFalse(any("\u0400" <= c <= "\u04ff" for text in forms for c in text))
                self.assertFalse(any("? on " in text for text in forms))

    def test_russian_dilution_does_not_prefix_a_second_verb(self):
        for query in ("открыть компанию", "зарегистрировать компанию", "оформить документы", "регистрация компании"):
            with self.subTest(query=query):
                forms = _partial_forms(query, HOME + "service", "Client", language_code="ru")
                self.assertTrue(all(query in text for text in forms))
                self.assertFalse(any(text.startswith("оформить " + query) for text in forms))
                self.assertTrue(any("на сайте client.example" in text for text in forms))

    def test_mixed_and_unknown_scripts_use_a_neutral_attachment(self):
        for query in ("регистрация LLC", "شركة جديدة", "新公司", "créer une société", "12345"):
            with self.subTest(query=query):
                forms = _partial_forms(query, HOME + "service", "Client", language_code="en")
                self.assertEqual(forms, (f"{query} - client.example", f"client.example: {query}"))

    def test_ascii_does_not_imply_english_without_language_evidence(self):
        for language in (None, "es", "fr"):
            forms = _partial_forms("abrir una empresa", HOME + "service", "Client", language_code=language)
            self.assertEqual(forms, ("abrir una empresa - client.example", "client.example: abrir una empresa"))

    def test_exact_anchors_keep_the_same_pages_measured_query_verbatim(self):
        measured = "Open a Company - VAT"
        item = page("service", ((measured, 8, 50),))
        item.keywords.insert(0, KeywordHit("foreign high demand", HOME + "foreign", 1, 50000))
        text = _anchor_text(cls="exact", url=item.url, page=item, brand="Client", existing_anchors=set(), visibility=True, already=0)
        self.assertEqual(text, measured)
        self.assertEqual(anchor_base(item.url, item, set()), measured)

    def test_missing_ranking_query_refuses_articles_and_preserves_zero_article_type_totals(self):
        pages = [page(""), page("annual-service-plan")]
        quantities = {"articles": 17, "crowd": 11, "submits": 13, "regional_directory": 5, "homepage": 0, "pbn": 0}
        with self.assertRaisesRegex(ValueError, "articles.*measured"):
            _build_month(
                quantities=quantities, pages=pages, mix=normalise_anchor_mix(), homepage_url=HOME,
                homepage_ratio=Decimal("0.4"), brand="Client", existing_anchors=set(), visibility=False,
                checks_supplied=True, fallback_checked_at=STAMP,
            )
        quantities = {**quantities, "articles": 0}
        result = _build_month(
            quantities=quantities, pages=pages, mix=normalise_anchor_mix(), homepage_url=HOME,
            homepage_ratio=Decimal("0.4"), brand="Client", existing_anchors=set(), visibility=False,
            checks_supplied=True, fallback_checked_at=STAMP,
        )
        by_type = Counter()
        for row in result["rows"]:
            by_type[row["link_type"]] += row["quantity"]
            self.assertIn(row["anchor_class"], {"brand", "unanchored"})
            self.assertNotIn("оформление", row["anchor"])
        self.assertEqual(dict(by_type), {key: qty for key, qty in quantities.items() if qty})

    def test_strict_measured_articles_preserve_quantities_and_page_evidence_without_old_cap(self):
        pages = [page("")] + [page(f"service-{n}", ((f"open company {n}", 4 + n, 500 - n * 10),)) for n in range(4)]
        quantities = {"articles": 60, "crowd": 20, "submits": 50, "regional_directory": 10, "homepage": 0, "pbn": 0}
        result = _build_month(
            quantities=quantities, pages=pages, mix=normalise_anchor_mix(), homepage_url=HOME,
            homepage_ratio=Decimal("0.4"), brand="Client", existing_anchors=set(), visibility=True,
            checks_supplied=True, fallback_checked_at=STAMP,
        )
        by_type, exact = Counter(), Counter()
        measured = {item.url: {hit.keyword for hit in item.keywords} for item in pages}
        for row in result["rows"]:
            by_type[row["link_type"]] += row["quantity"]
            self.assertEqual(row["check_status"], "passed")
            if row["anchor_class"] == "exact":
                exact[row["url"]] += row["quantity"]
                self.assertIn(row["anchor"], measured[row["url"]])
        self.assertEqual(dict(by_type), {key: qty for key, qty in quantities.items() if qty})
        self.assertTrue(exact)
        self.assertTrue(any(count > EXACT_PER_PAGE_CAP for count in exact.values()))
        self.assertTrue(all(row["anchor_class"] == "exact" for row in result["rows"] if row["link_type"] == "articles"))


if __name__ == "__main__":
    unittest.main()
