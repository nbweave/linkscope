"""Literal serialized strategy oracles for the capacity-windowed schedule.

The schedule is a window over a page queue: the operator priority order first,
then the pool order the selector already ranked. The window is sized by the
monthly link volume and advances by the step that covers the queue once across
the six months.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from linkscope.plan.models import KeywordHit, PageCheck, SelectedPage
from linkscope.plan.pages import _build_strategy


HOME = "https://client.example/"
STAMP = "2026-09-05T12:00:00Z"


def page(name, score=0, position=None, volume=0, *, role="push"):
    url = HOME + name
    return SelectedPage(
        url=url,
        role=role,
        score=Decimal(str(score)),
        keywords=[KeywordHit(name or "client", url, position, volume)],
    )


def strategy(pages, home=HOME, *, checked=False, visibility=True, monthly_links=0, priority=()):
    return _build_strategy(
        pages=pages,
        keywords=[],
        homepage_url=home,
        visibility=visibility,
        checks_supplied=checked,
        priority_urls=priority,
        monthly_links=monthly_links,
    )


def urls(document):
    return [[row["url"] for row in month["pages"]] for month in document["months"]]


def test_months_are_a_literal_window_walking_the_queue():
    pages = [
        page("", role="homepage"),
        page("fast-a", 1, 4, 400),
        page("fast-b", 9, 10, 300),
        page("competitive", 30, 11, 900),
        page("hold", 20, 2, 800),
        page("leader", 2, 1, 1),
        page("rest", 40, 21, 0),
    ]
    rows = [
        ["", "fast-a", "fast-b", "competitive"],
        ["", "fast-b", "competitive", "hold"],
        ["", "competitive", "hold", "leader"],
        ["", "hold", "leader", "rest"],
        ["", "leader", "rest", "fast-a"],
        ["", "rest", "fast-a", "fast-b"],
    ]
    document = strategy(pages)
    assert urls(document) == [[HOME + name for name in row] for row in rows]
    assert [month["month_index"] for month in document["months"]] == [1, 2, 3, 4, 5, 6]
    # Every month now states its own movement through the queue.
    assert len({month["comment"] for month in document["months"]}) == 6


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        ([], [[]] * 6),
        (["a"], [["a", "a", "a", "a"]] * 6),
        (
            ["a", "b"],
            [["a", "b", "a", "b"], ["b", "a", "a", "b"]] * 3,
        ),
        (
            ["a", "b", "c"],
            [
                ["a", "b", "c", "a"],
                ["b", "c", "a", "a"],
                ["c", "a", "b", "a"],
            ] * 2,
        ),
        (
            ["a", "b", "c", "d"],
            [
                ["a", "b", "c", "d"],
                ["b", "c", "d", "a"],
                ["c", "d", "a", "b"],
                ["d", "a", "b", "c"],
                ["a", "b", "c", "d"],
                ["b", "c", "d", "a"],
            ],
        ),
    ],
)
def test_small_pools_wrap_the_window_and_may_repeat_a_month(names, expected):
    document = strategy([page(name, 10 - index) for index, name in enumerate(names)], home=None)
    assert urls(document) == [[HOME + name for name in row] for row in expected]


def test_short_queue_pads_the_four_slot_floor_by_repeating():
    document = strategy([page("a", 9, 5, 100), page("b", 1)])
    rows = [
        ["", "a", "b", "b"],
        ["", "b", "a", "b"],
    ] * 3
    assert urls(document) == [[HOME + name for name in row] for row in rows]


def test_eight_slot_ceiling_holds_when_the_volume_allows_eight_pages():
    pages = [page(str(index), 100 - index, 5, 100 - index) for index in range(10)]
    pages.append(page("", -1, role="homepage"))
    rows = [
        ["", "0", "1", "2", "3", "4", "5", "6"],
        ["", "2", "3", "4", "5", "6", "7", "8"],
        ["", "4", "5", "6", "7", "8", "9", "0"],
        ["", "6", "7", "8", "9", "0", "1", "2"],
        ["", "8", "9", "0", "1", "2", "3", "4"],
        ["", "0", "1", "2", "3", "4", "5", "6"],
    ]
    assert urls(strategy(pages, monthly_links=200)) == [
        [HOME + name for name in row] for row in rows
    ]


def test_capacity_follows_the_monthly_volume():
    pages = [page(str(index), 100 - index, 5, 100 - index) for index in range(10)]
    pages.append(page("", -1, role="homepage"))
    assert len(urls(strategy(pages, monthly_links=0))[0]) == 4
    assert len(urls(strategy(pages, monthly_links=50))[0]) == 5
    assert len(urls(strategy(pages, monthly_links=200))[0]) == 8


def test_missing_homepage_seed_is_not_reconstructed_from_domain():
    pages = [page(str(index), 10 - index, 5, 10 - index) for index in range(4)]
    document = strategy(pages, home=None)
    rows = [
        ["0", "1", "2", "3"],
        ["1", "2", "3", "0"],
        ["2", "3", "0", "1"],
        ["3", "0", "1", "2"],
        ["0", "1", "2", "3"],
        ["1", "2", "3", "0"],
    ]
    assert urls(document) == [[HOME + name for name in row] for row in rows]
    assert all(HOME not in row for row in urls(document))


def test_queue_keeps_the_pool_order_the_selector_produced():
    first = page("z", 5, 4, 40)
    first.keywords.append(KeywordHit("z", first.url, 10, 60))
    pages = [page("b", 6, 4, 100), first, page("a", 6, 10, 100), page("leader", 0, 1, 9999)]
    rows = [
        ["b", "z", "a", "leader"],
        ["z", "a", "leader", "b"],
        ["a", "leader", "b", "z"],
        ["leader", "b", "z", "a"],
        ["b", "z", "a", "leader"],
        ["z", "a", "leader", "b"],
    ]
    assert urls(strategy(pages, home=None)) == [
        [HOME + name for name in row] for row in rows
    ]


def test_operator_priority_order_outranks_the_pool_order():
    pages = [
        page("a", 5, 4, 20),
        page("z", 5, 20, 100),
        page("b", 5, 11, 100),
        page("outside", 4, 21, 10000),
    ]
    document = strategy(pages, home=None, priority=[HOME + "outside", HOME + "z"])
    rows = [
        ["outside", "z", "a", "b"],
        ["z", "a", "b", "outside"],
        ["a", "b", "outside", "z"],
        ["b", "outside", "z", "a"],
        ["outside", "z", "a", "b"],
        ["z", "a", "b", "outside"],
    ]
    assert urls(document) == [[HOME + name for name in row] for row in rows]


def test_duplicate_url_projects_first_page_evidence():
    first = page("same", 1, 4, 10)
    first.check = PageCheck(first.url, 200, True, False, checked_at=STAMP)
    duplicate = page("same", 100, 4, 999)
    document = strategy([first, duplicate], home=None, checked=True)
    expected = {
        "url": first.url,
        "queries": [{"keyword": "same", "position": 4, "volume": 10}],
        "response_code": 200,
        "indexable": True,
        "has_redirect": False,
        "checked_at": STAMP,
    }
    assert document["months"][0]["pages"] == [expected] * 4
    assert list(document) == ["intro", "months", "final_comment"]
    assert list(document["months"][0]) == ["month_index", "pages", "comment"]
    assert list(document["months"][0]["pages"][0]) == list(expected)
    assert list(document["months"][0]["pages"][0]["queries"][0]) == ["keyword", "position", "volume"]


def test_repeated_slots_own_distinct_serialized_rows():
    document = strategy([page("a", 1, 4, 10)], home=None)
    rows = document["months"][0]["pages"]
    rows[0]["queries"][0]["keyword"] = "changed"
    assert rows[1]["queries"][0]["keyword"] == "a"
    assert document["months"][1]["pages"][0]["queries"][0]["keyword"] == "a"


def test_empty_and_structure_introductions_remain_distinct():
    empty = strategy([], home=None, visibility=False)
    structure = strategy([page("a")], home=None, visibility=False)
    assert empty["intro"].startswith(
        "В сохранённом сборе нет измеренных органических запросов, и ни одна страница "
        "не прошла отбор для плана первого месяца, поэтому план пустой."
    )
    assert "Нет органической видимости" not in empty["intro"]
    assert "raw.site_structure" not in empty["intro"] and "TZ" not in empty["intro"]
    assert structure["intro"].startswith(
        "В сохранённом сборе нет измеренных органических запросов; "
        "страницы взяты из структуры сайта."
    )
    assert "Органической видимости нет" not in structure["intro"]
