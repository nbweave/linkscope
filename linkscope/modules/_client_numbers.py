"""Private client-display rules. Never use these strings as calculation inputs.

Related metrics start at two decimal places; only ambiguous values gain
precision, preserving zero, sign and distinctions. Money is deliberately not routed
here: its existing finance formatter and workbook formats remain authoritative.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from typing import Any, Mapping, Sequence

MISSING = "н/д"


def _number(raw: Any) -> Decimal | None:
    if isinstance(raw, Mapping):
        if raw.get("available") is False:
            return None
        raw = raw.get("value")
    if isinstance(raw, bool) or not isinstance(raw, (int, float, Decimal, str)):
        return None
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() else None


def _text(value: Decimal) -> str:
    if value == 0:
        return "0"
    # Bound presentation work for extreme exponents; do not underflow to zero.
    if abs(value.adjusted()) > 50:
        return str(value).replace(".", ",")
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text.replace(".", ",")


def display_numbers(
    values: Mapping[str, Any], *, anchors: Sequence[Any] = ()
) -> dict[str, str]:
    """Format one comparison group directly from raw values, without mutating it.

    Anchors preserve a meaningful boundary (e.g. ratio one). Raise precision
    only when needed; after sixteen places use the exact decimal representation
    rather than merging distinct values or fabricating a measured zero.
    """
    parsed = {key: _number(raw) for key, raw in values.items()}
    distinct = {value for value in parsed.values() if value is not None}
    distinct.update(value for raw in anchors if (value := _number(raw)) is not None)
    rendered = {value: value for value in distinct}
    if distinct and all(abs(value.adjusted()) <= 50 for value in distinct):
        with localcontext() as context:
            context.prec = max(
                28,
                max(len(value.as_tuple().digits) for value in distinct) + 18,
                max(value.adjusted() for value in distinct) + 20,
            )
            places = {value: 2 for value in distinct}
            for _attempt in range(15):
                candidate = {
                    value: value.quantize(
                        Decimal(1).scaleb(-places[value]), rounding=ROUND_HALF_UP
                    )
                    for value in distinct
                }
                buckets: dict[Decimal, set[Decimal]] = {}
                for value, rounded in candidate.items():
                    buckets.setdefault(rounded, set()).add(value)
                ambiguous = {
                    value
                    for value, rounded in candidate.items()
                    if (value != 0 and rounded == 0) or len(buckets[rounded]) > 1
                }
                if not ambiguous:
                    rendered = candidate
                    break
                for value in ambiguous:
                    places[value] += 1
    return {
        key: MISSING if value is None else _text(rendered[value])
        for key, value in parsed.items()
    }


def display_counts(values: Mapping[str, Any]) -> dict[str, str]:
    """Round counted observations directly from source values for human reading.

    A signed observation that would round to zero keeps the existing adaptive
    precision. Money, ratios, percentages and ratings never use this policy.
    The input values, including fractional means and gaps, remain unchanged.
    """
    rendered = display_numbers(values)
    for key, raw in values.items():
        value = _number(raw)
        if value is None or abs(value.adjusted()) > 50:
            continue
        with localcontext() as context:
            context.prec = max(28, len(value.as_tuple().digits) + 2, value.adjusted() + 2)
            rounded = value.quantize(Decimal(1), rounding=ROUND_HALF_UP)
        if rounded != 0 or value == 0:
            rendered[key] = _text(rounded)
    return rendered


def _comparison_values(analysis: Mapping[str, Any], metric: str) -> dict[str, Any]:
    """Collect one comparison group without formatting or changing its values."""

    def bag(raw: Any) -> Mapping[str, Any]:
        return raw if isinstance(raw, Mapping) else {}

    client_metrics = bag(bag(analysis.get("client")).get("metrics"))
    values = {
        "client": client_metrics.get(metric),
        "average": bag(analysis.get("averages")).get(metric),
        "gap": bag(analysis.get("gaps")).get(metric),
    }
    competitors = analysis.get("competitors")
    if isinstance(competitors, (list, tuple)):
        for index, subject in enumerate(competitors):
            values[f"competitor_{index}"] = bag(bag(subject).get("metrics")).get(metric)
    return values


def comparison_display(analysis: Mapping[str, Any], metric: str) -> dict[str, str]:
    """Adaptive precision for numeric comparison cells and non-counted prose."""
    return display_numbers(_comparison_values(analysis, metric))


def counted_comparison_display(analysis: Mapping[str, Any], metric: str) -> dict[str, str]:
    """Counted prose uses raw values, never an already rounded display string."""
    return display_counts(_comparison_values(analysis, metric))


def workbook_number_format(display: str, *, minimum_decimals: int = 0) -> str:
    """Excel display only; callers write the original numeric value unchanged.

    ``minimum_decimals`` preserves an established worksheet presentation floor;
    extra precision is still added when the field-aware display needs it.
    Presentation is bounded: fraction lengths beyond 30 fall back to scientific
    notation ("0.00000000000000E+00"). The normal display path caps at 17 decimal
    places (15 attempts from 2 places), so only the exact-representation fallback
    exceeds this bound.
    """
    if display == MISSING:
        return "General"
    if "e" in display.lower():
        return "0.00000000000000E+00"
    fraction = display.partition(",")[2]
    if len(fraction) > 30:
        return "0.00000000000000E+00"
    decimals = max(minimum_decimals, len(fraction))
    if decimals > 30:
        return "0.00000000000000E+00"
    return "#,##0" + ("." + "0" * decimals if decimals else "")
