# -*- coding: utf-8 -*-
"""Pipeline stage graph. TZ 3.1 / 2.8.

Stage names match STAGE_ORDER keys and the files in outdir.
Section 3.1 module names (collection, classifier, ...) live in
STAGE_TO_MODULE and must match PIPELINE_MODULES in logging.py.
"""

from __future__ import annotations

from pathlib import Path

from linkscope.pipeline.logging import PIPELINE_MODULES

STAGE_COLLECT = "collect"
STAGE_CLASSIFY = "classify"
STAGE_ANALYZE = "analyze"
STAGE_TARIFFS = "tariffs"
STAGE_FORECAST = "forecast"
STAGE_PLAN = "plan"
STAGE_REPORT = "report"

STAGE_ORDER: tuple[str, ...] = (
    STAGE_COLLECT,
    STAGE_CLASSIFY,
    STAGE_ANALYZE,
    STAGE_TARIFFS,
    STAGE_FORECAST,
    STAGE_PLAN,
    STAGE_REPORT,
)

STAGE_OUTPUT: dict[str, str] = {
    STAGE_COLLECT: "raw.json",
    STAGE_CLASSIFY: "classified.json",
    STAGE_ANALYZE: "analysis.json",
    STAGE_TARIFFS: "tariffs.json",
    STAGE_FORECAST: "forecast.json",
    STAGE_PLAN: "plan.json",
    STAGE_REPORT: "report.xlsx",
}

STAGE_DEPENDS: dict[str, tuple[str, ...]] = {
    STAGE_COLLECT: (),
    STAGE_CLASSIFY: (STAGE_COLLECT,),
    STAGE_ANALYZE: (STAGE_COLLECT, STAGE_CLASSIFY),
    # raw.json: article eligibility uses the plan's page selection.
    STAGE_TARIFFS: (STAGE_COLLECT, STAGE_ANALYZE),
    STAGE_FORECAST: (STAGE_ANALYZE, STAGE_TARIFFS),
    STAGE_PLAN: (STAGE_COLLECT, STAGE_ANALYZE, STAGE_TARIFFS),
    STAGE_REPORT: (
        STAGE_COLLECT,
        STAGE_CLASSIFY,
        STAGE_ANALYZE,
        STAGE_TARIFFS,
        STAGE_FORECAST,
        STAGE_PLAN,
    ),
}

# Section 3.1 names <-> file stages.
STAGE_TO_MODULE: dict[str, str] = {
    STAGE_COLLECT: "collection",
    STAGE_CLASSIFY: "classifier",
    STAGE_ANALYZE: "analysis",
    STAGE_TARIFFS: "tariffs",
    STAGE_FORECAST: "forecast",
    STAGE_PLAN: "plan",
    STAGE_REPORT: "report",
}

STAGE_ALIASES: dict[str, str] = {
    "collect": STAGE_COLLECT,
    "collection": STAGE_COLLECT,
    "1": STAGE_COLLECT,
    "classify": STAGE_CLASSIFY,
    "classifier": STAGE_CLASSIFY,
    "2": STAGE_CLASSIFY,
    "analyze": STAGE_ANALYZE,
    "analysis": STAGE_ANALYZE,
    "3": STAGE_ANALYZE,
    "tariffs": STAGE_TARIFFS,
    "4": STAGE_TARIFFS,
    "forecast": STAGE_FORECAST,
    "5": STAGE_FORECAST,
    "plan": STAGE_PLAN,
    "6": STAGE_PLAN,
    "report": STAGE_REPORT,
    "7": STAGE_REPORT,
}


class PipelineError(Exception):
    """Launch error, not a 3.6 code."""


def normalize_stage(name: str | None) -> str | None:
    if name is None or str(name).strip() == "":
        return None
    key = str(name).strip().lower()
    if key not in STAGE_ALIASES:
        raise PipelineError(
            f"unknown stage {name!r}; expected one of {', '.join(STAGE_ORDER)}"
        )
    return STAGE_ALIASES[key]


def stage_path(outdir: Path, stage: str) -> Path:
    return outdir / STAGE_OUTPUT[stage]


assert tuple(STAGE_TO_MODULE[name] for name in STAGE_ORDER) == PIPELINE_MODULES
