"""Ordered schema and legacy-fixture projections for analysis.

The two dialects, key order and asymmetric given-value names are contracts."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from linkscope.analysis.constants import SCHEMA_TO_FIXTURE, SCHEMA_VERSION, THIRTEEN_FIXTURE
from linkscope.analysis.models import NegativeGrowthMode
from linkscope.analysis.subjects import _SubjectIn
from linkscope.analysis.type_shares import (
    _algorithm_type_count_averages,
    _to_fixture_type_counts,
)


def _build_analysis_schema(
    *,
    rid: str,
    produced: str,
    diagnostics: list[dict[str, Any]],
    n: int,
    client_in: _SubjectIn,
    competitor_ins: Sequence[_SubjectIn],
    client_metrics: Mapping[str, Any],
    per_domain: Mapping[str, Mapping[str, Any]],
    anomalous_subjects: Sequence[str],
    averages: Mapping[str, Any],
    gaps: Mapping[str, Any],
    type_shares_schema: Mapping[str, Any],
    dr_schema: Mapping[str, Any],
    forecast_schema: Mapping[str, Any],
) -> dict[str, Any]:
    flagged = set(anomalous_subjects)
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": rid,
        "produced_at": produced,
        "diagnostics": diagnostics,
        "competitor_count": n,
        "client": {
            "domain": client_in.domain,
            **({"input_host": client_in.input_host} if client_in.input_host else {}),
            "metrics": client_metrics,
        },
        "competitors": [
            {
                "domain": comp.domain,
                **({"input_host": comp.input_host} if comp.input_host else {}),
                "anomalous": comp.domain in flagged,
                "metrics": per_domain[comp.domain],
            }
            for comp in competitor_ins
        ],
        "averages": averages,
        "gaps": gaps,
        "type_shares": type_shares_schema,
        "dr_distribution": dr_schema,
        "forecast_inputs": forecast_schema,
    }


def _build_analysis_fixture(
    *,
    client_in: _SubjectIn,
    competitor_ins: Sequence[_SubjectIn],
    n: int,
    per_domain: Mapping[str, Mapping[str, Any]],
    methods: Mapping[str, Mapping[str, str]],
    mode: NegativeGrowthMode,
    averages: Mapping[str, Any],
    gaps: Mapping[str, Any],
    type_rows: Mapping[str, Mapping[str, int]],
    type_shares_fixture: Mapping[str, Any],
    dr_fixture: Mapping[str, Any],
    forecast_fixture: Mapping[str, Any],
    given_not_computed: Mapping[str, Mapping[str, float]],
    shares_note: str | None,
) -> dict[str, Any]:
    fixture_doc: dict[str, Any] = {
        "contract": "analysis.json",
        "tz_section": "3.2 / 5.2 / 5.3 / 5.4",
        "client": client_in.domain,
        "indicator_order_tz_5_2": list(THIRTEEN_FIXTURE),
        "competitors": [c.domain for c in competitor_ins],
        "competitor_count": n,
        "metrics": {
            domain: _to_fixture_metrics(block, methods.get(domain, {}))
            for domain, block in per_domain.items()
        },
        "averages": {
            "scope": "all_competitors",
            "formula": (
                "arithmetic mean of all competitors; negatives included"
                if mode is NegativeGrowthMode.INCLUDE_ALL
                else "arithmetic mean; negative growth excluded (exclude-negative policy)"
            ),
            "values": _to_fixture_average_values(averages),
        },
        "gaps": {
            "rule": "average_competitors - client, TZ 5.3; no gap for dofollow",
            "values": _to_fixture_average_values(gaps),
        },
        "type_counts": {
            domain: _to_fixture_type_counts(rows) for domain, rows in type_rows.items()
        },
        "type_shares": type_shares_fixture,
        "type_count_averages": _algorithm_type_count_averages(
            [c.domain for c in competitor_ins], type_rows
        ),
        "donor_dr_distribution": dr_fixture,
        "forecast_inputs": forecast_fixture,
        "methods": methods,
        "given_not_computed": given_not_computed,
    }
    if shares_note:
        fixture_doc["type_shares_note"] = shares_note
    return fixture_doc


def _to_fixture_metrics(block: Mapping[str, Any], method: Mapping[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for schema_key, fixture_key in SCHEMA_TO_FIXTURE.items():
        cell = block[schema_key]
        if schema_key == "dofollow_nofollow":
            if cell.get("available"):
                out[fixture_key] = _format_dofollow(cell["dofollow"], cell["nofollow"])
                out["dofollow_share"] = cell["dofollow"]
                out["nofollow_share"] = cell["nofollow"]
            else:
                out[fixture_key] = None
            continue
        out[fixture_key] = cell["value"] if cell.get("available") else None
    out["method"] = dict(method)
    return out


def _to_fixture_average_values(block: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"dofollow_nofollow": None}
    for schema_key, fixture_key in SCHEMA_TO_FIXTURE.items():
        if schema_key == "dofollow_nofollow":
            continue
        cell = block.get(schema_key) or {}
        out[fixture_key] = cell["value"] if cell.get("available") else None
    return out


def _format_dofollow(dofollow: float, nofollow: float) -> str:
    def one(share: float) -> str:
        pct = share * 100.0
        if abs(pct - round(pct)) < 1e-9:
            return f"{int(round(pct))}%"
        text = f"{pct:.1f}".replace(".", ",")
        return f"{text}%"

    return f"{one(dofollow)}/{one(nofollow)}"
