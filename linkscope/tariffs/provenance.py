"""Pure target provenance helpers shared by tariffs and pipeline consumers."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from typing import Any, Mapping, Sequence

from linkscope.tariffs.models import TariffsInputError
from linkscope.tariffs.support import exact_tariff_targets


def normalize_exact_targets(
    targets: Mapping[str, Any],
    *,
    tier_order: Sequence[str] | None = None,
) -> dict[str, Decimal] | None:
    """Return canonical targets without raising at validation boundaries."""
    try:
        return exact_tariff_targets(targets, tier_order=tier_order)
    except TariffsInputError:
        return None


def target_input_sha256(
    targets: Mapping[str, Any],
    *,
    tier_order: Sequence[str] | None = None,
) -> str | None:
    """Canonical identity for one exact operator target input."""
    normalized = normalize_exact_targets(targets, tier_order=tier_order)
    if normalized is None:
        return None
    keys = tuple(tier_order) if tier_order is not None else tuple(normalized.keys())
    payload = json.dumps(
        {key: format(normalized[key], "f") for key in keys},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
