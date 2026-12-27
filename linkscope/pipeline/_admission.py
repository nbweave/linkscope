# -*- coding: utf-8 -*-
"""Runner-side admission: validate intent, accept identity, plan, then admit work."""

from __future__ import annotations

import importlib.util
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from linkscope.pipeline._run_start import (
    RUN_START_NAME, RunStartError, read_run_start, require_run_start, write_run_start,
)
from linkscope.pipeline._session_runtime import active_session_clock
from linkscope.pipeline._run_state import (
    _CompetitorBounds,
    _ReadyPipeline,
    _RunControls,
    _RunErrors,
    _RunJournal,
    _RunRequest,
    _RunnerSettingsOverrides,
    _StageNames,
)
from linkscope.pipeline.deadline import RunDeadline
from linkscope.pipeline.io import write_json_atomic
from linkscope.pipeline.settings import PipelineSettings, normalize_classification_mode, normalize_narrative_mode
from linkscope.sources.fixture import names_recorded_fixture, recorded_client_refusal


@dataclass(frozen=True, kw_only=True)
class _AdmissionCalls:
    """Use-time seams supplied by the historical runner, never captured services."""

    stages: Callable[[], _StageNames]
    bounds: Callable[[], _CompetitorBounds]
    codes: Callable[[], Any]
    situations: Callable[[], Any]
    errors: Callable[[], _RunErrors]
    fixture_type: Callable[[], type]
    live_sources: Callable[[], frozenset[str]]
    parse_settings: Callable[..., PipelineSettings]
    normalize_competitors: Callable[..., Any]
    empty_domain: Callable[..., bool]
    ensure_code: Callable[..., Any]
    build_manifest: Callable[..., Any]
    ensure_manifest: Callable[..., Any]
    prepare_resume: Callable[..., bool]
    resolve_source: Callable[..., Any]
    output_valid: Callable[..., bool]
    load_json: Callable[..., Any]
    ingest_diagnostics: Callable[..., Any]
    forecast_diagnostics: Callable[..., Any]
    abort_stage: Callable[..., Any]
    abort_report: Callable[..., Any]
    rejected: Callable[[], type[BaseException]]


def _raise_rejected(
    calls: _AdmissionCalls, message: str, cause: BaseException | None = None
) -> None:
    """Raise the runner's current launch-rejection class, resolved at use."""
    exc = calls.rejected()(message)
    if cause is None:
        raise exc
    raise exc from cause


def _refuse_foreign_fixture_client(request: Any, calls: _AdmissionCalls) -> None:
    """A recorded-fixture run must not render another host's pages for this client.

    Decided by the source name, or by the default, before the manifest, clock or
    report binding is touched, on every route: fresh, resume, force-from,
    rebuild-saved and report-only continuation. An injected source object is the
    caller's choice and is not checked here.
    """
    if not names_recorded_fixture(request.source):
        return
    message = recorded_client_refusal(request.domain)
    if message:
        _raise_rejected(calls, message)


