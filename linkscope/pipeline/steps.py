# -*- coding: utf-8 -*-
"""One function per pipeline stage. The runner only sequences them.

Each function writes its outdir file or deletes it on failure.
"""

from __future__ import annotations

import hashlib
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from linkscope.modules.analysis import AnalysisResult, analyze
from linkscope.modules.classify import classify
from linkscope.modules.collect import CollectResult, collect
from linkscope.modules.forecast import ForecastResult, run_forecast
from linkscope.modules.plan import article_query_available, build_plan
from linkscope.modules.report import SHEET_NAMES, build_workbook_with_diagnostics
from linkscope.modules.tariffs import TariffsInputError, compute_tariffs
from linkscope.pipeline.diagnostics import DiagnosticCollector, FailureSituation
from linkscope.pipeline import _collection_evidence
from linkscope.pipeline.concurrency import ConcurrentWorkCancelled as _ConcurrentWorkCancelled
from linkscope.pipeline.deadline import DeadlineExceeded as _DeadlineExceeded
from linkscope.pipeline.deadline import current_deadline
from linkscope.pipeline.io import load_json, write_json_atomic
from linkscope.pipeline.logging import RunLog
from linkscope.pipeline.report_binding import (
    NARRATIVE_DOCUMENT_NAME,
    ReportBindingBasis,
    abort_report_artifacts,
    publish_report_binding,
)
from linkscope.pipeline.settings import PipelineSettings
from linkscope.pipeline.stages import (
    STAGE_ANALYZE,
    STAGE_CLASSIFY,
    STAGE_COLLECT,
    STAGE_FORECAST,
    STAGE_PLAN,
    STAGE_REPORT,
    STAGE_TARIFFS,
    STAGE_TO_MODULE,
)
from linkscope.pipeline.status import DiagnosticCode, ResultStatus
from linkscope.pipeline.support import (
    competitor_count,
    empty_domain,
    ensure_code,
    ingest_diagnostics,
    looks_like_zero_mean,
)


_CALL_LOG_META = frozenset(
    {"call", "endpoint", "status_code", "retries", "units", "error", "kind"}
)


def _preflight_effective(item: Mapping[str, Any]) -> Any:
    if "effective" in item:
        return item["effective"]
    if "effective_remaining" in item:
        return item["effective_remaining"]
    return item.get("remaining_after_dept")


def _record_preflight(log: RunLog, call_log: Sequence[Mapping[str, Any]]) -> None:
    item = next((row for row in call_log if row.get("kind") == "preflight"), None)
    if item is None:
        return
    needed = item.get("needed")
    if needed is None:
        needed = item.get("estimated_needed_units")
    record = log.record_preflight(
        allowed=bool(item.get("allowed")),
        reason=str(item.get("reason") or "ok"),
        observed_workspace_remaining=item.get("observed_workspace_remaining"),
        observed_api_key_remaining=item.get("observed_api_key_remaining"),
        operator_ceiling=item.get("operator_ceiling"),
        measured=item.get("measured"),
        effective_remaining=_preflight_effective(item),
        estimated_needed_units=needed,
        dept_daily_use=item.get("dept_daily_use"),
        gate_message=item.get("message", item.get("gate_message")),
        unknown=item.get("unknown"),
        skipped=item.get("skipped"),
    )
    from linkscope.sources._safe_diagnostics import balance_diagnostic

    diagnostic = balance_diagnostic(item.get("measurement_diagnostic"))
    if diagnostic is not None:
        record["measurement_diagnostic"] = diagnostic


def _ledger_suffix(source: Any, cursor: int) -> list[Any]:
    ledger = getattr(source, "ledger", None)
    return list(ledger[cursor:]) if isinstance(ledger, list) else list(ledger or ())


def _record_telemetry(log: RunLog, telemetry: Sequence[Any]) -> None:
    for entry in telemetry:
        row = entry.to_dict() if hasattr(entry, "to_dict") else dict(entry)
        headers = row.get("headers") if isinstance(row.get("headers"), Mapping) else None
        log.record_external_call(
            str(row.get("endpoint") or "source"),
            units=int(row.get("measured_units") or 0),
            headers=headers,
            params={
                key: value
                for key, value in row.items()
                if key not in {"endpoint", "units", "headers"}
            },
        )


