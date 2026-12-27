# -*- coding: utf-8 -*-
"""Final summary projection and its fail-closed publication transaction."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from linkscope.pipeline.delivery import ArtifactDisposition
from linkscope.pipeline.diagnostics import Diagnostic, DiagnosticCollector
from linkscope.pipeline.logging import RunLog
from linkscope.pipeline.status import ResultStatus


@dataclass(frozen=True, kw_only=True)
class _PublicationCalls:
    report_stage: Callable[[], str]
    current_deadline: Callable[[], Any]
    deadline_error: Callable[[], type[Exception]]
    failed_status: Callable[[], ResultStatus]
    failed_message: Callable[[], str]
    load_json: Callable[..., Any]
    write_json: Callable[..., Any]
    abort_report: Callable[..., Any]
    valid_report: Callable[..., bool]
    seal_checkpoint: Callable[..., Any]
    disposition: Callable[..., ArtifactDisposition]
    generation_passed: Callable[..., bool]
    result: Callable[..., Any]


@dataclass(frozen=True, kw_only=True)
class _SummaryProjection:
    status: ResultStatus
    disposition: ArtifactDisposition
    document: dict[str, Any]
    error: str | None


@dataclass(frozen=True, kw_only=True)
class _SummaryInputs:
    """Summary metadata only: no settings, source, stage producers or scheduling."""

    collector: DiagnosticCollector
    log: RunLog
    ran: Sequence[str]
    skipped: Sequence[str]
    paths: Mapping[str, Path]
    requested_level: str
    source_provenance: str

    def project(
        self,
        bag: tuple[Diagnostic, ...],
        error: str | None,
        report_available: bool,
        calls: _PublicationCalls,
    ) -> _SummaryProjection:
        # Status first, then the single disposition boundary, then the summary.
        status = self.collector.status()
        disposition = calls.disposition(
            status=status,
            requested_level=self.requested_level,
            source_provenance=self.source_provenance,
            workbook_path=self.paths.get(calls.report_stage()),
            workbook_available=bool(self.collector.report_built and report_available),
        )
        summary = {
            "run_id": self.log.run_id,
            "status": status.value,
            "generation_passed": calls.generation_passed(
                bag,
                report_built=self.collector.report_built,
                monotonicity=self.collector.monotonicity,
                failure=self.collector.failure,
                status=status,
            ),
            "ran": list(self.ran),
            "skipped": list(self.skipped),
            "diagnostics": [item.to_dict() for item in bag],
            "failure": (
                None if self.collector.failure is None else self.collector.failure.value
            ),
            "error": error,
            "operator_message": (
                calls.failed_message() if status is calls.failed_status() else None
            ),
            "paths": {name: str(path) for name, path in self.paths.items()},
            "report": (
                None if disposition.report_path is None else str(disposition.report_path)
            ),
            "provisional_report": (
                None
                if disposition.provisional_report_path is None
                else str(disposition.provisional_report_path)
            ),
            "delivery_level": disposition.delivery_level,
            "withheld_reasons": list(disposition.withheld_reasons),
            "log": self.log.to_dict(),
        }
        return _SummaryProjection(
            status=status, disposition=disposition, document=summary, error=error
        )


@dataclass(frozen=True, kw_only=True)
class _ReportAvailability:
    error: str | None
    available: bool
    cleanup_skipped_after_publication: bool


@dataclass(kw_only=True)
class _SummaryPublication:
    """Own summary/report close ordering and checkpoint sealing, not run stages."""

    inputs: _SummaryInputs
    outdir: Path
    documents: dict[str, Any]
    calls: _PublicationCalls

    def _invalidate_current_summary(self, run_id: str) -> str | None:
        """Remove only a readable summary owned by the caller's pre-I/O identity."""
        summary_path = self.outdir / "run.json"
        try:
            saved_summary = self.calls.load_json(summary_path)
        except FileNotFoundError:
            return None
        except (ValueError, TypeError):
            return None
        except OSError as exc:
            return f"run.json invalidation failed: {exc}"
        if not (
            isinstance(saved_summary, Mapping)
            and saved_summary.get("run_id") == run_id
        ):
            return None
        try:
            summary_path.unlink()
        except OSError as exc:
            return f"run.json invalidation failed: {exc}"
        return None

    def _close_current_report(self, run_id: str) -> str | None:
        """Invalidate current summary before removing its owned report bundle."""
        invalidation_error = self._invalidate_current_summary(run_id)
        if invalidation_error is not None:
            return invalidation_error
        if self.calls.report_stage() in self.inputs.ran:
            self.calls.abort_report(self.inputs.paths[self.calls.report_stage()])
        return None

    def prepare(
        self, active: Any, error: str | None, report_built: bool
    ) -> _ReportAvailability:
        deadline_failed = False
        cleanup_skipped = False
        if active is not None:
            try:
                active.check("run:before-finish")
            except self.calls.deadline_error() as exc:
                report_built = False
                deadline_failed = True
                if error is None:
                    error = str(exc)
        if deadline_failed and self.calls.report_stage() in self.inputs.ran:
            invalidation_error = self._close_current_report(self.inputs.log.run_id)
            if invalidation_error is not None:
                error = f"{error}; {invalidation_error}"
            self.documents.pop(self.calls.report_stage(), None)
        elif deadline_failed and self.calls.report_stage() in self.inputs.skipped:
            cleanup_skipped = True
            self.documents.pop(self.calls.report_stage(), None)
        collector = self.inputs.collector
        collector.report_built = report_built and collector.failure is None
        # A stop-before-report or reference-only N=7 run legitimately marks
        # generation complete without a workbook. The documents bag distinguishes
        # that case from a fresh/resumed report that disappeared before exposure.
        report_expected = self.calls.report_stage() in self.documents
        if (
            collector.report_built
            and report_expected
            and not self.calls.valid_report(self.inputs.paths[self.calls.report_stage()])
        ):
            self.calls.abort_report(self.inputs.paths[self.calls.report_stage()])
            self.documents.pop(self.calls.report_stage(), None)
            collector.report_built = False
        available = (
            collector.report_built
            and report_expected
            and self.inputs.paths[self.calls.report_stage()].is_file()
        )
        return _ReportAvailability(
            error=error, available=available,
            cleanup_skipped_after_publication=cleanup_skipped,
        )

    def _publication_failure(
        self, exc: OSError, error: str | None, run_id: str
    ) -> str:
        """Fail this invocation closed without taking a prior run's bundle."""
        # Keep the caller's identity across error formatting and summary loading.
        self.documents.pop(self.calls.report_stage(), None)
        self.inputs.collector.report_built = False
        publication_error = f"run.json publication failed: {exc}"
        combined_error = (
            publication_error if error is None else f"{error}; {publication_error}"
        )
        invalidation_error = self._close_current_report(run_id)
        if invalidation_error is not None:
            combined_error = f"{combined_error}; {invalidation_error}"
        return combined_error

    def _seal_clean_partial_rerun(self, summary: _SummaryProjection) -> None:
        if (
            summary.status is not self.calls.failed_status()
            and summary.error is None
            and self.inputs.collector.failure is None
            and self.calls.report_stage() not in self.inputs.ran
        ):
            self.calls.seal_checkpoint(self.outdir)

    def _publish_deadline_failure(
        self,
        exc: Exception,
        make_summary: Callable[[str | None, bool], _SummaryProjection],
    ) -> _SummaryProjection:
        skipped_report = self.calls.report_stage() in self.inputs.skipped
        self.documents.pop(self.calls.report_stage(), None)
        self.inputs.collector.report_built = False
        error = str(exc)
        invalidation_error = self._close_current_report(self.inputs.log.run_id)
        if invalidation_error is not None:
            error = f"{error}; {invalidation_error}"
        summary = make_summary(error, False)
        try:
            self.calls.write_json(self.outdir / "run.json", summary.document)
        except OSError as publication_exc:
            error = self._publication_failure(publication_exc, error, self.inputs.log.run_id)
            summary = make_summary(error, False)
        else:
            # Preserve the historical deadline cleanup after a successful
            # FAILED rewrite. A failed rewrite keeps prior-run skipped bytes.
            if skipped_report:
                self.calls.abort_report(self.inputs.paths[self.calls.report_stage()])
        return summary

    def publish(
        self,
        active: Any,
        availability: _ReportAvailability,
        make_summary: Callable[[str | None, bool], _SummaryProjection],
    ) -> _SummaryProjection:
        summary = make_summary(availability.error, availability.available)
        try:
            self.calls.write_json(self.outdir / "run.json", summary.document)
        except OSError as exc:
            error = self._publication_failure(exc, availability.error, self.inputs.log.run_id)
            return make_summary(error, False)
        if availability.cleanup_skipped_after_publication:
            self.calls.abort_report(self.inputs.paths[self.calls.report_stage()])
        if active is None:
            self._seal_clean_partial_rerun(summary)
            return summary
        try:
            active.check("run:after-finish-write")
        except self.calls.deadline_error() as exc:
            # A slow final filesystem write cannot be pre-empted safely. If it
            # returns after the wall-clock limit, rewrite the summary as FAILED
            # so no late workbook is exposed as this invocation's result.
            if not (self.inputs.collector.report_built or summary.error is None):
                return summary
            return self._publish_deadline_failure(exc, make_summary)
        self._seal_clean_partial_rerun(summary)
        return summary


