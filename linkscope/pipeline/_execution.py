# -*- coding: utf-8 -*-
"""Successful stage execution and acceptance, not failure or publication policy."""

from __future__ import annotations

from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from functools import partial
from typing import Any, Callable

from linkscope.pipeline import donor_reads_record as _record
from linkscope.pipeline.donor_read_hook import ArrivalTap, listening
from linkscope.pipeline._run_state import (
    _CompetitorBounds,
    _ReadyPipeline,
    _RunErrors,
    _RunJournal,
    _StageIncomplete,
    _StageNames,
    _StageProgress,
)
from linkscope.pipeline.deadline import RunDeadline


@dataclass(frozen=True, kw_only=True)
class _StageCalls:
    """Stage inputs and use-time operations, with no finalization capability."""

    stages: Callable[[], _StageNames]
    bounds: Callable[[], _CompetitorBounds]
    codes: Callable[[], Any]
    errors: Callable[[], _RunErrors]
    as_mapping: Callable[..., Any]
    load_json: Callable[..., Any]
    ingest_diagnostics: Callable[..., Any]
    forecast_diagnostics: Callable[..., Any]
    output_valid: Callable[..., bool]
    competitor_count: Callable[..., Any]
    ensure_code: Callable[..., Any]
    report_required: Callable[..., bool]
    can_start_pages: Callable[..., bool]
    page_session: Callable[..., Any]
    maybe_check_pages: Callable[..., Any]
    collect: Callable[..., Any]
    classify: Callable[..., Any]
    analyze: Callable[..., Any]
    tariffs: Callable[..., Any]
    forecast: Callable[..., Any]
    plan: Callable[..., Any]
    report: Callable[..., Any]
    capture_basis: Callable[..., Any]
    # Live donor reads only: builds the session (contract 6.1); None never builds one.
    donor_session: Callable[..., Any] | None = None