def _prepare_settings(
    settings: PipelineSettings | Mapping[str, Any] | None,
    overrides: _RunnerSettingsOverrides,
    parse_settings: Callable[..., PipelineSettings],
) -> PipelineSettings:
    """Parse base settings before applying the runner-only, raw overrides."""
    if isinstance(settings, PipelineSettings):
        from linkscope.pipeline._budget_host_admission import clear

        clear(settings)
    cfg = parse_settings(
        settings,
        geo=overrides.geo,
        vertical=overrides.vertical,
        currency=overrides.currency,
        client_budget=overrides.client_budget,
        horizon=overrides.horizon,
        monotonicity=overrides.monotonicity,
        k=overrides.k,
        gamma=overrides.gamma,
        country_code=overrides.country_code,
        region=overrides.region,
        language_code=overrides.language_code,
        priority_pages=overrides.priority_pages,
        anchor_wishes=overrides.anchor_wishes,
        excluded_link_types=overrides.excluded_link_types,
        backlink_sample_limit=overrides.backlink_sample_limit,
        top_pages_limit=overrides.top_pages_limit,
        organic_keywords_limit=overrides.organic_keywords_limit,
        exact_nonspam_row_budget=overrides.exact_nonspam_row_budget,
        tier_profile=overrides.tier_profile,
    )
    if overrides.taxonomy:
        cfg.taxonomy = overrides.taxonomy
    if overrides.g_basis:
        cfg.g_basis = overrides.g_basis
    if overrides.page_checker is not None:
        cfg.page_checker = overrides.page_checker
    if overrides.page_transport is not None:
        cfg.page_transport = overrides.page_transport
    if overrides.narrative_mode is not None:
        cfg.narrative_mode = normalize_narrative_mode(overrides.narrative_mode)
    else:
        cfg.narrative_mode = normalize_narrative_mode(
            getattr(cfg, "narrative_mode", None)
        )
    if overrides.narrative_handoff is not None:
        cfg.narrative_handoff = overrides.narrative_handoff
    if overrides.narrative_response is not None:
        cfg.narrative_response = overrides.narrative_response
    cfg.classification_mode = normalize_classification_mode(
        cfg.classification_mode if overrides.classification_mode is None else overrides.classification_mode
    )
    if overrides.classification_handoff is not None:
        cfg.classification_handoff = overrides.classification_handoff
    return cfg


def _country_required(request: _RunRequest, calls: _AdmissionCalls) -> bool:
    """Decide the country gate without constructing or calling a source."""
    if request.competitors is None:
        return True
    source = request.source
    if source is None or isinstance(source, calls.fixture_type()):
        return bool(getattr(source, "is_live", False))
    if isinstance(source, str):
        return source.strip().lower() in calls.live_sources()
    return True


def _explicit_depth_required(source: Any, calls: _AdmissionCalls) -> bool:
    """Identify potentially paid sources without constructing them."""
    if source is None:
        return False
    if isinstance(source, calls.fixture_type()):
        return bool(getattr(source, "is_live", False))
    if isinstance(source, str):
        return source.strip().lower() in calls.live_sources()
    return True


def _validate_source_scope(
    request: _RunRequest, cfg: PipelineSettings, calls: _AdmissionCalls
) -> None:
    if not cfg.country_code and _country_required(request, calls):
        _raise_rejected(
            calls,
            "country is required for live sources or automatic competitor selection",
        )
    if _explicit_depth_required(request.source, calls):
        missing = [
            name
            for name in (
                "backlink_sample_limit",
                "top_pages_limit",
                "organic_keywords_limit",
            )
            if getattr(cfg, name) is None
        ]
        if missing:
            _raise_rejected(
                calls,
                "explicit depth is required for live sources: " + ", ".join(missing),
            )


def _normalize_run_competitors(
    request: _RunRequest, journal: _RunJournal, calls: _AdmissionCalls
) -> _RunRequest:
    normalized = calls.normalize_competitors(request.domain, request.competitors)
    if normalized is None:
        return request
    n = len(normalized)
    if n < calls.bounds().minimum:
        calls.ensure_code(
            journal.collector,
            calls.codes().INSUFFICIENT_COMPETITORS,
            subject=request.domain,
            message=(
                f"N={n}; client output requires "
                f"{calls.bounds().minimum}..{calls.bounds().maximum}"
            ),
        )
        _raise_rejected(
            calls,
            f"competitors must contain {calls.bounds().minimum}.."
            f"{calls.bounds().maximum} unique domains; got {n}",
        )
    if n > calls.bounds().maximum and not request.reference_mode:
        calls.ensure_code(
            journal.collector,
            calls.codes().OUTSIDE_CALIBRATION_RANGE,
            subject=request.domain,
            message=f"N={n}; reference_mode is required above {calls.bounds().maximum}",
        )
        _raise_rejected(
            calls,
            f"N={n} exceeds the client-output maximum {calls.bounds().maximum}; "
            "use explicit reference_mode for analysis-only calibration",
        )
    return _RunRequest(
        domain=request.domain,
        competitors=normalized,
        source=request.source,
        page_checks=request.page_checks,
        reference_mode=request.reference_mode,
    )


