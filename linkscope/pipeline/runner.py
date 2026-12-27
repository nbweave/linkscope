# -*- coding: utf-8 -*-
"""Modules 1-7 lifecycle coordinator and historical integration surface.

Stage bodies remain in steps.py. Runner-side admission, successful execution,
failed-run cleanup and final publication have separate owners. Keep use-time
bindings here; do not import this module from pipeline/__init__.py or policy leaves.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor as _ThreadPoolExecutor
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from threading import Event as _Event
from typing import Any, Mapping, Sequence

from linkscope.modules.analysis import ZeroCompetitorMeanError
from linkscope.constants import MAX_COMPETITORS, MIN_COMPETITORS
from linkscope.modules.collect import CollectError
from linkscope.modules.forecast import (
    ForecastFailed,
    _document_scenario_order_diagnostics,
)
from linkscope.modules.report import ReportError
from linkscope.modules.tariffs import CurrencyMismatchError, TariffsInputError
from linkscope.pipeline.diagnostics import (
    FAILED_OPERATOR_MESSAGE,
    Diagnostic,
    DiagnosticCollector,
    FailureSituation,
    generation_passed,
)
from linkscope.pipeline.delivery import (
    DEFAULT_DELIVERY_LEVEL,
    ArtifactDisposition as ArtifactDisposition,
    classify_source_provenance,
    effective_delivery_level,
    evaluate_artifact_disposition,
    normalize_delivery_level,
)
from linkscope.pipeline.deadline import (
    DeadlineExceeded,
    RunDeadline,
    activate_run_deadline,
    current_deadline,
)
from linkscope.pipeline.concurrency import (
    concurrent_cancellation as _concurrent_cancellation,
    submit_with_context as _submit_with_context,
)
from linkscope.pipeline.io import (
    cleanup_tmp_files,
    is_valid_stage_json,
    load_json,
    write_json_atomic,
)
from linkscope.pipeline.logging import RunLog, new_run_id
from linkscope.pipeline.manifest import (
    ManifestMismatchError,
    build_run_manifest,
    ensure_run_manifest,
    normalize_competitors,
)
from linkscope.pipeline.outdir_lock import (
    OutdirBusyError as _OutdirBusyError,
    claim_outdir_writer as _claim_outdir_writer,
)
from linkscope.pipeline.page_session import PageCheckSession as _PageCheckSession
from linkscope.pipeline.report_binding import (
    ReportBindingError,
    abort_report_artifacts,
    capture_report_basis,
    is_valid_bound_report,
    prepare_report_resume,
    seal_pending_report_binding_checkpoint,
)
from linkscope.pipeline.settings import (
    PipelineSettings,
    parse_pipeline_settings,
)
from linkscope.pipeline.steps import (
    _can_start_page_checks_early,
    maybe_check_pages,
    run_analyze,
    run_classify,
    run_collect,
    run_forecast_stage,
    run_plan,
    run_report,
    run_tariffs,
)
from linkscope.pipeline.support import (
    abort_stage_file,
    as_mapping,
    competitor_count,
    empty_domain,
    ensure_code,
    ingest_diagnostics,
    looks_like_empty_url,
    looks_like_zero_mean,
)
from linkscope.pipeline.stages import (
    STAGE_ANALYZE,
    STAGE_CLASSIFY,
    STAGE_COLLECT,
    STAGE_DEPENDS as STAGE_DEPENDS,
    STAGE_FORECAST,
    STAGE_ORDER,
    STAGE_PLAN,
    STAGE_REPORT,
    STAGE_TARIFFS,
    PipelineError,
    normalize_stage,
    stage_path,
)
from linkscope.pipeline.status import DiagnosticCode, ResultStatus
from linkscope.pipeline.tariff_delivery import cached_tariffs_match_settings
from linkscope.sources.base import MissingApiKeyError
from linkscope.sources.fixture import RECORDED_FIXTURE_SOURCE_NAMES, FixtureSource
from linkscope.tariffs.assembly import VerticalRequiredError
from linkscope.tariffs.prices import PricesError

from linkscope.pipeline._admission import _AdmissionCalls, prepare_run as _prepare_run
from linkscope.pipeline._execution import _PipelineExecution, _StageCalls
from linkscope.pipeline._failures import _ExecutionFailures, _FailureCalls
from linkscope.pipeline._publication import _PublicationCalls, finish_run as _finish_run
from linkscope.pipeline._run_state import (
    _CompetitorBounds,
    _ReadyPipeline as _ReadyPipeline,
    _RunControls,
    _RunErrors,
    _RunJournal,
    _RunRejected,
    _RunRequest,
    _RunnerSettingsOverrides,
    _StageIncomplete as _StageIncomplete,
    _StageNames,
    _StageProgress,
)

# Where REQUIRED_RAISE_SITES codes are raised.
# FAILED - empty URL (runner admission) / zero mean (analyze, forecast, tariffs)
# REQUIRES_REVIEW - FORECAST_POTENTIAL_ONLY via map_status
# INSUFFICIENT_COMPETITORS - collect, analyze
# MISSING_DOMAIN_AGE - collect, analyze, forecast
# MISSING_INDEXED_PAGES - collect, analyze, forecast
# TARIFF_MIX_DEVIATES - compute_tariffs / assembly
# BUDGET_BELOW_MINIMUM - compute_tariffs
# HORIZON_UNREACHABLE - compute_tariffs
# ANCHOR_MIX_ADJUSTED - build_plan
# OTHER_SHARE_ABOVE_THRESHOLD - classify, analyze
# API_PARTIAL_DATA - collect, classify, plan
# FORECAST_POTENTIAL_ONLY - run_forecast
# OUTSIDE_CALIBRATION_RANGE - collect, analyze; N>6 only in reference mode

_SOURCE_FIXTURE = RECORDED_FIXTURE_SOURCE_NAMES
_SOURCE_MANUAL = frozenset({"manual", "manual_example"})
_SOURCE_AHREFS = frozenset({"ahrefs", "live"})


@dataclass
class PipelineResult:
    status: ResultStatus
    run_id: str
    diagnostics: tuple[Diagnostic, ...]
    failure: FailureSituation | None
    ran: tuple[str, ...]
    skipped: tuple[str, ...]
    paths: dict[str, Path]
    report_path: Path | None
    error: str | None
    log: RunLog
    generation_passed: bool
    operator_message: str | None = None
    documents: dict[str, Any] = field(default_factory=dict)
    delivery_level: str = DEFAULT_DELIVERY_LEVEL
    provisional_report_path: Path | None = None
    withheld_reasons: tuple[str, ...] = ()

    def codes(self) -> set[str]:
        return {item.code.value for item in self.diagnostics}


def resolve_source(
    source: Any | None,
    *,
    exact_nonspam_row_budget: int = 0,
    classification_profile: str | None = None,
) -> Any:
    """FixtureSource by default. AhrefsSource only on an explicit ahrefs string."""
    if source is None:
        return FixtureSource()
    if not isinstance(source, str):
        return source
    key = source.strip().lower()
    if key in _SOURCE_FIXTURE:
        return FixtureSource()
    if key in _SOURCE_MANUAL:
        return FixtureSource.from_manual_example()
    if key in _SOURCE_AHREFS:
        from linkscope.pipeline._session_runtime import active_session_source

        budget = max(0, int(exact_nonspam_row_budget or 0))
        session_source = active_session_source(
            exact_nonspam_row_budget=budget,
            classification_profile=classification_profile,
        )
        if session_source is not None:
            return session_source
        from linkscope.sources.ahrefs import AhrefsSource

        if classification_profile is not None:
            return AhrefsSource(exact_nonspam_row_budget=budget, classification_profile=classification_profile)
        if budget <= 0:
            return AhrefsSource()
        return AhrefsSource(exact_nonspam_row_budget=budget)
    raise PipelineError(
        f"unknown source {source!r}; expected fixture, manual or ahrefs"
    )


def run_pipeline(
    domain: str,
    competitors: Sequence[str] | None = None,
    settings: PipelineSettings | Mapping[str, Any] | None = None,
    *,
    outdir: str | Path,
    source: Any = None,
    force: bool = False,
    force_from: str | None = None,
    stop_after: str | None = None,
    run_id: str | None = None,
    page_checks: Sequence[Mapping[str, Any]] | None = None,
    page_checker: Any = None,
    page_transport: Any = None,
    geo: str | None = None,
    vertical: str | None = None,
    currency: str | None = None,
    client_budget: float | Decimal | None = None,
    horizon: int | None = None,
    monotonicity: bool | None = None,
    k: Decimal | float | str | None = None,
    gamma: float | None = None,
    taxonomy: str | None = None,
    g_basis: str | None = None,
    reference_mode: bool = False,
    delivery_level: str | None = None,
    country_code: str | None = None,
    region: str | None = None,
    language_code: str | None = None,
    priority_pages: Sequence[str] | None = None,
    anchor_wishes: Sequence[str] | None = None,
    excluded_link_types: Sequence[str] | None = None,
    backlink_sample_limit: int | None = None,
    top_pages_limit: int | None = None,
    organic_keywords_limit: int | None = None,
    exact_nonspam_row_budget: int | None = None,
    narrative_mode: str | None = None,
    narrative_handoff: str | Path | None = None,
    narrative_response: str | Path | None = None,
    rebuild_saved: bool = False,
    classification_mode: str | None = None,
    classification_handoff: str | Path | None = None,
    continue_classification: bool = False,
    tier_profile: Any = None,
) -> PipelineResult:
    """Run stages 1-7. Does not call sys.exit. Warnings do not stop the process."""
    overrides = _RunnerSettingsOverrides(
        page_checker=page_checker,
        page_transport=page_transport,
        geo=geo,
        vertical=vertical,
        currency=currency,
        client_budget=client_budget,
        horizon=horizon,
        monotonicity=monotonicity,
        k=k,
        gamma=gamma,
        taxonomy=taxonomy,
        g_basis=g_basis,
        country_code=country_code,
        region=region,
        language_code=language_code,
        priority_pages=priority_pages,
        anchor_wishes=anchor_wishes,
        excluded_link_types=excluded_link_types,
        backlink_sample_limit=backlink_sample_limit,
        top_pages_limit=top_pages_limit,
        organic_keywords_limit=organic_keywords_limit,
        exact_nonspam_row_budget=exact_nonspam_row_budget,
        narrative_mode=narrative_mode,
        narrative_handoff=None if narrative_handoff is None else str(narrative_handoff),
        narrative_response=(
            None if narrative_response is None else str(narrative_response)
        ),
        rebuild_saved=bool(rebuild_saved),
        classification_mode=classification_mode,
        classification_handoff=None if classification_handoff is None else str(classification_handoff),
        continue_classification=bool(continue_classification),
        tier_profile=tier_profile,
    )
    deadline = RunDeadline()
    with activate_run_deadline(deadline):
        return _run_pipeline_with_outdir_claim(
            domain,
            competitors,
            settings,
            outdir=outdir,
            source=source,
            force=force,
            force_from=force_from,
            stop_after=stop_after,
            run_id=run_id,
            page_checks=page_checks,
            reference_mode=reference_mode,
            delivery_level=delivery_level,
            overrides=overrides,
            _deadline=deadline,
        )


def _run_pipeline_with_outdir_claim(
    domain: str,
    competitors: Sequence[str] | None = None,
    settings: PipelineSettings | Mapping[str, Any] | None = None,
    *,
    outdir: str | Path,
    source: Any = None,
    force: bool = False,
    force_from: str | None = None,
    stop_after: str | None = None,
    run_id: str | None = None,
    page_checks: Sequence[Mapping[str, Any]] | None = None,
    reference_mode: bool = False,
    delivery_level: str | None = None,
    overrides: _RunnerSettingsOverrides,
    _deadline: RunDeadline,
) -> PipelineResult:
    """Resolve delivery intent, take the sole writer claim, then run 1-7."""
    # Delivery intent is resolved first: an unknown level must fail closed
    # before any output directory, source construction or source call, and
    # before the empty-domain early return, which has no cfg yet.
    requested_level = normalize_delivery_level(
        delivery_level
        if delivery_level is not None
        else _settings_delivery_level(settings)
    )
    source_provenance = classify_source_provenance(source)
    effective_pre_level = effective_delivery_level(
        requested_level, source_provenance
    )

    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    # The claim precedes cleanup_tmp_files and manifest planning because both
    # already act on the whole directory: cleanup deletes every *.tmp without
    # asking who is writing it, and the manifest decides resume from a state
    # another writer could still change. One writer at a time, or fail here.
    try:
        claim = _claim_outdir_writer(out)
    except _OutdirBusyError as exc:
        return _unclaimed_outdir_result(
            out=out,
            run_id=run_id,
            requested_level=requested_level,
            source_provenance=source_provenance,
            message=str(exc),
        )
    except OSError as exc:
        # A directory that cannot be locked at all - an unreadable marker
        # owned by another user, or a filesystem without advisory locking -
        # is not proof that nobody else is writing. Fail closed with a named
        # result rather than letting the error escape run_pipeline.
        return _unclaimed_outdir_result(
            out=out,
            run_id=run_id,
            requested_level=requested_level,
            source_provenance=source_provenance,
            message=(
                f"output directory writer claim failed: {exc}; the output "
                "directory must be on a filesystem that supports advisory "
                "locking, or a different output directory must be used"
            ),
        )
    with claim:
        return _run_pipeline(
            domain,
            competitors,
            settings,
            out=out,
            source=source,
            force=force,
            force_from=force_from,
            stop_after=stop_after,
            run_id=run_id,
            page_checks=page_checks,
            reference_mode=reference_mode,
            requested_level=requested_level,
            source_provenance=source_provenance,
            effective_pre_level=effective_pre_level,
            overrides=overrides,
            _deadline=_deadline,
            _writer_claim=claim,
        )


def _unclaimed_outdir_result(
    *,
    out: Path,
    run_id: str | None,
    requested_level: str,
    source_provenance: str,
    message: str,
) -> PipelineResult:
    """Fail an unclaimed writer without reading or writing the bundle.

    This is the one _finish call that must not publish run.json: the file
    belongs to whoever holds the claim, and overwriting it is exactly the
    damage the claim exists to prevent.
    """
    collector = DiagnosticCollector()
    collector.report_built = False
    return _finish(
        collector=collector,
        log=RunLog(run_id or new_run_id()),
        ran=(),
        skipped=(),
        paths={name: stage_path(out, name) for name in STAGE_ORDER},
        documents={},
        error=message,
        report_built=False,
        requested_level=requested_level,
        source_provenance=source_provenance,
        publish_summary=False,
    )


def _run_pipeline(
    domain: str,
    competitors: Sequence[str] | None = None,
    settings: PipelineSettings | Mapping[str, Any] | None = None,
    *,
    out: Path,
    source: Any = None,
    force: bool = False,
    force_from: str | None = None,
    stop_after: str | None = None,
    run_id: str | None = None,
    page_checks: Sequence[Mapping[str, Any]] | None = None,
    reference_mode: bool = False,
    requested_level: str,
    source_provenance: str,
    effective_pre_level: str,
    overrides: _RunnerSettingsOverrides,
    _deadline: RunDeadline,
    _writer_claim: Any = None,
) -> PipelineResult:
    """Admit, execute, close auxiliary work, then publish under the writer claim."""
    cleanup_tmp_files(out)
    log = RunLog(run_id or new_run_id())
    journal = _RunJournal(
        collector=DiagnosticCollector(
            monotonicity=True if overrides.monotonicity is None else bool(overrides.monotonicity)
        ),
        log=log,
        paths={name: stage_path(out, name) for name in STAGE_ORDER},
        requested_level=requested_level,
        source_provenance=source_provenance,
        writer_claim=_writer_claim,
        requested_run_id=run_id,
    )
    force_name = normalize_stage(force_from)
    stop_name = normalize_stage(stop_after)
    controls = _RunControls(
        force=force,
        force_from_idx=STAGE_ORDER.index(force_name) if force_name is not None else None,
        stop_idx=STAGE_ORDER.index(stop_name) if stop_name is not None else None,
        rebuild_saved=bool(overrides.rebuild_saved),
        continue_classification=bool(overrides.continue_classification),
    )
    request = _RunRequest(
        domain=domain, competitors=competitors, source=source,
        page_checks=page_checks, reference_mode=reference_mode,
    )

    def finish(error: str | None, *, report_built: bool = False) -> PipelineResult:
        # _finish is replaceable even after a phase or page worker was prepared.
        return _finish(**journal.publication_arguments(error, report_built=report_built))

    try:
        ready = _prepare_run(
            request, settings, overrides, controls, journal, _deadline,
            effective_pre_level, _admission_calls(),
        )
    except _RunRejected as exc:
        return finish(str(exc))
    progress = _StageProgress(values={
        name: as_mapping(journal.documents.get(name))
        for name in STAGE_ORDER
        if name != STAGE_REPORT
    })
    execution = _PipelineExecution(
        ready=ready, journal=journal, deadline=_deadline,
        progress=progress, calls=_stage_calls(),
    )
    failures = _ExecutionFailures(
        ready=ready, journal=journal, progress=progress, calls=_failure_calls(),
    )
    try:
        result, error = failures.execute(execution.run, finish)
        if result is not None:
            return result
    finally:
        progress.close_pages()
    if error is not None or journal.collector.failure is not None:
        failures.discard_incomplete()
    return finish(error, report_built=failures.report_built(error))


def _finish(
    *,
    collector: DiagnosticCollector,
    log: RunLog,
    ran: Sequence[str],
    skipped: Sequence[str],
    paths: Mapping[str, Path],
    documents: Mapping[str, Any],
    error: str | None,
    report_built: bool,
    requested_level: str = DEFAULT_DELIVERY_LEVEL,
    source_provenance: str = "fixture",
    publish_summary: bool = True,
) -> PipelineResult:
    # The defaults are fail-safe: demo intent over a fixture provenance is the
    # maximum-withholding combination, so a missed call site cannot leak a path.
    # Binding tests and lifecycle callers replace this exact historical seam.
    return _finish_run(
        collector=collector, log=log, ran=ran, skipped=skipped, paths=paths,
        documents=documents, error=error, report_built=report_built,
        requested_level=requested_level, source_provenance=source_provenance,
        publish_summary=publish_summary, calls=_publication_calls(),
    )


def _settings_delivery_level(
    settings: PipelineSettings | Mapping[str, Any] | None,
) -> Any:
    """Read the delivery level carried by the settings argument, if any."""
    if isinstance(settings, PipelineSettings):
        return settings.delivery_level
    if isinstance(settings, Mapping):
        return settings.get("delivery_level")
    return None


def _output_valid(
    path: Path, stage: str, cfg: PipelineSettings | None = None
) -> bool:
    if stage == STAGE_REPORT:
        return is_valid_bound_report(path)
    if stage == STAGE_TARIFFS and cfg is not None:
        return cached_tariffs_match_settings(path, cfg)
    if not is_valid_stage_json(path, stage):
        return False
    if stage == STAGE_CLASSIFY and cfg is not None and cfg.classification_mode == "host":
        from linkscope.pipeline.vendor_classification import cached_classification_valid

        return cached_classification_valid(path.parent, cfg=cfg)
    return True


def _report_required(n: int | None, stop_idx: int | None) -> bool:
    if stop_idx is not None and stop_idx < STAGE_ORDER.index(STAGE_REPORT):
        return False
    if n is None:
        return True
    return MIN_COMPETITORS <= n <= MAX_COMPETITORS


# These are invocation-time adapters, not captured imported implementations.
# In particular, a replacement made during collection must be visible to later
# stages, page workers and finalization. Keep each phase's capabilities explicit.
def _stage_names() -> _StageNames:
    return _StageNames(
        order=STAGE_ORDER, collect=STAGE_COLLECT, classify=STAGE_CLASSIFY,
        analyze=STAGE_ANALYZE, tariffs=STAGE_TARIFFS, forecast=STAGE_FORECAST,
        plan=STAGE_PLAN, report=STAGE_REPORT,
    )


def _competitor_bounds() -> _CompetitorBounds:
    return _CompetitorBounds(minimum=MIN_COMPETITORS, maximum=MAX_COMPETITORS)


def _run_errors() -> _RunErrors:
    return _RunErrors(
        pipeline=PipelineError, deadline=DeadlineExceeded, manifest=ManifestMismatchError,
        binding=ReportBindingError, collect=CollectError, zero_mean=ZeroCompetitorMeanError,
        forecast=ForecastFailed, tariff_input=(TariffsInputError, PricesError),
        tariff_form=(VerticalRequiredError, CurrencyMismatchError),
        report=(ReportError, ReportBindingError),
        source=(MissingApiKeyError, PipelineError, ReportBindingError),
    )


def _admission_calls() -> _AdmissionCalls:
    return _AdmissionCalls(
        stages=_stage_names, bounds=_competitor_bounds,
        codes=lambda: DiagnosticCode, situations=lambda: FailureSituation, errors=_run_errors,
        fixture_type=lambda: FixtureSource, live_sources=lambda: _SOURCE_AHREFS,
        parse_settings=lambda *args, **kwargs: parse_pipeline_settings(*args, **kwargs),
        normalize_competitors=lambda *args, **kwargs: normalize_competitors(*args, **kwargs),
        empty_domain=lambda *args, **kwargs: empty_domain(*args, **kwargs),
        ensure_code=lambda *args, **kwargs: ensure_code(*args, **kwargs),
        build_manifest=lambda *args, **kwargs: build_run_manifest(*args, **kwargs),
        ensure_manifest=lambda *args, **kwargs: ensure_run_manifest(*args, **kwargs),
        prepare_resume=lambda *args, **kwargs: prepare_report_resume(*args, **kwargs),
        resolve_source=lambda *args, **kwargs: resolve_source(*args, **kwargs),
        output_valid=lambda *args, **kwargs: _output_valid(*args, **kwargs),
        load_json=lambda *args, **kwargs: load_json(*args, **kwargs),
        ingest_diagnostics=lambda *args, **kwargs: ingest_diagnostics(*args, **kwargs),
        forecast_diagnostics=lambda *args, **kwargs: _document_scenario_order_diagnostics(
            *args, **kwargs
        ),
        abort_stage=lambda *args, **kwargs: abort_stage_file(*args, **kwargs),
        abort_report=lambda *args, **kwargs: abort_report_artifacts(*args, **kwargs),
        rejected=lambda: _RunRejected,
    )


def _stage_calls() -> _StageCalls:
    return _StageCalls(
        stages=_stage_names, bounds=_competitor_bounds,
        codes=lambda: DiagnosticCode, errors=_run_errors,
        as_mapping=lambda *args, **kwargs: as_mapping(*args, **kwargs),
        load_json=lambda *args, **kwargs: load_json(*args, **kwargs),
        ingest_diagnostics=lambda *args, **kwargs: ingest_diagnostics(*args, **kwargs),
        forecast_diagnostics=lambda *args, **kwargs: _document_scenario_order_diagnostics(
            *args, **kwargs
        ),
        output_valid=lambda *args, **kwargs: _output_valid(*args, **kwargs),
        competitor_count=lambda *args, **kwargs: competitor_count(*args, **kwargs),
        ensure_code=lambda *args, **kwargs: ensure_code(*args, **kwargs),
        report_required=lambda *args, **kwargs: _report_required(*args, **kwargs),
        can_start_pages=lambda *args, **kwargs: _can_start_page_checks_early(*args, **kwargs),
        page_session=_new_page_session,
        maybe_check_pages=lambda *args, **kwargs: maybe_check_pages(*args, **kwargs),
        collect=lambda *args, **kwargs: run_collect(*args, **kwargs),
        classify=lambda *args, **kwargs: run_classify(*args, **kwargs),
        analyze=lambda *args, **kwargs: run_analyze(*args, **kwargs),
        tariffs=lambda *args, **kwargs: run_tariffs(*args, **kwargs),
        forecast=lambda *args, **kwargs: run_forecast_stage(*args, **kwargs),
        plan=lambda *args, **kwargs: run_plan(*args, **kwargs),
        report=lambda *args, **kwargs: run_report(*args, **kwargs),
        capture_basis=lambda *args, **kwargs: capture_report_basis(*args, **kwargs),
        donor_session=_new_donor_session,
    )


def _failure_calls() -> _FailureCalls:
    return _FailureCalls(
        stages=_stage_names, bounds=_competitor_bounds,
        codes=lambda: DiagnosticCode, situations=lambda: FailureSituation, errors=_run_errors,
        output_valid=lambda *args, **kwargs: _output_valid(*args, **kwargs),
        abort_stage=lambda *args, **kwargs: abort_stage_file(*args, **kwargs),
        abort_report=lambda *args, **kwargs: abort_report_artifacts(*args, **kwargs),
        ensure_code=lambda *args, **kwargs: ensure_code(*args, **kwargs),
        competitor_count=lambda *args, **kwargs: competitor_count(*args, **kwargs),
        empty_domain=lambda *args, **kwargs: empty_domain(*args, **kwargs),
        looks_like_zero_mean=lambda *args, **kwargs: looks_like_zero_mean(*args, **kwargs),
        looks_like_empty_url=lambda *args, **kwargs: looks_like_empty_url(*args, **kwargs),
        report_required=lambda *args, **kwargs: _report_required(*args, **kwargs),
    )


def _new_page_session(*, deadline: RunDeadline) -> Any:
    return _PageCheckSession(
        deadline=deadline,
        executor_factory=lambda *args, **kwargs: _ThreadPoolExecutor(*args, **kwargs),
        event_factory=lambda *args, **kwargs: _Event(*args, **kwargs),
        cancellation_context=lambda *args, **kwargs: _concurrent_cancellation(*args, **kwargs),
        submit_with_context=lambda *args, **kwargs: _submit_with_context(*args, **kwargs),
        maybe_check_pages=lambda *args, **kwargs: maybe_check_pages(*args, **kwargs),
    )


def _donor_fetcher(limits: Any, *, should_stop: Any = None, deadline_remaining: Any = None) -> Any:
    from linkscope.pagereads.fetch import Fetcher

    return Fetcher(limits=limits, should_stop=should_stop, deadline_remaining=deadline_remaining)


def _donor_reader(*args: Any, **kwargs: Any) -> Any:
    from linkscope.pagereads import dom_reading

    return dom_reading.read_whole_document(*args, **kwargs)


def _new_donor_session(
    *, deadline: RunDeadline, cfg: PipelineSettings, subjects: Sequence[str],
) -> Any:
    """Look the session class up at use, so it can be replaced (contract 5.4)."""
    from linkscope.pipeline import donor_read_plan, donor_reads
    from linkscope.pipeline.donor_reads_record import reserve_seconds

    narrative = cfg.narrative_mode != "off" or bool(cfg.narrative_handoff)
    return donor_reads.DonorReadSession(
        donor_read_plan.POLICY,
        deadline=deadline,
        reserve_s=reserve_seconds(narrative=narrative),
        approved_subjects=list(subjects),
        fetcher_factory=_donor_fetcher,
        reader=_donor_reader,
        executor_factory=lambda workers: _ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="donor-read",
        ),
        clock=deadline.clock,
    )


def _publication_calls() -> _PublicationCalls:
    return _PublicationCalls(
        report_stage=lambda: STAGE_REPORT,
        current_deadline=lambda: current_deadline(),
        deadline_error=lambda: DeadlineExceeded,
        failed_status=lambda: ResultStatus.FAILED,
        failed_message=lambda: FAILED_OPERATOR_MESSAGE,
        load_json=lambda *args, **kwargs: load_json(*args, **kwargs),
        write_json=lambda *args, **kwargs: write_json_atomic(*args, **kwargs),
        abort_report=lambda *args, **kwargs: abort_report_artifacts(*args, **kwargs),
        valid_report=lambda *args, **kwargs: is_valid_bound_report(*args, **kwargs),
        seal_checkpoint=lambda *args, **kwargs: seal_pending_report_binding_checkpoint(
            *args, **kwargs
        ),
        disposition=lambda *args, **kwargs: evaluate_artifact_disposition(*args, **kwargs),
        generation_passed=lambda *args, **kwargs: generation_passed(*args, **kwargs),
        result=lambda *args, **kwargs: PipelineResult(*args, **kwargs),
    )
