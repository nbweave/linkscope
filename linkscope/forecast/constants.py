"""Constants and provisional settings for the traffic forecast."""

from __future__ import annotations

from typing import Literal

SCHEMA_VERSION = "3.0.0"
DISPLAY_POLICY_ID = "finite_monthly_series_v1"
HORIZON = 13

K_AGE_NUMERATOR = 0.7
K_LN_MULTIPLIER = 0.9
LN_OFFSET = 2.0
OVERSHOOT_MULTIPLIER = 1.3

DELTA_ASSORTMENT = 0.3
DEFAULT_GAMMA = 0.5
# Warning threshold only. Finite monthly series are retained under v3.
DEFAULT_POTENTIAL_THRESHOLD = 3.0
DEFAULT_PESSIMISTIC_SHIFT = 2
DEFAULT_VERY_PESSIMISTIC_SHIFT = 3

K_REALISTIC: tuple[float, ...] = (
    0.0,
    0.0,
    0.003,
    0.007,
    0.02,
    0.04,
    0.12,
    0.18,
    0.27,
    0.18,
    0.12,
    0.03,
    0.03,
)

SCENARIO_IDS: tuple[str, ...] = (
    "very_pessimistic",
    "pessimistic",
    "realistic",
    "optimistic",
)
TARIFF_IDS: tuple[str, ...] = ("starter", "standard", "growth", "scale")

SCENARIO_WEIGHTS: dict[str, float] = {
    "very_pessimistic": 0.05,
    "pessimistic": 0.20,
    "realistic": 0.55,
    "optimistic": 0.20,
}

TARIFF_ALIASES: dict[str, str] = {
    "starter": "starter",
    "standard": "standard",
    "growth": "growth",
    "scale": "scale",
}

# Default achievable branch: IF(current < potential, potential, current * overshoot).
# ``if`` and ``template_if`` are equivalent; ``max`` selects max(current, potential).
AchievableMode = Literal["max", "if", "template_if"]