def _module_findable(name: str) -> bool:
    """``sys.modules[name] = None`` reads as missing; nothing is imported here."""
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _donor_reads_source_refusal(request: _RunRequest, calls: _AdmissionCalls) -> str | None:
    """Contract 11.7: only a provably live source: a name in live_sources() or an instance of the live Ahrefs
    adapter class itself (whatever transport it was given). A flag such as is_live is never trusted, and neither is a
    subclass, a mock or a proxy that reports the adapter's class; nothing is built here."""
    source = request.source
    if source is None:
        return "donor reads need a live source; the default fixture source has no live donors"
    if isinstance(source, str):
        if source.strip().lower() not in calls.live_sources():
            return f"donor reads need a live source; {source!r} is not live"
        return None
    # An instance needs its class loaded: if the adapter module is not imported, this cannot be one.
    adapter = sys.modules.get("linkscope.sources.ahrefs")
    if adapter is None or type(source) is not adapter.AhrefsSource:  # exactly the adapter: no subclass, mock or proxy
        return f"donor reads need a live source; a {type(source).__name__} is not the live adapter"
    return None


def _parser_dependency_refusal() -> str | None:
    if not _module_findable("html5lib"):
        return "donor reads need html5lib; run uv sync --frozen --group content-evidence"
    try:
        from linkscope.pagereads.evidence import parser_backend_capability

        capability = parser_backend_capability()
    except Exception:
        return "donor reads need an available contained parser backend"
    if not isinstance(capability, dict) or capability.get("available") is not True:
        return "donor reads need an available contained parser backend"
    backend = capability.get("backend")
    if backend == "windows-job":
        return None
    if backend == "posix-resource" and _module_findable("resource"):
        return None
    return "donor reads need an available contained parser backend"


def _donor_reads_refusal(
    request: _RunRequest, cfg: PipelineSettings, controls: _RunControls, calls: _AdmissionCalls,
) -> str | None:
    from linkscope.pipeline.donor_read_plan import POLICY

    if cfg.donor_reads != POLICY["policy_id"]:
        return f"donor reads policy {cfg.donor_reads!r} is not this code's policy"
    refusal = _donor_reads_source_refusal(request, calls)
    if refusal is not None:
        return refusal
    if request.reference_mode:
        return "donor reads are not admitted in reference mode"
    parser_refusal = _parser_dependency_refusal()
    if parser_refusal is not None:
        return parser_refusal
    order = calls.stages().order
    report_idx = order.index(calls.stages().report)
    if controls.rebuild_saved and controls.force_from_idx != report_idx:
        return "donor reads cannot rebuild saved collect or classify output; only the report suffix continues"
    if controls.force_from_idx == order.index(calls.stages().classify):
        return "donor reads cannot reclassify without a fresh collect; force from collect instead"
    return None


def _verified_saved_host_suffix(cfg, controls, calls, outdir, planned=None) -> bool:
    """Retained DOM identity is historical data only after a complete host seal."""
    analyze_idx = calls.stages().order.index(calls.stages().analyze)
    if (outdir is None or cfg.classification_mode != "host" or not controls.rebuild_saved
            or controls.force or controls.continue_classification):
        return False
    if controls.force_from_idx is None or controls.force_from_idx < analyze_idx:
        return False
    if controls.stop_idx is not None and controls.stop_idx < controls.force_from_idx:
        return False
    if planned is not None:
        if planned[calls.stages().collect] or planned[calls.stages().classify]:
            return False
        if not any(planned[name] for name in calls.stages().order[analyze_idx:]):
            return False
    from linkscope.pipeline.vendor_classification import cached_classification_valid

    return cached_classification_valid(outdir, cfg=cfg)


def _admit_donor_reads(
    request: _RunRequest, cfg: PipelineSettings, controls: _RunControls, calls: _AdmissionCalls,
    *, outdir=None,
) -> None:
    """Contract 7.3: refuse before the manifest, any source, resolver or socket."""
    if cfg.donor_reads is None or controls.continue_classification:
        return
    if _verified_saved_host_suffix(cfg, controls, calls, outdir):
        return
    refusal = _donor_reads_refusal(request, cfg, controls, calls)
    if refusal is not None:
        _raise_rejected(calls, refusal)


