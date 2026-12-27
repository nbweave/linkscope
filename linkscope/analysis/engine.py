"""Analysis coordinator. Public imports remain in ``linkscope.modules.analysis``.

The call order below is the diagnostic and serialized-document contract."""

from __future__ import annotations

import statistics as statistics
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from linkscope.analysis.constants import (
    ANOMALY_FACTOR as ANOMALY_FACTOR,
    ANOMALY_LEVEL_KEYS as ANOMALY_LEVEL_KEYS,
    AVERAGED_SCHEMA as AVERAGED_SCHEMA,
    DEFAULT_DR_BUCKETS,
    FIXTURE_TYPE_KEYS as FIXTURE_TYPE_KEYS,
    GROWTH_SCHEMA as GROWTH_SCHEMA,
    OTHER_SHARE_THRESHOLD as OTHER_SHARE_THRESHOLD,
    SCHEMA_CATEGORIES as SCHEMA_CATEGORIES,
    SCHEMA_TO_FIXTURE as SCHEMA_TO_FIXTURE,
    SCHEMA_VERSION as SCHEMA_VERSION,
    THIRTEEN_FIXTURE as THIRTEEN_FIXTURE,
    _FIXTURE_CAT_TO_SCHEMA as _FIXTURE_CAT_TO_SCHEMA,
)
from linkscope.analysis.diagnostics import (
    _anomalous_diagnostics,
    _calibration_diagnostics,
    _diag as _diag,
    _empty_dr_diagnostics,
    _other_share_diagnostics,
    _shares_availability,
)
from linkscope.analysis.forecast_inputs import (
    _forecast_age_block as _forecast_age_block,
    _forecast_inputs,
    _forecast_link_mass_block as _forecast_link_mass_block,
    _forecast_pages_block as _forecast_pages_block,
    _partition_competitor_metric as _partition_competitor_metric,
)
from linkscope.analysis.metrics import (
    _analyze_subject as _analyze_subject,
    _average_metrics,
    _bucket_index as _bucket_index,
    _collect_subject_metrics,
    _dofollow_metric as _dofollow_metric,
    _dr_distribution,
    _dynamics_pair as _dynamics_pair,
    _fail_on_zero_mean,
    _flag_anomalous,
    _gap_metrics,
    _histogram as _histogram,
    _is_anomalous as _is_anomalous,
    _non_spam_growth_metric as _non_spam_growth_metric,
    _non_spam_rd_metric as _non_spam_rd_metric,
    _record_year_growth as _record_year_growth,
    _scalar as _scalar,
    _year_growth as _year_growth,
)
from linkscope.analysis.models import (
    AnalysisResult,
    NegativeGrowthMode,
    ZeroCompetitorMeanError as ZeroCompetitorMeanError,
    _metric_value as _metric_value,
    _mv as _mv,
    workbook_average as workbook_average,
)
from linkscope.analysis.serialization import (
    _build_analysis_fixture,
    _build_analysis_schema,
    _format_dofollow as _format_dofollow,
    _to_fixture_average_values as _to_fixture_average_values,
    _to_fixture_metrics as _to_fixture_metrics,
)
from linkscope.analysis.subjects import (
    _SubjectIn as _SubjectIn,
    _as_number as _as_number,
    _extract_subjects,
)
from linkscope.analysis.type_shares import (
    _algorithm_type_count_averages as _algorithm_type_count_averages,
    _average_category_shares as _average_category_shares,
    _classified_inputs,
    _coerce_type_counts as _coerce_type_counts,
    _donor_subject as _donor_subject,
    _fixture_shares as _fixture_shares,
    _fixture_type_count as _fixture_type_count,
    _non_spam_from_type_counts as _non_spam_from_type_counts,
    _other_share_of as _other_share_of,
    _schema_shares as _schema_shares,
    _subject_type_counts as _subject_type_counts,
    _to_fixture_type_counts as _to_fixture_type_counts,
    _type_shares,
)
from linkscope.constants import (
    MAX_COMPETITORS as MAX_COMPETITORS,
    MIN_COMPETITORS as MIN_COMPETITORS,
)
from linkscope.pipeline.status import DiagnosticCode as DiagnosticCode