def _record_call_log(
    log: RunLog,
    call_log: Sequence[Mapping[str, Any]],
    *,
    telemetry_present: bool,
) -> None:
    for item in call_log:
        if item.get("kind") == "preflight":
            continue
        status = item.get("status_code")
        if telemetry_present and (status is None or int(status) < 400):
            continue
        log.record_external_call(
            str(item.get("call") or item.get("endpoint") or "source"),
            status_code=status,
            retries=int(item.get("retries") or 0),
            units=0 if telemetry_present else int(item.get("units") or 0),
            params={key: value for key, value in item.items() if key not in _CALL_LOG_META},
            error=item.get("error"),
        )


def run_collect(
    *,
    domain: str,
    competitors: Sequence[str] | None,
    cfg: PipelineSettings,
    source: Any,
    dest: Path,
    run_id: str,
    log: RunLog,
    collector: DiagnosticCollector,
) -> tuple[dict[str, Any] | None, str | None]:
    dest.unlink(missing_ok=True)
    exact_before = _collection_evidence.begin(dest, source)
    ledger_before = getattr(source, "ledger", None)
    ledger_cursor = len(ledger_before) if isinstance(ledger_before, list) else 0
    with log.track_module(STAGE_TO_MODULE[STAGE_COLLECT]) as scope:
        telemetry: list[Any] = []
        result: CollectResult | None = None
        try:
            result = collect(
                domain,
                competitors,
                cfg.collect_mapping(),
                source=source,
                out_path=dest,
                run_id=run_id,
            )
        finally:
            if result is not None:
                _record_preflight(log, result.call_log)

            # Collection can reject a deadline after one or more successful
            # provider responses. Persist the immutable ledger suffix even
            # when collect() raises, otherwise the run log understates actual
            # usage precisely on failed runs.
            telemetry = _ledger_suffix(source, ledger_cursor)
            try:
                _record_telemetry(log, telemetry)
            finally:
                _collection_evidence.persist(
                    dest=dest, run_id=run_id, domain=domain, competitors=competitors,
                    source=source, before=exact_before, telemetry=telemetry, result=result,
                )
        assert result is not None
        _record_call_log(log, result.call_log, telemetry_present=bool(telemetry))
        scope.objects_processed = 1 + len((result.document or {}).get("competitors") or [])
        ingest_diagnostics(collector, result.diagnostics)
        if not result.ok or result.document is None:
            dest.unlink(missing_ok=True)
            kind = result.failure
            if kind == "empty_url" or empty_domain(domain):
                collector.fail(FailureSituation.EMPTY_URL)
            elif kind == "preflight":
                collector.fail(FailureSituation.AHREFS_BUDGET_EXHAUSTED)
            else:
                collector.report_built = False
            return None, result.error
        if not dest.exists():
            write_json_atomic(dest, result.document)
        return result.document, None


def _raw_target_market(raw: Mapping[str, Any]) -> str | None:
    """The project market recorded in the collection settings, or None."""
    settings = raw.get("settings") if isinstance(raw, Mapping) else None
    geography = settings.get("geography") if isinstance(settings, Mapping) else None
    code = geography.get("country_code") if isinstance(geography, Mapping) else None
    return str(code) if code else None