def _refuse_donor_reads_resume(
    planned: Mapping[str, bool], cfg: PipelineSettings, controls: _RunControls, calls: _AdmissionCalls,
    *, outdir=None,
) -> None:
    """Contract 7.3 and 10: with reads on, every plan without a fresh collect is refused (fail closed), except the
    host report-only continuation (rebuild-saved from report with the narrative on), whose same invocation the
    narrative resume then verifies against the persisted run-start."""
    if cfg.donor_reads is None or planned[calls.stages().collect]:
        return
    report_idx = calls.stages().order.index(calls.stages().report)
    if controls.rebuild_saved and controls.force_from_idx == report_idx and cfg.narrative_mode != "off":
        return
    if controls.continue_classification:
        return
    if _verified_saved_host_suffix(cfg, controls, calls, outdir, planned):
        return
    _raise_rejected(
        calls,
        "donor reads cannot resume or rebuild without a fresh collect; their page reads are not kept",
    )


def _accept_manifest(
    request: _RunRequest,
    cfg: PipelineSettings,
    controls: _RunControls,
    journal: _RunJournal,
    effective_pre_level: str,
    calls: _AdmissionCalls,
) -> None:
    admitted: dict[str, Any] = {}
    if cfg.donor_reads is not None:
        from linkscope.pipeline.donor_read_plan import policy_sha256

        admitted["donor_reads_policy_sha256"] = policy_sha256()
    try:
        expected = calls.build_manifest(
            domain=request.domain,
            competitors=request.competitors,
            source=request.source,
            settings=cfg,
            page_checks=request.page_checks,
            reference_mode=request.reference_mode,
            run_id=journal.log.run_id,
            delivery_level=effective_pre_level,
            **admitted,
        )
    except calls.errors().pipeline as exc:
        # Effective settings can reject runner overrides during description.
        # Keep that refusal inside the public FAILED-result boundary.
        _raise_rejected(calls, str(exc), exc)
    try:
        calls.ensure_manifest(
            journal.paths[calls.stages().collect].parent, expected, force=bool(controls.force)
        )
    except calls.errors().manifest as exc:
        _raise_rejected(calls, str(exc), exc)
    if request.reference_mode:
        calls.abort_stage(journal.paths[calls.stages().plan])
        calls.abort_report(journal.paths[calls.stages().report])


def _load_cached_stage(
    journal: _RunJournal, name: str, calls: _AdmissionCalls
) -> None:
    """Ingest an accepted cache entry before putting it into the journal."""
    if name == calls.stages().report:
        loaded = {"path": str(journal.paths[name])}
    else:
        loaded = calls.load_json(journal.paths[name])
        calls.ingest_diagnostics(journal.collector, loaded.get("diagnostics"))
        if name == calls.stages().forecast:
            calls.ingest_diagnostics(
                journal.collector, calls.forecast_diagnostics(loaded)
            )
    journal.documents[name] = loaded


def _plan_resume(
    journal: _RunJournal,
    cfg: PipelineSettings,
    controls: _RunControls,
    deadline: RunDeadline,
    preserve_report_bundle: bool,
    calls: _AdmissionCalls,
) -> dict[str, bool]:
    """Validate the reusable prefix once; its first rewrite forces the suffix.

    STAGE_ORDER is topological (pinned by the lifecycle tests). Every earlier
    dependency is therefore already accepted or planned. Re-reading its file
    cannot change the old `valid or planned or skipped` dependency decision.
    This is invocation-local planning, not a cache of validation across writes.
    """
    planned = dict.fromkeys(calls.stages().order, False)
    must_rerun = False
    try:
        for index, name in enumerate(calls.stages().order):
            if controls.stop_idx is not None and index > controls.stop_idx:
                break
            deadline.check(f"{name}:before-resume-check")
            if (
                not controls.forced(index)
                and not must_rerun
                and calls.output_valid(journal.paths[name], name, cfg)
            ):
                journal.skipped.append(name)
                _load_cached_stage(journal, name, calls)
            else:
                planned[name] = True
                must_rerun = True
            deadline.check(f"{name}:after-resume-check")
    except calls.errors().deadline as exc:
        if any(planned.values()) and not preserve_report_bundle:
            calls.abort_report(journal.paths[calls.stages().report])
        _raise_rejected(calls, str(exc), exc)
    return planned


