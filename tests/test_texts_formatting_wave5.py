"""Exact-base formatting contracts, including observable failure and access order."""

from decimal import Decimal, InvalidOperation, localcontext

import pytest

from linkscope.modules import texts


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "н/д"), (True, "н/д"), (False, "н/д"),
        ({}, "н/д"), ({"available": False, "value": 12}, "н/д"),
        ({"available": 0, "value": 12}, "12"),
        ({"available": None, "value": "12.5"}, "12.5"),
        ({"value": {"value": 12}}, "{'value': 12}"),
        (0, "0"), (-42, "-42"), (10**30, "1000000000000000000000000000000"),
        (Decimal("-0"), "0"), (Decimal("1.230000"), "1,23"),
        (Decimal("1.00000001"), "1,00000001"), (Decimal("NaN"), "NaN"),
        (Decimal("-NaN12"), "-NaN12"), (Decimal("1E+20"), "100000000000000000000"),
        (-0.0, "0"), (1.0, "1"), (1.00000001, "1"),
        (-0.00000001, "-0"), (1.2345678, "1,234568"),
        (float("nan"), "н/д"), (float("inf"), "н/д"), (float("-inf"), "н/д"),
        ("001.20", "001.20"), ("текст", "текст"), ([1, 2], "[1, 2]"),
    ],
)
def test_scalar_and_metric_dialects(raw, expected):
    assert texts.format_named_value(raw) == expected


class TracedMetric(dict):
    def __init__(self, values, events, fail=None):
        super().__init__(values)
        self.events = events
        self.fail = fail

    def get(self, key, default=None):
        self.events.append(("get", key))
        if key == self.fail:
            raise ValueError(f"get {key}")
        return super().get(key, default)

    def __contains__(self, key):
        self.events.append(("contains", key))
        return super().__contains__(key)


@pytest.mark.parametrize(
    ("values", "expected", "events"),
    [
        ({"available": False}, "н/д", [("get", "available")]),
        ({}, "н/д", [("get", "available"), ("contains", "value")]),
        ({"available": 0, "value": 2}, "2",
         [("get", "available"), ("contains", "value"), ("get", "value")]),
    ],
)
def test_metric_access_short_circuits_in_order(values, expected, events):
    observed = []
    assert texts.format_named_value(TracedMetric(values, observed)) == expected
    assert observed == events


def test_availability_failure_precedes_value_access():
    events = []
    with pytest.raises(ValueError, match="^get available$"):
        texts.format_named_value(TracedMetric({"value": 2}, events, fail="available"))
    assert events == [("get", "available")]


class TracedFloat(float):
    def __new__(cls, value, events):
        instance = super().__new__(cls, value)
        instance.events = events
        return instance

    def __int__(self):
        self.events.append("int")
        return super().__int__()

    def __abs__(self):
        self.events.append("abs")
        return super().__abs__()

    def __format__(self, spec):
        self.events.append(("format", spec))
        return super().__format__(spec)


@pytest.mark.parametrize(
    ("value", "expected", "events"),
    [(2.0, "2", ["int", "abs", "int"]),
     (2.25, "2,25", ["int", ("format", ".6f")]),
     (1e15, "1000000000000000", ["int", "abs", ("format", ".6f")])],
)
def test_float_conversion_order(value, expected, events):
    observed = []
    assert texts.format_named_value(TracedFloat(value, observed)) == expected
    assert observed == events


@pytest.mark.parametrize("raw", [Decimal("Infinity"), Decimal("-Infinity")])
def test_decimal_infinity_is_not_silently_made_unavailable(raw):
    with pytest.raises(OverflowError, match="^cannot convert Infinity to integer$"):
        texts.format_named_value(raw)


def test_signalling_decimal_nan_preserves_context_and_failure():
    with localcontext() as context:
        context.traps[InvalidOperation] = True
        context.clear_flags()
        with pytest.raises(InvalidOperation):
            texts.format_named_value(Decimal("sNaN"))
        assert context.flags[InvalidOperation]
    with localcontext() as context:
        context.traps[InvalidOperation] = False
        context.clear_flags()
        assert texts.format_named_value(Decimal("sNaN")) == "sNaN"
        assert context.flags[InvalidOperation]


def test_string_subclass_is_returned_by_identity():
    class Label(str):
        pass

    raw = Label("001.20")
    assert texts.format_named_value(raw) is raw


def test_fallback_string_failure_is_not_swallowed():
    class BrokenLabel:
        def __str__(self):
            raise RuntimeError("label failure")

    with pytest.raises(RuntimeError, match="^label failure$"):
        texts.format_named_value(BrokenLabel())
