"""Optional structure metadata regressions. Authored offline; not executed here."""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from linkscope.collect._projection import _structure_page
from linkscope.modules.collect import collect
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import block_sockets


DAY = date(2026, 8, 17)
CLIENT = "client.example"
RIVALS = ("rival-a.example", "rival-b.example", "rival-c.example")


def _collect_structure(structure):
    with block_sockets():
        return collect(
            CLIENT, RIVALS,
            {"geography": {"country_code": "US", "language_code": "en", "price_geo": "tier1"},
             "currency": "USD", "vertical": "standard", "horizon_months": 12,
             "monotonicity": True},
            source=FixtureSource("healthy", today=DAY),
            site_structure=structure,
            run_id="nav-c-structure", ahrefs_date=DAY,
            now=datetime(2026, 8, 17, tzinfo=timezone.utc),
        )


@pytest.mark.parametrize("depth", [float("inf"), float("-inf"), Decimal("Infinity")])
def test_nonrepresentable_depth_is_omitted_without_losing_collection(depth):
    page = {"url": "https://client.example/a", "path": "/a"}
    expected = _collect_structure({"source": "sitemap", "pages": [page]})
    actual = _collect_structure({"source": "sitemap", "pages": [{**page, "depth": depth}]})
    assert expected.document is not None
    assert actual.document == expected.document
    assert actual.call_log == expected.call_log
    assert actual.diagnostics == expected.diagnostics
    assert actual.status == expected.status
    assert actual.document["client"]["site_structure"]["pages"] == [page]


@pytest.mark.parametrize("depth", [None, "bad", [], {}, float("nan")])
def test_existing_malformed_depth_tolerance_is_unchanged(depth):
    row = {"url": "https://client.example/a", "path": "/a", "depth": depth}
    assert _structure_page(row, metadata=True) == {
        "url": "https://client.example/a", "path": "/a",
    }


@pytest.mark.parametrize("depth,expected", [(0, 0), ("2", 2), (2.9, 2), (True, 1)])
def test_existing_integer_coercion_and_field_order_are_preserved(depth, expected):
    row = {"url": "https://client.example/a", "path": "/a", "depth": depth}
    saved = deepcopy(row)
    page = _structure_page(row, metadata=True)
    assert page == {"url": row["url"], "path": "/a", "depth": expected}
    assert list(page) == ["url", "path", "depth"]
    assert row == saved
    assert _structure_page(row, metadata=False) == {"url": row["url"]}


def test_list_dialect_still_ignores_metadata_and_sourced_empty_is_explicit():
    page = {"url": "https://client.example/a", "path": "/a", "depth": float("inf")}
    listed = _collect_structure([page])
    empty = _collect_structure({"source": "sitemap", "available": False, "pages": []})
    assert listed.document is not None
    assert empty.document is not None
    assert listed.document["client"]["site_structure"] == {
        "available": True, "source": "sitemap", "pages": [{"url": page["url"]}],
    }
    assert empty.document["client"]["site_structure"] == {
        "available": False, "source": "sitemap",
    }


def test_unrelated_conversion_failure_is_not_swallowed():
    class BrokenDepth:
        def __int__(self):
            raise RuntimeError("depth provider failed")

    with pytest.raises(RuntimeError, match="depth provider failed"):
        _structure_page({"url": "https://client.example/", "depth": BrokenDepth()}, metadata=True)