def _rebuild_saved_controls(
    controls: _RunControls,
    journal: _RunJournal,
    cfg: PipelineSettings,
    calls: _AdmissionCalls,
) -> _RunControls:
    """Default: fresh analyze..report. Explicit classify: reclassify saved raw."""
    if controls.force:
        _raise_rejected(
            calls,
            "rebuild-saved cannot recollect; omit --force and keep saved raw.json",
        )
    collect_name = calls.stages().collect
    classify_name = calls.stages().classify
    analyze_name = calls.stages().analyze
    collect_idx = calls.stages().order.index(collect_name)
    classify_idx = calls.stages().order.index(classify_name)
    analyze_idx = calls.stages().order.index(analyze_name)
    if controls.force_from_idx is not None and controls.force_from_idx <= collect_idx:
        _raise_rejected(
            calls,
            "rebuild-saved cannot start at collect; use classify or a later stage",
        )
    if not calls.output_valid(journal.paths[collect_name], collect_name, cfg):
        _raise_rejected(
            calls,
            "rebuild-saved requires a valid saved raw.json and matching identity",
        )
    if controls.force_from_idx is None:
        force_from_idx = analyze_idx
    else:
        force_from_idx = max(controls.force_from_idx, classify_idx)
    return _RunControls(
        force=False,
        force_from_idx=force_from_idx,
        stop_idx=controls.stop_idx,
        rebuild_saved=True,
    )


def _plan_requested_narrative(
    planned: dict[str, bool],
    journal: _RunJournal,
    cfg: PipelineSettings,
    controls: _RunControls,
    calls: _AdmissionCalls,
) -> dict[str, bool]:
    """A requested narrative must re-render the workbook; it is not a new stage."""
    if str(getattr(cfg, "narrative_mode", "off") or "off") == "off":
        return planned
    report = calls.stages().report
    report_idx = calls.stages().order.index(report)
    if controls.stop_idx is not None and controls.stop_idx < report_idx:
        return planned
    if planned[report]:
        return planned
    if report in journal.skipped:
        journal.skipped.remove(report)
        journal.documents.pop(report, None)
    planned[report] = True
    return planned


def _constrain_active_clock(deadline: RunDeadline, start: Mapping[str, Any], point: str) -> None:
    """Historical reads stay pure; admitting active work also checks real start."""
    if start["started_unix"] > time.time():
        raise RunStartError("invocation clock starts in the future")
    deadline.constrain_to_unix(start["deadline_unix"])
    deadline.check(point)
    # Record the admitted invocation, not a later phase's wall-clock start.
    # Monotonic/local operation allowances remain unchanged and unextended.
    deadline.started_unix = start["started_unix"]


def _prepare_run_clock(
    planned: Mapping[str, bool],
    journal: _RunJournal,
    cfg: PipelineSettings,
    controls: _RunControls,
    deadline: RunDeadline,
    calls: _AdmissionCalls,
) -> None:
    """Persist before work; a report-only narrative continuation cannot restart time."""
    report = calls.stages().report
    outdir = journal.paths[report].parent
    fresh = any(needed for name, needed in planned.items() if name != report)
    narrative = cfg.narrative_mode != "off"
    report_suffix = controls.force_from_idx == calls.stages().order.index(report)
    try:
        session_clock = active_session_clock()
        if session_clock is not None:
            existing = read_run_start(outdir)
            if existing is not None and existing != session_clock:
                raise RunStartError("output invocation clock differs from the active session")
            _constrain_active_clock(deadline, session_clock, "session:before-work")
        if controls.continue_classification:
            start = require_run_start(outdir)
            _constrain_active_clock(deadline, start, "classification:before-resume")
            return
        if fresh and narrative and controls.rebuild_saved and report_suffix:
            raise RunStartError(
                "report-only narrative resume requires reusable upstream stages; "
                "perform a fresh --rebuild-saved through plan and use a new handoff"
            )
        if fresh:
            if session_clock is None:
                write_run_start(outdir, deadline.started_unix)
            else:
                write_json_atomic(outdir / RUN_START_NAME, session_clock)
        elif narrative:
            start = require_run_start(outdir)
            _constrain_active_clock(deadline, start, "narrative:before-resume")
        # Ordinary deterministic cached/report-only runs do not inherit a
        # narrative expiry and do not silently refresh an active handoff.
    except (RunStartError, OSError, calls.errors().deadline) as exc:
        _raise_rejected(calls, str(exc), exc)


