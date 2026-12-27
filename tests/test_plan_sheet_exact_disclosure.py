"""The first-month plan discloses anchor shares outside their TZ 9.3 bands.

The sentence is derived from the plan document and the 9.3 constants rather than
stored, so the sheet cannot drift from the rows printed above it.
"""

from __future__ import annotations

import pytest
from openpyxl.workbook import Workbook

from linkscope.plan.month import exact_band_shortfall
from linkscope.reporting.contracts import TARIFF_IDS
from linkscope.reporting.delivery import _exact_share_disclosure, render_plan

HOME = "https://client.example/"


def _block(*, pages: int, per_page: int, exact: int, home_links: int = 0) -> dict:
    """Literal rows under the default two-class profile."""
    rows: list[dict] = []
    if home_links:
        rows.append({"link_type": "submits", "url": HOME, "anchor": HOME,
                     "quantity": home_links, "anchor_class": "unanchored"})
    for index in range(pages):
        url = f"https://client.example/page-{index}"
        if exact:
            rows.append({"link_type": "crowd", "url": url, "anchor": "пример анкора",
                         "quantity": exact, "anchor_class": "exact"})
    rest = pages * (per_page - exact)
    partial = brand = 0
    first = "https://client.example/page-0"
    for cls, qty in (("partial", partial), ("brand", brand), ("unanchored", rest - partial - brand)):
        if qty:
            rows.append({"link_type": "crowd", "url": first, "anchor": cls,
                         "quantity": qty, "anchor_class": cls})
    return {"rows": rows}


def test_an_exact_shortfall_never_claims_the_superseded_cap() -> None:
    text = _exact_share_disclosure("scale", _block(pages=12, per_page=24, exact=2))
    assert text is not None
    assert "Scale" in text
    assert "8,3 процента" in text
    assert "минимуме 20 процентов" in text
    assert "не более 2" not in text
    assert "срабатывает раньше целевой доли" not in text
    # Whether the site has measured queries is not visible in the rows.
    assert "измеренных запросов" not in text


def test_homepage_presence_never_activates_an_obsolete_cap_claim() -> None:
    block = _block(pages=12, per_page=24, exact=2, home_links=11)
    assert "срабатывает раньше целевой доли" not in _exact_share_disclosure("scale", block, HOME)
    # Counted as an ordinary page, the homepage would break saturation.
    assert "Причина указана в примечании" in _exact_share_disclosure("scale", block)


@pytest.mark.parametrize(
    "block",
    [
        _block(pages=5, per_page=10, exact=0),  # 10 of 50 would clear the floor
        _block(pages=5, per_page=28, exact=0),  # 10 of 140 would not: still no exact at all
        _block(pages=5, per_page=28, exact=1),  # pages below the cap
    ],
)
def test_a_share_the_cap_does_not_explain_points_at_the_strategy_note(block: dict) -> None:
    text = _exact_share_disclosure("scale", block)
    assert text is not None
    assert "не более" not in text
    assert "срабатывает" not in text
    assert text.endswith('Причина указана в примечании на листе "Стратегия на 6 месяцев".')


# Both boundaries of the current exact band are included.
@pytest.mark.parametrize(("per_page", "exact"), [(5, 1), (4, 1), (20, 5)])
def test_a_share_inside_the_band_says_nothing(per_page: int, exact: int) -> None:
    assert _exact_share_disclosure("scale", _block(pages=10, per_page=per_page, exact=exact)) is None


def test_an_exact_share_above_its_ceiling_is_disclosed_too() -> None:
    # 28 of 100 is above the 25 percent ceiling; the floor is met.
    text = _exact_share_disclosure("scale", _block(pages=4, per_page=25, exact=7))
    assert text == (
        "Тариф Scale: доля точных анкоров 28,0 процента при целевом максимуме 25 процентов. "
        'Причина указана в примечании на листе "Стратегия на 6 месяцев".'
    )


def test_below_twenty_percent_exact_the_unanchored_class_overflows() -> None:
    text = _exact_share_disclosure("scale", _block(pages=5, per_page=20, exact=1))
    assert text is not None
    assert "доля точных анкоров 5,0 процента при целевом минимуме 20 процентов" in text
    assert "доля безанкорных ссылок 95,0 процента при целевом максимуме 80 процентов" in text


def test_shortfall_and_overflow_point_at_the_note_without_cap_copy() -> None:
    text = _exact_share_disclosure("scale", _block(pages=12, per_page=40, exact=2))
    assert "срабатывает раньше целевой доли" not in text
    assert text.endswith(
        'Причина указана в примечании на листе "Стратегия на 6 месяцев".'
    )


def test_the_sheet_and_the_plan_stage_round_the_share_the_same_way() -> None:
    # 200 exact of 1001 links rounds to 20.0 percent, identically on both sheets.
    block = _block(pages=10, per_page=100, exact=20, home_links=1)
    assert exact_band_shortfall(block) is None
    assert _exact_share_disclosure("scale", block) is None


@pytest.mark.parametrize("block", [{"rows": []}, {"anchor_mix": {"exact": 0.0}}, {}])
def test_a_tariff_without_rows_says_nothing(block: dict) -> None:
    assert _exact_share_disclosure("scale", block) is None


def test_only_the_failing_tariff_carries_the_sentence_on_the_plan_sheet() -> None:
    blocks = {
        "starter": _block(pages=4, per_page=8, exact=2),
        "standard": _block(pages=4, per_page=10, exact=2),
        "growth": _block(pages=4, per_page=20, exact=5),
        "scale": _block(pages=4, per_page=30, exact=2),
    }
    plan = {"first_month": blocks, "settings": {"client_homepage_url": HOME}}
    tariffs = {
        "tariffs": {t: {"quantities": {}, "total": 0} for t in TARIFF_IDS},
        "settings": {"currency": "EUR"},
    }
    ws = render_plan(Workbook(), plan, tariffs, {"geo": "tier2", "currency": "EUR"})
    disclosures = [
        str(c.value)
        for row in ws.iter_rows()
        for c in row
        if isinstance(c.value, str) and "доля точных анкоров" in c.value
    ]
    assert len(disclosures) == 1
    assert "Scale" in disclosures[0]
    assert "срабатывает раньше целевой доли" not in disclosures[0]


def test_a_homepage_with_a_measured_query_leaves_the_cause_to_the_note() -> None:
    from linkscope.reporting.delivery import _home_has_measured_query

    # Internal pages carry the cap; the homepage took submits only, but it has a
    # measured query, so it may have had room for exact anchors of its own.
    block = _block(pages=12, per_page=19, exact=2, home_links=22)
    plan = {
        "strategy": {"months": [{"pages": [
            {"url": HOME, "queries": [{"keyword": "запрос", "position": 6, "volume": 900}]},
        ]}]},
    }
    assert _home_has_measured_query(plan, HOME)
    assert not _home_has_measured_query({"strategy": {"months": [{"pages": [
        {"url": HOME, "queries": [{"keyword": "Главная страница"}]},
    ]}]}}, HOME)
    measured = _exact_share_disclosure("scale", block, HOME, home_measured=True)
    assert measured.endswith('Причина указана в примечании на листе "Стратегия на 6 месяцев".')
    assert "срабатывает раньше" not in _exact_share_disclosure("scale", block, HOME)