def run_classify(
    *,
    raw: Mapping[str, Any],
    cfg: PipelineSettings,
    dest: Path,
    run_id: str,
    log: RunLog,
    collector: DiagnosticCollector,
    admitted_page_evidence: Mapping[tuple[str, str], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    # Opt-in page evidence (classify-page-evidence v1): only the run's admitted whole-document donor reads pass a
    # mapping; without one, classify runs exactly as before.
    dest.unlink(missing_ok=True)
    with log.track_module(STAGE_TO_MODULE[STAGE_CLASSIFY]) as scope:
        try:
            options: dict[str, Any] = {}
            if admitted_page_evidence is not None:
                options["page_evidence"] = admitted_page_evidence
            document = classify(
                raw,
                taxonomy=cfg.taxonomy,
                run_id=run_id,
                project_target_market=_raw_target_market(raw),
                **options,
            )
            scope.objects_processed = len(document.get("donors") or [])
            ingest_diagnostics(collector, document.get("diagnostics"))
            write_json_atomic(dest, document)
            return document
        except Exception:
            dest.unlink(missing_ok=True)
            raise


def run_analyze(
    *,
    raw: Mapping[str, Any],
    classified: Mapping[str, Any],
    dest: Path,
    run_id: str,
    log: RunLog,
    collector: DiagnosticCollector,
) -> dict[str, Any]:
    dest.unlink(missing_ok=True)
    with log.track_module(STAGE_TO_MODULE[STAGE_ANALYZE]) as scope:
        try:
            result: AnalysisResult = analyze(raw, classified, run_id=run_id)
            document = result.to_schema()
            n = competitor_count(raw)
            scope.objects_processed = 1 + (0 if n is None else n)
            ingest_diagnostics(collector, result.diagnostics)
            write_json_atomic(dest, document)
            return document
        except Exception:
            dest.unlink(missing_ok=True)
            raise


def run_tariffs(
    *,
    analysis: Mapping[str, Any],
    cfg: PipelineSettings,
    dest: Path,
    run_id: str,
    log: RunLog,
    collector: DiagnosticCollector,
    raw: Mapping[str, Any] | None = None,
    page_checks: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Tariffs for the run; raw decides whether articles can be purchased.

    The pipeline passes raw.json and only request-supplied page checks: live
    page checks still run after tariffs, so the plan re-checks the same
    predicate on its final pages and refuses a disagreeing basis. raw=None
    keeps the historical article behavior for direct callers.
    """
    dest.unlink(missing_ok=True)
    mapping = cfg.tariff_mapping()
    with log.track_module(STAGE_TO_MODULE[STAGE_TARIFFS]) as scope:
        try:
            try:
                _require_explicit_g_fallback(analysis, mapping)
            except TariffsInputError as exc:
                if exc.code == DiagnosticCode.API_PARTIAL_DATA.value:
                    collector.raise_code(
                        DiagnosticCode.API_PARTIAL_DATA,
                        message=str(exc),
                    )
                raise
            available = raw is None or article_query_available(
                raw, cfg.collect_mapping(), page_checks
            )
            result = compute_tariffs(
                analysis, mapping, run_id=run_id, article_query_available=available
            )
            scope.objects_processed = 4
            ingest_diagnostics(collector, result.diagnostics)
            write_json_atomic(dest, result.document)
            return result.document
        except Exception:
            dest.unlink(missing_ok=True)
            raise


def _require_explicit_g_fallback(
    analysis: Mapping[str, Any], mapping: Mapping[str, Any]
) -> None:
    """Never silently replace a missing non-spam G with all donors."""
    requested = str(mapping.get("g_basis") or "auto").strip().lower()
    if requested in {"referring_domains", "all"}:
        raise TariffsInputError(
            "G must use non-spam referring domains"
        )
    client = analysis.get("client")
    competitors = analysis.get("competitors")
    if isinstance(client, Mapping):
        client_metrics = client.get("metrics")
        competitor_rows = competitors if isinstance(competitors, list) else []
        client_has = _available_metric(client_metrics, "referring_domains_non_spam")
        competitor_has = bool(competitor_rows) and all(
            isinstance(row, Mapping)
            and _available_metric(row.get("metrics"), "referring_domains_non_spam")
            for row in competitor_rows
        )
    else:
        metrics = analysis.get("metrics")
        by_domain = metrics if isinstance(metrics, Mapping) else {}
        client_has = _available_metric(
            by_domain.get(str(client)), "referring_domains_non_spam"
        )
        competitor_domains = competitors if isinstance(competitors, list) else []
        competitor_has = bool(competitor_domains) and all(
            _available_metric(by_domain.get(str(domain)), "referring_domains_non_spam")
            for domain in competitor_domains
        )
    if client_has and competitor_has:
        return
    raise TariffsInputError(
        "non-spam G is unavailable; policy forbids "
        "all referring domains fallback",
        code=DiagnosticCode.API_PARTIAL_DATA.value,
    )


def _available_metric(metrics: Any, key: str) -> bool:
    if not isinstance(metrics, Mapping):
        return False
    cell = metrics.get(key)
    if isinstance(cell, Mapping):
        return bool(cell.get("available")) and cell.get("value") is not None
    return cell is not None


def run_forecast_stage(
    *,
    analysis: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    cfg: PipelineSettings,
    dest: Path,
    run_id: str,
    log: RunLog,
    collector: DiagnosticCollector,
) -> dict[str, Any] | None:
    dest.unlink(missing_ok=True)
    with log.track_module(STAGE_TO_MODULE[STAGE_FORECAST]) as scope:
        result: ForecastResult = run_forecast(
            analysis,
            tariffs,
            cfg.forecast_settings(run_id),
        )
        scope.objects_processed = 4
        ingest_diagnostics(collector, result.diagnostics)
        if result.status is ResultStatus.FAILED or result.document is None:
            dest.unlink(missing_ok=True)
            if result.error and looks_like_zero_mean(result.error):
                collector.fail(FailureSituation.ZERO_COMPETITOR_MEAN)
            else:
                collector.report_built = False
            return None
        write_json_atomic(dest, result.document)
        return result.document


def _failed_check_row(url: str) -> dict[str, Any]:
    """Configured HTTP failure in the existing exclude shape.

    408 is an internal sentinel for "no usable response", not a code
    received from the site. Failed pages are dropped before plan.json
    is stamped, so the sentinel does not become a fabricated provider
    field on the client artifact. Do not set indexable=False: that
    would invent a noindex result for a page that was never parsed.
    """
    return {
        "url": url,
        "response_code": 408,
        "indexable": None,
        "has_redirect": None,
        "checked_at": None,
        "redirect_target": None,
    }


def _canonical_page_url(url: str) -> str:
    from linkscope.modules.plan import _norm_url

    text = str(url).strip()
    return _norm_url(text) or text


def _check_row_passes(row: Mapping[str, Any]) -> bool:
    code = row.get("response_code")
    if type(code) is not int or code != 200:
        return False
    if row.get("indexable") is not True:
        return False
    if row.get("has_redirect") is not False:
        return False
    return True


def _check_items(produced: Any) -> Any | None:
    """Normalize a checker return into an iterable of row mappings."""
    if isinstance(produced, (str, bytes)):
        return None
    if isinstance(produced, Mapping):
        if produced.get("url"):
            return (produced,)
        return None
    return produced


def _reconcile_page_checks(
    urls: Sequence[str],
    rows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """One outcome per canonical candidate. Keep an observed success."""
    by_key: dict[str, dict[str, Any]] = {}
    for raw_row in rows:
        url = str(raw_row.get("url") or "").strip()
        if not url:
            continue
        key = _canonical_page_url(url)
        if not key:
            continue
        row = dict(raw_row)
        existing = by_key.get(key)
        if existing is None or (
            _check_row_passes(row) and not _check_row_passes(existing)
        ):
            by_key[key] = row
    out: list[dict[str, Any]] = []
    for url in urls:
        key = _canonical_page_url(url)
        found = by_key.get(key)
        if found is None or not _check_row_passes(found):
            out.append(_failed_check_row(url))
            continue
        row = dict(found)
        row["url"] = url
        out.append(row)
    return out


def _observed_page_check_rows(produced: Any) -> list[dict[str, Any]]:
    """Keep the observed prefix when a returned, possibly lazy result fails.

    Invocation cancellation/deadlines belong to maybe_check_pages. Consumption
    retains the historical prefix-on-error policy, including iterator errors.
    """
    rows: list[dict[str, Any]] = []
    try:
        items = _check_items(produced)
        if items is None:
            return rows
        for item in items:
            if not isinstance(item, Mapping) or not item.get("url"):
                continue
            rows.append(dict(item))
    except Exception:
        return rows
    return rows


def maybe_check_pages(
    raw: Mapping[str, Any],
    cfg: PipelineSettings,
    tariffs: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]] | None:
    """None when no checker/transport: build_plan keeps check_status=not_checked.

    A configured checker must reconcile every canonical candidate. Missing
    results are check failures, not the no-checker path. Equivalent URL
    spellings keep an observed success. Candidate discovery uses the same
    merged settings as build_plan.
    """
    try:
        from linkscope.modules.pagecheck import (
            PageChecker,
            candidate_page_urls,
            resolve_page_checker,
        )
        from linkscope.modules.plan import _merge_settings
    except ImportError:
        return None
    checker = resolve_page_checker(cfg.page_checker, cfg.page_transport)
    if checker is None:
        return None
    if (
        isinstance(checker, PageChecker)
        and checker.transport is None
        and type(checker).check_pages is PageChecker.check_pages
    ):
        return None
    urls = candidate_page_urls(
        raw, _merge_settings(raw, tariffs or {}, cfg.collect_mapping())
    )
    try:
        produced = checker.check_pages(urls)
    except (_ConcurrentWorkCancelled, _DeadlineExceeded):
        raise
    except Exception:
        produced = None
    # A configured checker with no usable output still excludes every missing
    # candidate. Only admission above can choose the no-checker/demo path.
    return _reconcile_page_checks(urls, _observed_page_check_rows(produced))


def _can_start_page_checks_early(cfg: PipelineSettings) -> bool:
    """Only bounded, explicitly concurrent transports may leave the main path."""
    try:
        from linkscope.modules.pagecheck import PageChecker, resolve_page_checker
    except ImportError:
        return False
    checker = resolve_page_checker(cfg.page_checker, cfg.page_transport)
    if not isinstance(checker, PageChecker) or checker.transport is None:
        return False
    return bool(
        getattr(checker.transport, "supports_concurrent_fetches", False)
    )


def run_plan(
    *,
    raw: Mapping[str, Any],
    analysis: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    cfg: PipelineSettings,
    page_checks: Sequence[Mapping[str, Any]] | None,
    dest: Path,
    run_id: str,
    log: RunLog,
    collector: DiagnosticCollector,
) -> dict[str, Any]:
    dest.unlink(missing_ok=True)
    with log.track_module(STAGE_TO_MODULE[STAGE_PLAN]) as scope:
        try:
            document = build_plan(
                raw,
                tariffs,
                analysis,
                cfg.collect_mapping(),
                page_checks=page_checks,
                run_id=run_id,
            )
            first = document.get("first_month") or {}
            scope.objects_processed = sum(
                len((block or {}).get("rows") or [])
                for block in first.values()
                if isinstance(block, Mapping)
            )
            ingest_diagnostics(collector, document.get("diagnostics"))
            write_json_atomic(dest, document)
            return document
        except Exception:
            dest.unlink(missing_ok=True)
            raise


def _run_started_unix() -> float | None:
    """Wall-clock start of this run, so the narrative shares one 300s budget."""
    active = current_deadline()
    if active is None:
        return None
    run = active.run
    try:
        return time.time() - max(0.0, run.clock() - run.started_at)
    except (TypeError, ValueError):  # pragma: no cover - defensive
        return None


def _handoff_identity_run_id(handoff: Path, fallback: str) -> str:
    """Continue an existing handoff under its own identity, never renumber it."""
    path = handoff / "identity.json"
    if not path.is_file():
        return fallback
    try:
        identity = load_json(path)
    except Exception:  # noqa: BLE001 - a damaged identity fails later, explicitly
        return fallback
    if not isinstance(identity, Mapping):
        return fallback
    existing = identity.get("run_id")
    return str(existing) if isinstance(existing, str) and existing else fallback


def _narrative_report_inputs(
    *,
    cfg: PipelineSettings,
    dest: Path,
    run_id: str,
    collector: DiagnosticCollector,
) -> tuple[Mapping[str, str] | None, Mapping[str, Any] | None]:
    """Prepare validated blocks before render. Failures stay visibly degraded."""
    mode = str(getattr(cfg, "narrative_mode", "off") or "off").strip().lower()
    if mode in ("", "off"):
        return None, None
    try:
        from linkscope.narrative import (
            HostResponseMissing,
            NarrativeDeadlineExceeded,
            NarrativeError,
            NarrativeProviderDisabled,
            NarrativeValidationError,
            StaleNarrativeError,
            finalize_handoff,
            generate_handoff,
            prepare_handoff,
        )
    except ImportError:
        ensure_code(
            collector,
            DiagnosticCode.NARRATIVE_UNAVAILABLE,
            subject=None,
            message="модуль нарратива недоступен",
        )
        return None, None

    outdir = dest.parent
    handoff = Path(cfg.narrative_handoff) if cfg.narrative_handoff else outdir / ".narrative-handoff"
    try:
        prepare_handoff(
            outdir,
            handoff,
            run_id=_handoff_identity_run_id(handoff, run_id),
            provider=mode,
            run_started_unix=_run_started_unix(),
        )
        generate_handoff(
            handoff,
            provider=mode,
            response_path=cfg.narrative_response,
        )
        identity = load_json(handoff / "identity.json")
        narrative_path = finalize_handoff(outdir, handoff)
        document = load_json(narrative_path)
        sidecar = outdir / NARRATIVE_DOCUMENT_NAME
        if Path(narrative_path).resolve() != sidecar.resolve():
            sidecar.write_bytes(Path(narrative_path).read_bytes())
            document = load_json(sidecar)
        marker = {
            "schema_version": str(document.get("document_version") or "1.0.0"),
            "prompt_version": str(identity.get("prompt_version") or "1.0.0"),
            "evidence_sha256": str(identity["evidence_sha256"]),
            "narrative_sha256": hashlib.sha256(sidecar.read_bytes()).hexdigest(),
            "provider": str(identity.get("provider") or mode),
            "model": str(identity.get("model") or "none"),
        }
        blocks = document.get("blocks")
        if not isinstance(blocks, Mapping):
            raise NarrativeValidationError("narrative.json blocks are missing")
        return {str(key): str(value) for key, value in blocks.items()}, marker
    except HostResponseMissing:
        ensure_code(
            collector,
            DiagnosticCode.NARRATIVE_UNAVAILABLE,
            subject=None,
            message="host-agent response.json отсутствует",
        )
    except NarrativeProviderDisabled:
        ensure_code(
            collector,
            DiagnosticCode.NARRATIVE_UNAVAILABLE,
            subject=None,
            message="external live narrative provider is disabled in offline mode",
        )
    except NarrativeDeadlineExceeded:
        ensure_code(
            collector,
            DiagnosticCode.NARRATIVE_UNAVAILABLE,
            subject=None,
            message="бюджет времени нарратива исчерпан",
        )
    except StaleNarrativeError:
        ensure_code(
            collector,
            DiagnosticCode.NARRATIVE_STALE,
            subject=None,
            message="ответ нарратива не принадлежит этому запуску",
        )
    except (NarrativeValidationError, NarrativeError, OSError, KeyError, TypeError, ValueError):
        ensure_code(
            collector,
            DiagnosticCode.NARRATIVE_VALIDATION_FAILED,
            subject=None,
            message="нарратив отклонён; показан детерминированный текст",
        )
    return None, None


def run_report(
    *,
    analysis: Mapping[str, Any],
    tariffs: Mapping[str, Any],
    forecast: Mapping[str, Any],
    plan: Mapping[str, Any],
    cfg: PipelineSettings,
    dest: Path,
    log: RunLog,
    collector: DiagnosticCollector,
    binding_basis: ReportBindingBasis,
) -> Path:
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.unlink(missing_ok=True)
    report_replaced = False
    with log.track_module(STAGE_TO_MODULE[STAGE_REPORT]) as scope:
        try:
            blocks, narrative_marker = _narrative_report_inputs(
                cfg=cfg,
                dest=dest,
                run_id=log.run_id,
                collector=collector,
            )
            written = build_workbook_with_diagnostics(
                analysis,
                tariffs,
                forecast,
                plan,
                tmp,
                diagnostics=tuple(item.to_dict() for item in collector.collect()),
                settings=cfg.collect_mapping(),
                narrative_blocks=blocks,
            )
            scope.objects_processed = len(SHEET_NAMES)
            Path(written).replace(dest)
            report_replaced = True
            publish_report_binding(dest, binding_basis, narrative=narrative_marker)
            return dest
        except Exception:
            tmp.unlink(missing_ok=True)
            if report_replaced:
                abort_report_artifacts(dest)
            raise