def _classification_continuation_controls(request, cfg, controls, journal, deadline, calls, vendor):
    if cfg.classification_mode != "host" or controls.force or controls.force_from_idx is not None or controls.rebuild_saved:
        raise vendor.VendorClassificationError("Classification continuation requires its original host prefix.")
    outdir = journal.paths[calls.stages().collect].parent
    handoff = cfg.classification_handoff or str(outdir / vendor.HANDOFF_NAME)
    validated = vendor.validate_continuation(handoff, outdir=outdir)
    raw = validated["basis"][3]
    subjects = [item["domain"] for item in vendor._context.subjects(raw)]
    if subjects != [request.domain, *(request.competitors or [])]:
        raise vendor.VendorClassificationError("Classification subject identity changed.")
    if journal.requested_run_id is not None and journal.requested_run_id != raw["run_id"]:
        raise vendor.VendorClassificationError("Classification collection identity changed.")
    journal.log.run_id = raw["run_id"]
    cfg.classification_handoff = handoff
    deadline.constrain_to_unix(validated["identity"]["deadline_unix"])
    deadline.check("classification:before-planning")
    next_stage = calls.stages().analyze if validated["already_applied"] else calls.stages().classify
    next_idx = calls.stages().order.index(next_stage)
    return _RunControls(force=False, force_from_idx=next_idx, stop_idx=controls.stop_idx,
                        continue_classification=True)


def _fresh_classification_controls(request, cfg, controls, calls, vendor, outdir, classify_idx, queue_exists):
    if (outdir / "vendor-classification.json").exists():
        if not vendor.cached_classification_valid(outdir, cfg=cfg):
            raise vendor.VendorClassificationError("Retained host classification is invalid.")
        return controls
    if (outdir / "classification-prefix.json").exists():
        raise vendor.VendorClassificationError("Use explicit continuation for the pending classification prefix.")
    if queue_exists:
        raise vendor.VendorClassificationError("A pending or failed host invocation cannot recollect or reset its clock.")
    if not isinstance(request.source, (str, type(None))):
        vendor.assert_source_profile(request.source)
    return controls.reference_only(classify_idx)


def _classification_controls(request, cfg, controls, journal, deadline, calls):
    outdir = journal.paths[calls.stages().collect].parent
    queue_exists = (outdir / ".classification-jobs" / "state.json").exists()
    if cfg.classification_mode == "off" and not controls.continue_classification:
        if queue_exists and not (outdir / "vendor-classification.json").exists():
            _raise_rejected(calls, "Pending host jobs cannot be repaired by switching classification off.")
        return controls
    from linkscope.pipeline import vendor_classification as vendor

    outdir = journal.paths[calls.stages().collect].parent
    classify_idx = calls.stages().order.index(calls.stages().classify)
    try:
        if controls.continue_classification:
            return _classification_continuation_controls(request, cfg, controls, journal, deadline, calls, vendor)
        if cfg.classification_mode != "host":
            return controls
        return _fresh_classification_controls(request, cfg, controls, calls, vendor, outdir, classify_idx, queue_exists)
    except (calls.errors().pipeline, ValueError, calls.errors().deadline) as exc:
        _raise_rejected(calls, "Vendor classification basis or response is unavailable, changed or invalid.", exc)