def finish_run(
    *,
    collector: DiagnosticCollector,
    log: RunLog,
    ran: Sequence[str],
    skipped: Sequence[str],
    paths: Mapping[str, Path],
    documents: Mapping[str, Any],
    error: str | None,
    report_built: bool,
    requested_level: str,
    source_provenance: str,
    publish_summary: bool,
    calls: _PublicationCalls,
) -> Any:
    result_documents = dict(documents)
    outdir = next(iter(paths.values())).parent if paths else Path(".")
    inputs = _SummaryInputs(
        collector=collector, log=log, ran=ran, skipped=skipped, paths=paths,
        requested_level=requested_level, source_provenance=source_provenance,
    )
    publication = _SummaryPublication(
        inputs=inputs, outdir=outdir, documents=result_documents, calls=calls,
    )
    active = calls.current_deadline()
    availability = publication.prepare(active, error, report_built)
    bag = collector.collect()

    def make_summary(summary_error: str | None, available: bool) -> _SummaryProjection:
        return inputs.project(bag, summary_error, available, calls)

    if publish_summary:
        summary = publication.publish(active, availability, make_summary)
    else:
        # Only the losing writer of a contended outdir takes this branch. It
        # produced no artifact, and run.json belongs to the run that holds
        # the claim, so the summary is returned to the caller, not published.
        summary = make_summary(availability.error, availability.available)
    return calls.result(
        status=summary.status,
        run_id=log.run_id,
        diagnostics=bag,
        failure=collector.failure,
        ran=tuple(ran),
        skipped=tuple(skipped),
        paths=dict(paths),
        report_path=summary.disposition.report_path,
        error=summary.error,
        log=log,
        generation_passed=summary.document["generation_passed"],
        operator_message=summary.document["operator_message"],
        documents=result_documents,
        delivery_level=summary.disposition.delivery_level,
        provisional_report_path=summary.disposition.provisional_report_path,
        withheld_reasons=summary.disposition.withheld_reasons,
    )
