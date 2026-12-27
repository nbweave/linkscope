# -*- coding: utf-8 -*-
"""Dependency-light delivery-level vocabulary and normalization."""

from __future__ import annotations

from typing import Any

from linkscope.pipeline.stages import PipelineError

DELIVERY_LEVELS: tuple[str, ...] = ("demo", "offline_handoff", "acceptance")
DEFAULT_DELIVERY_LEVEL = "demo"


def normalize_delivery_level(value: Any) -> str:
    """Return a closed-vocabulary delivery level or fail closed."""
    if value is None:
        return DEFAULT_DELIVERY_LEVEL
    if isinstance(value, str):
        key = value.strip().lower()
        if key in DELIVERY_LEVELS:
            return key
    allowed = ", ".join(DELIVERY_LEVELS)
    raise PipelineError(
        f"unknown delivery level {value!r}; expected one of {allowed}"
    )
