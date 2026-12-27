"""Finite raw metrics, with historical conversion failures kept explicit."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import json

import pytest

from linkscope.collect import _projection
from linkscope.sources.base import HomepageUrlRating


@pytest.mark.parametrize(
    "value",
    ["nan", "NaN", "inf", "-Infinity", Decimal("NaN"), Decimal("Infinity")],
)
def test_nonfinite_after_coercion_is_unavailable(value: object) -> None:
    result = _projection.optional_number(value, reason="API_PARTIAL_DATA")
    assert list(result.items()) == [
        ("available", False), ("value", None), ("absence_reason", "API_PARTIAL_DATA"),
    ]
    assert json.loads(json.dumps(result, allow_nan=False)) == result


@pytest.mark.parametrize("value", [None, False, True, float("nan"), float("inf"), -float("inf")])
def test_existing_unavailable_values_keep_shape(value: object) -> None:
    assert list(_projection.optional_number(value).items()) == [
        ("available", False), ("value", None),
    ]
    assert "absence_reason" not in _projection.optional_number(value, reason="")


@pytest.mark.parametrize("value", [0, 0.0, "0", Decimal("0"), -0.0])
def test_measured_zero_is_not_missing(value: object) -> None:
    assert list(_projection.optional_number(value, reason="unused").items()) == [
        ("available", True), ("value", 0.0),
    ]


@pytest.mark.parametrize("value", [12.5, "12.5", Decimal("12.5")])
def test_numeric_representation_does_not_change_evidence(value: object) -> None:
    assert _projection.optional_number(value) == {"available": True, "value": 12.5}
    assert _projection.optional_number(-12.5) == {"available": True, "value": -12.5}


@pytest.mark.parametrize("value,error", [("bad", ValueError), ({}, TypeError), (10**1000, OverflowError)])
def test_conversion_failure_families_are_not_swallowed(value: object, error: type[Exception]) -> None:
    with pytest.raises(error):
        _projection.optional_number(value, reason="API_PARTIAL_DATA")


def test_homepage_projection_retains_provenance_while_rejecting_nonfinite() -> None:
    rating = HomepageUrlRating(
        target="client.example", on=date(2026, 9, 12), url_rating=Decimal("NaN"),
        source="top_pages", extra_history_call=False, url="https://client.example/",
    )
    metric, url = _projection.homepage_metric(rating)
    assert metric == {"available": False, "value": None, "absence_reason": "API_PARTIAL_DATA"}
    assert url == "https://client.example/"
    assert rating.source == "top_pages"
    assert rating.extra_history_call is False