@dataclass(kw_only=True)
class _PipelineExecution:
    """Produce stage values and accept them only after the stage deadline check.

    Progress is deliberately distinct from the accepted journal: producers may
    assign a value before it can be accepted. Report provenance compares against
    the exact consumed values. Neither store is a persistent validation cache.
    Failure cleanup and summary publication cannot be reached through this owner.
    """

    ready: _ReadyPipeline
    journal: _RunJournal
    deadline: RunDeadline
    progress: _StageProgress
    calls: _StageCalls

    def _load_missing(self, name: str) -> None:
        if self.progress.values[name] is None and self.calls.output_valid(
            self.journal.paths[name], name, self.ready.cfg
        ):
            loaded = self.calls.load_json(self.journal.paths[name])
            self.progress.values[name] = loaded
            self.journal.documents[name] = loaded
            self.calls.ingest_diagnostics(
                self.journal.collector, (loaded or {}).get("diagnostics")
            )
            if name == self.calls.stages().forecast:
                self.calls.ingest_diagnostics(
                    self.journal.collector, self.calls.forecast_diagnostics(loaded)
                )

    def _require(self, *names: str, message: str) -> tuple[Any, ...]:
        values = tuple(self.progress.values[name] for name in names)
        if any(value is None for value in values):
            raise self.calls.errors().pipeline(message)
        return values

    def _outdir(self) -> Any:
        return self.journal.paths[self.calls.stages().collect].parent

    def _new_donor_session(self) -> Any:
        """Contract 6.1: only when reads are admitted and collect and classify are both planned."""
        # A fresh collect replaces any earlier record with the raw.json it described.
        (self._outdir() / _record.DOCUMENT_NAME).unlink(missing_ok=True)
        request = self.ready.request
        if (
            self.ready.cfg.donor_reads is None
            or self.calls.donor_session is None
            or request.competitors is None
            or not self.ready.planned[self.calls.stages().classify]
        ):
            return None
        session = self.calls.donor_session(
            deadline=self.deadline, cfg=self.ready.cfg,
            subjects=_record.subject_domains(request.domain, request.competitors),
        )
        self.progress.donor_session = session
        self.progress.donor_tap = ArrivalTap(session)
        self.progress.donor_log = self.journal.log
        return session

    def _collect(self) -> None:
        name = self.calls.stages().collect
        if not self.ready.planned[name]:
            self._load_missing(name)
            return
        self.deadline.check("collect:before-stage")
        session = self._new_donor_session()
        accepted = False
        try:
            if session is not None:
                session.start()
            tap = self.progress.donor_tap
            with ExitStack() as contexts:
                contexts.enter_context(nullcontext() if tap is None else listening(tap))
                capture = self._classification_capture(contexts)
                raw, error = self.calls.collect(
                    domain=self.ready.request.domain,
                    competitors=self.ready.request.competitors,
                    cfg=self.ready.cfg,
                    source=self.ready.source,
                    **self.journal.stage_arguments(name),
                )
            self.progress.values[name] = raw
            self.deadline.check("collect:after-stage")
            self.journal.ran.append(name)
            if raw is None:
                raise _StageIncomplete(error)
            self.journal.documents[name] = raw
            self._publish_context(capture)
            accepted = True
        finally:
            if not accepted and self.ready.cfg.classification_mode == "host":
                from linkscope.pipeline._vendor_classification_arrival import invalidate_pending

                invalidate_pending(self._outdir(), "collection_failed")
            if session is not None and not accepted:
                self.progress.cancel_donor_reads("collect_failed")

    def _classification_capture(self, contexts):
        if self.ready.cfg.classification_mode != "host":
            return None
        from linkscope.pipeline._vendor_classification_arrival import observing

        capture = contexts.enter_context(self.ready.source._capture_classification_context(run_id=self.journal.log.run_id))
        competitors = self.ready.request.competitors
        subjects = None if competitors is None else [self.ready.request.domain, *competitors]
        contexts.enter_context(observing(
            capture, outdir=self._outdir(), cfg=self.ready.cfg, source=self.ready.source,
            collection_run_id=self.journal.log.run_id, expected_subjects=subjects,
        ))
        return capture

    def _publish_context(self, capture):
        if capture is None:
            return
        from linkscope.pipeline import vendor_classification as vendor
        from linkscope.pipeline._vendor_classification_arrival import require_complete

        outdir = self._outdir()
        manifest = vendor._json(outdir / "run-manifest.json")
        profile = vendor.profile_for_source(self.ready.source)
        record = vendor.build_context_record(vendor._read(outdir / "raw.json"), capture.snapshot(),
                                            collection_run_id=self.journal.log.run_id,
                                            manifest_fingerprint=manifest["fingerprint"], profile_sha256=profile.sha256)
        require_complete(self.progress.values[self.calls.stages().collect], record)
        vendor._new(outdir / "vendor-context.json", vendor._bytes(record))

    def _join_donor_reads(self) -> None:
        """Contract 6.3: join, then admit only what matches the published raw.json exactly."""
        session = self.progress.donor_session
        if session is None or self.progress.donor_settled:
            return
        self.progress.donor_settled = True
        # A guard denial re-raised here fails the run; it is never a row.
        result = session.join()
        _record.log_accounting(self.journal.log, result, status=str(getattr(result, "status", None)))
        raw = self.progress.values[self.calls.stages().collect]
        try:
            raw_bytes = self.journal.paths[self.calls.stages().collect].read_bytes()
        except OSError:
            raw_bytes, reason = b"", "raw_unreadable"
        else:
            reason = (
                self.progress.donor_tap.discarded
                or _record.discarded_reason(result)
                or _record.final_match(self.progress.donor_tap, raw, raw_bytes)
            )
        record = partial(
            _record.build_document, result, run_id=self.journal.log.run_id,
            started_unix=self.deadline.started_unix, raw_bytes=raw_bytes,
        )
        if reason is not None:
            # Everything is discarded: the record is written now and classify runs on the baseline.
            _record.write_document(
                self._outdir(), record(baseline=None, classified=None, discarded=reason),
            )
            return
        mapping, dropped = _record.admitted_page_evidence(result, raw)
        self.progress.donor_pending = (record, mapping, dropped)

    def _json_stage(self, name: str, produce: Callable[[], Any]) -> None:
        """The shared before/after/accept protocol; producers own their inputs."""
        if not self.ready.planned[name]:
            self._load_missing(name)
            return
        self.deadline.check(f"{name}:before-stage")
        self.progress.values[name] = produce()
        self.deadline.check(f"{name}:after-stage")
        self.journal.ran.append(name)
        if name == self.calls.stages().forecast and self.progress.values[name] is None:
            raise _StageIncomplete("прогноз не посчитан")
        self.journal.documents[name] = self.progress.values[name]

    def _classify(self) -> Any:
        (raw,) = self._require(self.calls.stages().collect, message="classify needs raw.json")
        if self.ready.controls.continue_classification:
            from linkscope.pipeline.vendor_classification import _apply_handoff_under_claim

            with self.journal.log.track_module("classifier") as scope:
                document, _ = _apply_handoff_under_claim(self._outdir(), self.ready.cfg.classification_handoff,
                                                        claim=self.journal.writer_claim)
                scope.objects_processed = len(document["donors"])
            return document
        if self.progress.donor_pending is not None:
            return self._classify_with_reads(raw)
        return self.calls.classify(
            raw=raw, cfg=self.ready.cfg,
            **self.journal.stage_arguments(self.calls.stages().classify),
        )

    def _classify_with_reads(self, raw: Any) -> Any:
        """Contract 5.5: donor-reads.json is written only after classify succeeds."""
        record, mapping, dropped = self.progress.donor_pending
        options = {"admitted_page_evidence": mapping} if mapping else {}
        document = self.calls.classify(
            raw=raw, cfg=self.ready.cfg, **options,
            **self.journal.stage_arguments(self.calls.stages().classify),
        )
        baseline = (
            _record.baseline_classification(
                raw, taxonomy=self.ready.cfg.taxonomy, run_id=self.journal.log.run_id,
            )
            if mapping else document
        )
        output = record(baseline=baseline, classified=document)
        output["evidence"] = {"admitted_keys": len(mapping), "dropped_keys": dropped}
        self.progress.donor_record = output  # written by run() once classify is accepted
        return document

    def _write_donor_record(self) -> None:
        """Contract 5.5: donor-reads.json only after the classify stage is accepted (after its after-stage check)."""
        record, self.progress.donor_record = self.progress.donor_record, None
        if record is not None:
            _record.write_document(self._outdir(), record)

    def _analyze(self) -> Any:
        raw, classified = self._require(
            self.calls.stages().collect, self.calls.stages().classify,
            message="analyze needs raw.json and classified.json",
        )
        return self.calls.analyze(
            raw=raw, classified=classified,
            **self.journal.stage_arguments(self.calls.stages().analyze),
        )

    def _tariffs(self) -> Any:
        raw, analysis = self._require(
            self.calls.stages().collect, self.calls.stages().analyze,
            message="tariffs need raw.json and analysis.json",
        )
        # Article eligibility reads the plan's page selection from raw.json.
        # Live page checks are not hoisted here; the plan re-checks its basis.
        return self.calls.tariffs(
            analysis=analysis, cfg=self.ready.cfg, raw=raw,
            page_checks=self.ready.request.page_checks,
            **self.journal.stage_arguments(self.calls.stages().tariffs),
        )

    def _forecast(self) -> Any:
        analysis, tariffs = self._require(
            self.calls.stages().analyze, self.calls.stages().tariffs,
            message="forecast needs analysis.json and tariffs.json",
        )
        return self.calls.forecast(
            analysis=analysis, tariffs=tariffs, cfg=self.ready.cfg,
            **self.journal.stage_arguments(self.calls.stages().forecast),
        )

    def _plan(self) -> Any:
        raw, analysis, tariffs = self._require(
            self.calls.stages().collect, self.calls.stages().analyze, self.calls.stages().tariffs,
            message="plan needs raw.json, analysis.json and tariffs.json",
        )
        checks = self.ready.request.page_checks
        if checks is None:
            self.deadline.check("plan:before-page-checks")
            if self.progress.page_session is None:
                checks = self.calls.maybe_check_pages(raw, self.ready.cfg, tariffs)
            else:
                checks = self.progress.page_session.result_or_run(raw, self.ready.cfg, tariffs)
            self.deadline.check("plan:after-page-checks")
        return self.calls.plan(
            raw=raw, analysis=analysis, tariffs=tariffs, cfg=self.ready.cfg,
            page_checks=checks, **self.journal.stage_arguments(self.calls.stages().plan),
        )

    def _collection_count(self) -> int | None:
        n = self.calls.competitor_count(self.progress.values[self.calls.stages().collect])
        if n is not None and n > self.calls.bounds().maximum:
            self.calls.ensure_code(
                self.journal.collector,
                self.calls.codes().OUTSIDE_CALIBRATION_RANGE,
                subject=self.ready.request.domain,
                message=(
                    f"N={n}, калибровка {self.calls.bounds().minimum}.."
                    f"{self.calls.bounds().maximum}; считаем по всем"
                ),
            )
        if n is not None and n < self.calls.bounds().minimum:
            self.calls.ensure_code(
                self.journal.collector,
                self.calls.codes().INSUFFICIENT_COMPETITORS,
                subject=self.ready.request.domain,
                message=(
                    f"N={n}, калибровка {self.calls.bounds().minimum}.."
                    f"{self.calls.bounds().maximum}"
                ),
            )
        return n

    def _start_pages(self) -> None:
        raw = self.progress.values[self.calls.stages().collect]
        if (
            raw is not None
            and self.ready.request.page_checks is None
            and self.ready.planned[self.calls.stages().plan]
            and self.calls.can_start_pages(self.ready.cfg)
        ):
            # Resolve the session after collection. Its factory and worker
            # callbacks still dispatch through the historical runner on use.
            self.progress.page_session = self.calls.page_session(deadline=self.deadline)
            self.progress.page_session.start(raw, self.ready.cfg)

    def _bound_report_inputs(self) -> Any:
        self._require(
            self.calls.stages().collect, self.calls.stages().classify, self.calls.stages().analyze,
            self.calls.stages().tariffs, self.calls.stages().forecast, self.calls.stages().plan,
            message="report needs raw, classified, analysis, tariffs, forecast and plan",
        )
        basis = self.calls.capture_basis(self.journal.paths[self.calls.stages().report].parent)
        bound = {
            name: self.calls.as_mapping(self.calls.load_json(self.journal.paths[name]))
            for name in self.progress.values
        }
        if any(value is None for value in bound.values()):
            raise self.calls.errors().binding("bound report input is not a JSON object")
        if any(bound[name] != self.progress.values[name] for name in bound):
            raise self.calls.errors().binding("report inputs changed before provenance capture")
        # The renderer consumes these four freshly read documents. Raw and
        # classified remain the exact upstream values used in this invocation.
        for name in (
            self.calls.stages().analyze, self.calls.stages().tariffs,
            self.calls.stages().forecast, self.calls.stages().plan,
        ):
            self.progress.values[name] = bound[name]
        self.journal.documents.update(bound)
        return basis

    def _report(self, n: int | None) -> None:
        if not self.ready.planned[self.calls.stages().report]:
            return
        self.deadline.check("report:before-stage")
        if not self.calls.report_required(n, self.ready.controls.stop_idx):
            self.journal.skipped.append(self.calls.stages().report)
            self.calls.ensure_code(
                self.journal.collector,
                (self.calls.codes().OUTSIDE_CALIBRATION_RANGE
                 if n is not None and n > self.calls.bounds().maximum
                 else self.calls.codes().INSUFFICIENT_COMPETITORS),
                subject=self.ready.request.domain,
                message=f"N={n}, книга 3..6; сборка листа предложения пропущена",
            )
        else:
            basis = self._bound_report_inputs()
            self.calls.report(
                analysis=self.progress.values[self.calls.stages().analyze] or {},
                tariffs=self.progress.values[self.calls.stages().tariffs] or {},
                forecast=self.progress.values[self.calls.stages().forecast] or {},
                plan=self.progress.values[self.calls.stages().plan] or {},
                cfg=self.ready.cfg,
                dest=self.journal.paths[self.calls.stages().report],
                log=self.journal.log,
                collector=self.journal.collector,
                binding_basis=basis,
            )
            self.progress.report_published = True
        self.deadline.check("report:after-stage")
        if self.progress.report_published:
            self.journal.ran.append(self.calls.stages().report)
            self.journal.documents[self.calls.stages().report] = {
                "path": str(self.journal.paths[self.calls.stages().report])
            }

    def run(self) -> None:
        from linkscope.pipeline._vendor_classification_jobs import JobProtocolError

        try:
            self._run_stages()
        except JobProtocolError:
            from linkscope.pipeline._vendor_classification_arrival import invalidate_pending
            from linkscope.pipeline.vendor_classification import VendorClassificationError

            invalidate_pending(self._outdir(), "protocol_invalid")
            raise VendorClassificationError(
                "Vendor classification basis or response is unavailable, changed or invalid."
            ) from None
        except BaseException:
            if self.ready.cfg.classification_mode == "host" and self.ready.planned[self.calls.stages().collect]:
                from linkscope.pipeline._vendor_classification_arrival import invalidate_pending

                invalidate_pending(self._outdir(), "collection_failed")
            raise

    def _run_stages(self) -> None:
        self._collect()
        n = self._collection_count()
        self._start_pages()
        self._join_donor_reads()
        self._json_stage(self.calls.stages().classify, self._classify)
        self._write_donor_record()
        self._json_stage(self.calls.stages().analyze, self._analyze)
        self._json_stage(self.calls.stages().tariffs, self._tariffs)
        self._json_stage(self.calls.stages().forecast, self._forecast)
        self._json_stage(self.calls.stages().plan, self._plan)
        self._reconcile_donor_reads()
        if (self.ready.cfg.classification_mode == "host" and self.ready.planned[self.calls.stages().collect]
                and self.ready.planned[self.calls.stages().classify]):
            from linkscope.pipeline.vendor_classification import _seal_prefix_under_claim

            _seal_prefix_under_claim(self._outdir(), claim=self.journal.writer_claim)
        self._report(n)

    def _reconcile_donor_reads(self) -> None:
        """Contract 11.9: before anything is published as a success, the donor-read session is closed (bounded) and
        a guard denial any of its reads met, even after the join, fails the run. Contract 12.6: owned work still
        unresolved at close (a worker or a resolver thread) rules a denial out of nobody's reach, so the run is
        incomplete, never a success."""
        denial = self.progress.close_donor_reads()
        if denial is not None:
            raise denial
        abandoned, unresolved = self.progress.donor_unquiet
        if abandoned or unresolved:
            raise _StageIncomplete(
                f"donor reads not quiescent at close: abandoned_threads={abandoned}, "
                f"unresolved_resolvers={unresolved}")


_PipelineExecution.__module__ = "linkscope.pipeline.runner"
