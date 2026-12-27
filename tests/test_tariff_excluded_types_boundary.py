# -*- coding: utf-8 -*-
"""An excluded link type may never come back through the reference mix.

TZ 2.3 is РЕШЕНО: "Исключённые типы ссылок ... бюджет распределяется
на остальные типы". The budget moves to the remaining types; it never returns
to a type the client excluded. Data completeness policy names a silent
substitution as a failure in its own right.

linkscope.tariffs.shares.apply_exclusions zeroes the excluded keys and then, when
nothing positive is left, substitutes EXAMPLE_NONSPAM_SHARES - the worked
example's own mix, which contains exactly the excluded types. These tests pin
the boundary: exclusions are honoured, and an exclusion list that empties the
share map fails closed instead of reinstating the excluded types.
"""

from __future__ import annotations

from typing import Any

import pytest

from linkscope.modules.tariffs import TariffsInputError, compute_tariffs

SETTINGS: dict[str, Any] = {"geo": "tier1", "vertical": "standard", "currency": "USD"}


def _analysis() -> dict[str, Any]:
    """Analysis whose non-spam profile has crowd, articles and submits only."""
    metrics = {
        "referring_domains": {"available": True, "value": 180.0},
        "referring_domains_non_spam": {"available": True, "value": 160.0},
        "referring_domains_growth_year": {"available": True, "value": 40.0},
        "referring_domains_non_spam_growth_year": {"available": True, "value": 35.0},
    }
    competitor_metrics = dict(metrics)
    competitor_metrics["referring_domains_non_spam"] = {
        "available": True,
        "value": 400.0,
    }
    shares = {"crowd": 0.25, "articles": 0.5, "submits": 0.25}
    return {
        "competitor_count": 3,
        "client": {"domain": "client.example", "metrics": metrics},
        "competitors": [
            {"domain": f"rival-{letter}.example", "metrics": dict(competitor_metrics)}
            for letter in "abc"
        ],
        "type_shares": {
            "without_spam": {
                "competitor_average": dict(shares),
                "by_domain": {f"rival-{letter}.example": dict(shares) for letter in "abc"},
            }
        },
    }


def _positive_quantities(document: dict[str, Any], tariff: str) -> set[str]:
    quantities = document["tariffs"][tariff]["quantities"]
    return {key for key, value in quantities.items() if value}


def test_baseline_without_exclusions_uses_the_competitor_profile() -> None:
    document = compute_tariffs(_analysis(), SETTINGS).document
    assert set(document["type_proportions"]) <= {"crowd", "articles", "submits"}


def test_partial_exclusion_moves_budget_to_the_remaining_types() -> None:
    """the excluded type gets nothing, the rest absorb the budget."""
    settings = {**SETTINGS, "excluded_link_types": ["articles"]}
    document = compute_tariffs(_analysis(), settings).document
    assert document["type_proportions"].get("articles", 0) == 0
    for tariff in ("starter", "standard", "growth", "scale"):
        assert "articles" not in _positive_quantities(document, tariff)


def test_excluding_every_profiled_type_moves_to_the_remaining_types() -> None:
    """the budget goes to the other types, never back to an excluded one.

    The competitors' profile holds only crowd, articles and submits. Excluding
    all three empties the analysis-derived map, so the TZ 7.4/7.5 reference mix
    stands in - filtered by the same exclusion set, so what remains is
    regional_directory and homepage.

    Falsifier: the first candidate returned the unfiltered reference mix and the
    Real tariff bought 1 article and 173 submits, both excluded, for 100 percent
    of the target amount.
    """
    settings = {**SETTINGS, "excluded_link_types": ["crowd", "articles", "submits"]}
    document = compute_tariffs(_analysis(), settings).document
    for excluded in ("crowd", "articles", "submits"):
        assert document["type_proportions"].get(excluded, 0) == 0
    assert set(document["type_proportions"]) <= {"regional_directory", "homepage", "pbn"}


def test_known_residual_cheapest_type_topup_ignores_the_exclusion() -> None:
    """Documents an OPEN defect outside apply_exclusions; do not read as approval.

    TZ 7.5 step three tops the remainder up with "самым дешёвым типом из всего
    прайса", which is submits, and linkscope.tariffs.assembly applies that rule
    without consulting excluded_link_types. So an excluded type can still be
    bought even when the share map never contained it.

    Here only submits is excluded, so crowd and articles stay positive and
    apply_exclusions never reaches its fallback: every submit below comes from
    the top-up alone. Reported to the owner because resolving it means choosing
    between excluded-type redistribution and tariff assembly.
    """
    document = compute_tariffs(
        _analysis(), {**SETTINGS, "excluded_link_types": ["submits"]}
    ).document
    assert "submits" not in document["type_proportions"]
    assert document["tariffs"]["scale"]["quantities"]["submits"] > 0


def test_excluding_every_priced_type_fails_closed() -> None:
    """Nothing left on either branch is a genuine dead end."""
    settings = {
        **SETTINGS,
        "excluded_link_types": [
            "crowd",
            "articles",
            "submits",
            "regional_directory",
            "homepage",
            "pbn",
        ],
    }
    with pytest.raises(TariffsInputError) as excinfo:
        compute_tariffs(_analysis(), settings)
    assert "excluded" in str(excinfo.value)


def test_empty_exclusion_list_keeps_the_whole_profile() -> None:
    """An empty list is not an exclusion and must not trip the guard."""
    settings = {**SETTINGS, "excluded_link_types": []}
    document = compute_tariffs(_analysis(), settings).document
    assert document["type_proportions"]["articles"] > 0
