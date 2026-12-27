# -*- coding: utf-8 -*-
"""Compatibility contract for the stable report facade."""

from __future__ import annotations

import inspect

import linkscope.modules.report as report
import linkscope.reporting.workbook as workbook


PUBLIC_NAMES = (
    "ANALYSIS_METRIC_ROWS",
    "DEFAULT_SCENARIO_WEIGHTS",
    "FORECAST_TEMPLATE_DISCLAIMER",
    "GEO_LABELS",
    "LINK_TYPES",
    "MAX_COMPETITORS",
    "MAX_SHEET_NAME",
    "MIN_COMPETITORS",
    "OFFER_METRIC_ROWS",
    "SCENARIO_IDS",
    "SCENARIO_LABELS",
    "SHEET_ANALYSIS",
    "SHEET_CONCLUSIONS",
    "SHEET_FORECAST",
    "SHEET_FORECAST_LINKS",
    "SHEET_NAMES",
    "SHEET_OFFER",
    "SHEET_PLAN",
    "SHEET_STRATEGY",
    "SHEET_TYPE_SHARES_SHOWCASE",
    "SHEET_TYPE_SHARES_TARIFF",
    "SHEET_WARNINGS",
    "TARIFF_HEADER_ROWS",
    "TARIFF_IDS",
    "TARIFF_LABELS",
    "TYPE_SHARE_KEYS",
    "OfferLayout",
    "ReportError",
    "build_conclusion_blocks",
    "build_workbook",
    "build_workbook_with_diagnostics",
    "cell",
    "offer_layout",
    "resolve_competitor_count",
    "sheet_analysis",
    "sheet_conclusions",
    "sheet_forecast",
    "sheet_forecast_links",
    "sheet_offer",
    "sheet_plan",
    "sheet_strategy",
    "sheet_type_shares",
    "sheet_type_shares_showcase",
    "sheet_type_shares_tariff",
    "sheet_warnings",
)

WORKBOOK_SIGNATURES = {
    "resolve_competitor_count": "(analysis: 'Mapping[str, Any]') -> 'int'",
    "sheet_offer": "(wb: 'Workbook', analysis: 'Mapping[str, Any]', tariffs: 'Mapping[str, Any]', settings: 'Mapping[str, Any]', conclusions_preview: 'Sequence[str]') -> 'Worksheet'",
    "sheet_analysis": "(wb: 'Workbook', analysis: 'Mapping[str, Any]') -> 'Worksheet'",
    "sheet_type_shares": "(wb: 'Workbook', analysis: 'Mapping[str, Any]', *, basis_key: 'str', sheet_name: 'str', heading: 'str') -> 'Worksheet'",
    "sheet_type_shares_showcase": "(wb: 'Workbook', analysis: 'Mapping[str, Any]') -> 'Worksheet'",
    "sheet_type_shares_tariff": "(wb: 'Workbook', analysis: 'Mapping[str, Any]') -> 'Worksheet'",
    "sheet_plan": "(wb: 'Workbook', plan: 'Mapping[str, Any]', tariffs: 'Mapping[str, Any]', settings: 'Mapping[str, Any]') -> 'Worksheet'",
    "sheet_strategy": "(wb: 'Workbook', analysis: 'Mapping[str, Any]', plan: 'Mapping[str, Any]') -> 'Worksheet'",
    "sheet_forecast": "(wb: 'Workbook', forecast: 'Mapping[str, Any]') -> 'Worksheet'",
    "sheet_forecast_links": "(wb: 'Workbook', forecast: 'Mapping[str, Any]', *, tariffs: 'Mapping[str, Any] | None' = None) -> 'Worksheet'",
    "build_conclusion_blocks": "(analysis: 'Mapping[str, Any]', tariffs: 'Mapping[str, Any]', forecast: 'Mapping[str, Any]', settings: 'Mapping[str, Any]', plan: 'Mapping[str, Any] | None' = None) -> 'dict[str, str]'",
    "sheet_conclusions": "(wb: 'Workbook', analysis: 'Mapping[str, Any]', tariffs: 'Mapping[str, Any]', forecast: 'Mapping[str, Any]', settings: 'Mapping[str, Any]', plan: 'Mapping[str, Any] | None' = None) -> 'tuple[Worksheet, dict[str, str]]'",
    "build_workbook": "(analysis: 'Mapping[str, Any]', tariffs: 'Mapping[str, Any]', forecast: 'Mapping[str, Any]', plan: 'Mapping[str, Any]', path: 'str | Path', settings: 'Mapping[str, Any] | None' = None) -> 'Path'",
    "build_workbook_with_diagnostics": "(analysis: 'Mapping[str, Any]', tariffs: 'Mapping[str, Any]', forecast: 'Mapping[str, Any]', plan: 'Mapping[str, Any]', path: 'str | Path', *, diagnostics: 'Sequence[Mapping[str, Any]]', settings: 'Mapping[str, Any] | None' = None, narrative_blocks: 'Mapping[str, str] | None' = None) -> 'Path'",
}


def test_report_facade_surface_is_frozen() -> None:
    assert tuple(report.__all__) == PUBLIC_NAMES


def test_workbook_wrappers_keep_signatures_and_identity() -> None:
    for name, expected_signature in WORKBOOK_SIGNATURES.items():
        implementation = getattr(workbook, name)
        assert str(inspect.signature(implementation)) == expected_signature
        assert implementation.__module__ == "linkscope.reporting.workbook"
        assert getattr(report, name) is implementation