def _resolve_admitted_source(request, cfg, controls, planned, calls):
    if controls.rebuild_saved or controls.continue_classification or not planned[calls.stages().collect]:
        return None
    kwargs = {"exact_nonspam_row_budget": cfg.exact_nonspam_row_budget}
    if cfg.classification_mode == "host":
        kwargs["classification_profile"] = "vendor-context-v1"
    source = calls.resolve_source(request.source, **kwargs)
    if cfg.classification_mode == "host":
        from linkscope.pipeline.vendor_classification import assert_source_profile

        assert_source_profile(source)
    return source


def _admit_budget_host_report(cfg, controls, journal, calls) -> None:
    report_idx = calls.stages().order.index(calls.stages().report)
    if (cfg.client_budget is not None and cfg.tariff_targets is None and cfg.narrative_mode == "host"
            and controls.rebuild_saved and not controls.force and not controls.continue_classification
            and controls.force_from_idx == report_idx and controls.stop_idx in (None, report_idx)):
        from linkscope.pipeline._budget_host_continuation import admit

        admit(cfg, journal.paths[calls.stages().report].parent)


def prepare_run(
    request: _RunRequest,
    settings: PipelineSettings | Mapping[str, Any] | None,
    overrides: _RunnerSettingsOverrides,
    controls: _RunControls,
    journal: _RunJournal,
    deadline: RunDeadline,
    effective_pre_level: str,
    calls: _AdmissionCalls,
) -> _ReadyPipeline:
    """Validate intent, accept identity, plan reads, then admit source and rebind."""
    if calls.empty_domain(request.domain):
        journal.collector.fail(calls.situations().EMPTY_URL)
        _raise_rejected(calls, "не заполнен URL сайта, выводить не из чего")
    try:
        cfg = _prepare_settings(settings, overrides, calls.parse_settings)
    except calls.errors().pipeline as exc:
        journal.collector.report_built = False
        _raise_rejected(calls, str(exc), exc)
    journal.collector.monotonicity = bool(cfg.monotonicity)
    request = _normalize_run_competitors(request, journal, calls)
    if request.reference_mode:
        controls = controls.reference_only(
            calls.stages().order.index(calls.stages().forecast)
        )
    _admit_budget_host_report(cfg, controls, journal, calls)
    _validate_source_scope(request, cfg, calls)
    _refuse_foreign_fixture_client(request, calls)
    controls = _classification_controls(request, cfg, controls, journal, deadline, calls)
    if controls.rebuild_saved:
        controls = _rebuild_saved_controls(controls, journal, cfg, calls)
    _admit_donor_reads(request, cfg, controls, calls, outdir=journal.paths[calls.stages().collect].parent)
    _accept_manifest(request, cfg, controls, journal, effective_pre_level, calls)

    explicit_rebind = bool(controls.force or controls.force_from_idx is not None)
    preserve = True
    try:
        if not explicit_rebind:
            preserve = calls.prepare_resume(
                journal.paths[calls.stages().report], allow_rebind=False
            )
    except calls.errors().binding as exc:
        journal.collector.report_built = False
        _raise_rejected(calls, str(exc), exc)
    planned = _plan_resume(journal, cfg, controls, deadline, preserve, calls)
    if controls.rebuild_saved and planned[calls.stages().collect]:
        _raise_rejected(
            calls,
            "rebuild-saved refused to plan collect; saved raw.json is not reusable",
        )
    _refuse_donor_reads_resume(planned, cfg, controls, calls, outdir=journal.paths[calls.stages().collect].parent)
    planned = _plan_requested_narrative(planned, journal, cfg, controls, calls)
    _prepare_run_clock(planned, journal, cfg, controls, deadline, calls)
    try:
        source = _resolve_admitted_source(request, cfg, controls, planned, calls)
        # A failed source constructor must not unbind the preceding bundle.
        if explicit_rebind:
            preserve = calls.prepare_resume(
                journal.paths[calls.stages().report], allow_rebind=True
            )
    except calls.errors().source as exc:
        journal.collector.report_built = False
        _raise_rejected(calls, str(exc), exc)
    return _ReadyPipeline(
        cfg=cfg,
        request=request,
        source=source,
        controls=controls,
        planned=planned,
        preserve_report_bundle=preserve,
    )