def analyze(
    raw: Mapping[str, Any],
    classified: Mapping[str, Any] | None = None,
    *,
    include_negative_growth: bool = True,
    negative_growth: NegativeGrowthMode | str | None = None,
    run_id: str | None = None,
    produced_at: str | None = None,
    dr_buckets: Sequence[tuple[float, float]] | None = None,
    link_mass_basis: str = "referring_domains",
    type_counts: Mapping[str, Mapping[str, float | int]] | None = None,
) -> AnalysisResult:
    """Compute the 13 metrics, averages, gap, shares, DR, and forecast inputs."""

    mode = _resolve_negative_mode(include_negative_growth, negative_growth)
    classified = classified or {}
    buckets = tuple(dr_buckets) if dr_buckets is not None else DEFAULT_DR_BUCKETS
    if link_mass_basis not in {
        "referring_domains",
        "referring_domains_non_spam",
    }:
        raise ValueError(f"unknown link_mass_basis: {link_mass_basis}")

    client_in, competitor_ins = _extract_subjects(raw)
    n = len(competitor_ins)
    diagnostics = _calibration_diagnostics(client_in, n)
    type_count_map, donors_now = _classified_inputs(classified, type_counts)
    subjects = [client_in, *competitor_ins]
    per_domain, given_not_computed, methods, type_rows = _collect_subject_metrics(
        subjects,
        donors_now=donors_now,
        type_count_map=type_count_map,
    )
    share_diags, shares_note = _shares_availability(donors_now, type_count_map)
    diagnostics.extend(share_diags)
    diagnostics.extend(_other_share_diagnostics(subjects, type_rows))

    averages = _average_metrics(
        [per_domain[c.domain] for c in competitor_ins],
        mode=mode,
    )
    _fail_on_zero_mean(averages)

    client_metrics = per_domain[client_in.domain]
    gaps = _gap_metrics(averages, client_metrics)
    anomalous_subjects, anomalous_detail = _flag_anomalous(competitor_ins, per_domain)
    diagnostics.extend(_anomalous_diagnostics(anomalous_subjects, anomalous_detail))

    type_shares_schema, type_shares_fixture = _type_shares(
        client_in.domain,
        [c.domain for c in competitor_ins],
        type_rows,
        donors_now,
        empty=shares_note is not None,
    )
    dr_schema, dr_fixture = _dr_distribution(client_in, competitor_ins, buckets)
    diagnostics.extend(_empty_dr_diagnostics(dr_schema))

    forecast_schema, forecast_fixture, forecast_diags = _forecast_inputs(
        client_in,
        competitor_ins,
        per_domain,
        averages,
        basis=link_mass_basis,
    )
    diagnostics.extend(forecast_diags)

    produced = produced_at or datetime.now(timezone.utc).isoformat()
    rid = run_id or raw.get("run_id") or "unspecified"
    schema_doc = _build_analysis_schema(
        rid=rid,
        produced=produced,
        diagnostics=diagnostics,
        n=n,
        client_in=client_in,
        competitor_ins=competitor_ins,
        client_metrics=client_metrics,
        per_domain=per_domain,
        anomalous_subjects=anomalous_subjects,
        averages=averages,
        gaps=gaps,
        type_shares_schema=type_shares_schema,
        dr_schema=dr_schema,
        forecast_schema=forecast_schema,
    )
    fixture_doc = _build_analysis_fixture(
        client_in=client_in,
        competitor_ins=competitor_ins,
        n=n,
        per_domain=per_domain,
        methods=methods,
        mode=mode,
        averages=averages,
        gaps=gaps,
        type_rows=type_rows,
        type_shares_fixture=type_shares_fixture,
        dr_fixture=dr_fixture,
        forecast_fixture=forecast_fixture,
        given_not_computed=given_not_computed,
        shares_note=shares_note,
    )
    return AnalysisResult(
        schema=schema_doc,
        fixture=fixture_doc,
        diagnostics=diagnostics,
        given_not_computed=given_not_computed,
        methods=methods,
    )


def _resolve_negative_mode(
    include_negative_growth: bool,
    negative_growth: NegativeGrowthMode | str | None,
) -> NegativeGrowthMode:
    if negative_growth is None:
        return (
            NegativeGrowthMode.INCLUDE_ALL
            if include_negative_growth
            else NegativeGrowthMode.EXCLUDE_NEGATIVE
        )
    if isinstance(negative_growth, NegativeGrowthMode):
        return negative_growth
    try:
        return NegativeGrowthMode(negative_growth)
    except ValueError as exc:
        raise ValueError(f"unknown negative_growth mode: {negative_growth}") from exc
