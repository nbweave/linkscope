# -*- coding: utf-8 -*-
"""Execution failure precedence and ownership of incomplete stage effects."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from linkscope.pipeline._run_state import (
    _CompetitorBounds,
    _ReadyPipeline,
    _RunErrors,
    _RunJournal,
    _StageIncomplete,
    _StageNames,
    _StageProgress,
)


@dataclass(frozen=True, kw_only=True)
class _FailureCalls:
    stages: Callable[[], _StageNames]
    bounds: Callable[[], _CompetitorBounds]
    codes: Callable[[], Any]
    situations: Callable[[], Any]
    errors: Callable[[], _RunErrors]
    output_valid: Callable[..., bool]
    abort_stage: Callable[..., Any]
    abort_report: Callable[..., Any]
    ensure_code: Callable[..., Any]
    competitor_count: Callable[..., Any]
    empty_domain: Callable[..., bool]
    looks_like_zero_mean: Callable[..., bool]
    looks_like_empty_url: Callable[..., bool]
    report_required: Callable[..., bool]


@dataclass(kw_only=True)
class _ExecutionFailures:
    """Classify named failures without producing stages or publishing artifacts."""

    ready: _ReadyPipeline
    journal: _RunJournal
    progress: _StageProgress
    calls: _FailureCalls

    def discard_incomplete(self) -> None:
        """Only completed, currently valid outputs survive a failed rerun."""
        completed = {
            name
            for name in self.journal.ran
            if self.calls.output_valid(self.journal.paths[name], name, self.ready.cfg)
        }
        for name, planned in self.ready.planned.items():
            if not planned or name in completed:
                continue
            if name == self.calls.stages().report:
                if self.progress.report_published or not self.ready.preserve_report_bundle:
                    self.calls.abort_report(self.journal.paths[name])
            else:
                self.calls.abort_stage(self.journal.paths[name])
            self.journal.documents.pop(name, None)

    def _fail(
        self,
        message: str,
        *,
        stage: str | None = None,
        situation: Any = None,
        discard: bool = False,
    ) -> str:
        """Abort auxiliary work before recording a fatal outcome or deleting files."""
        self.progress.abort_pages()
        if situation is not None:
            self.journal.collector.fail(situation)
        else:
            self.journal.collector.report_built = False
        if stage is not None:
            self.calls.abort_stage(self.journal.paths[stage])
        if discard:
            self.discard_incomplete()
        return message

    def _zero_mean_failure(self, message: str, stage: str) -> str:
        return self._fail(
            message, stage=stage,
            situation=(self.calls.situations().ZERO_COMPETITOR_MEAN
                       if self.calls.looks_like_zero_mean(message) else None),
        )

    def _collect_failure(self, exc: Exception) -> str:
        message = str(exc)
        return self._fail(
            message, stage=self.calls.stages().collect,
            situation=(self.calls.situations().EMPTY_URL
                       if self.calls.empty_domain(self.ready.request.domain)
                       or self.calls.looks_like_empty_url(message) else None),
        )

    def _report_failure(self, exc: Exception) -> str | None:
        self.progress.abort_pages()
        journal = self.journal
        n = self.calls.competitor_count(self.progress.values[self.calls.stages().collect])
        error = None
        if n is not None and (
            n < self.calls.bounds().minimum or n > self.calls.bounds().maximum
        ):
            self.calls.ensure_code(
                journal.collector,
                (self.calls.codes().OUTSIDE_CALIBRATION_RANGE
                 if n > self.calls.bounds().maximum
                 else self.calls.codes().INSUFFICIENT_COMPETITORS),
                subject=self.ready.request.domain,
                message=str(exc),
            )
            if self.calls.stages().report in journal.ran:
                journal.ran.remove(self.calls.stages().report)
            if self.calls.stages().report not in journal.skipped:
                journal.skipped.append(self.calls.stages().report)
        else:
            if self.calls.empty_domain(self.ready.request.domain):
                journal.collector.fail(self.calls.situations().EMPTY_URL)
            else:
                journal.collector.report_built = False
            error = str(exc)
        if not self.ready.preserve_report_bundle:
            self.calls.abort_report(journal.paths[self.calls.stages().report])
        return error

    def execute(
        self,
        run_stages: Callable[[], None],
        finish_incomplete: Callable[..., Any],
    ) -> tuple[Any, str | None]:
        """Keep catch-family precedence, including the early-finish error boundary."""
        try:
            try:
                run_stages()
            except _StageIncomplete as exc:
                self.progress.abort_pages()
                self.discard_incomplete()
                # Historical early returns publish before the session's finally
                # closes it. The outer exception policy also covers this finish.
                return finish_incomplete(exc.error), None
            return None, None
        except self.calls.errors().deadline as exc:
            return None, self._fail(str(exc), discard=True)
        except self.calls.errors().zero_mean as exc:
            return None, self._fail(
                str(exc), stage=self.calls.stages().analyze,
                situation=self.calls.situations().ZERO_COMPETITOR_MEAN,
            )
        except self.calls.errors().forecast as exc:
            return None, self._zero_mean_failure(exc.detail, self.calls.stages().forecast)
        except self.calls.errors().tariff_input as exc:
            return None, self._zero_mean_failure(str(exc), self.calls.stages().tariffs)
        except self.calls.errors().tariff_form as exc:
            return None, self._fail(str(exc), stage=self.calls.stages().tariffs)
        except self.calls.errors().collect as exc:
            return None, self._collect_failure(exc)
        except self.calls.errors().report as exc:
            return None, self._report_failure(exc)
        except self.calls.errors().pipeline as exc:
            return None, self._fail(str(exc))

    def report_built(self, error: str | None) -> bool:
        """Resolve generation completion after failure cleanup, not delivery permission."""
        required = self.calls.report_required(
            self.calls.competitor_count(self.progress.values[self.calls.stages().collect]),
            self.ready.controls.stop_idx,
        )
        built = not required or self.calls.output_valid(
            self.journal.paths[self.calls.stages().report], self.calls.stages().report,
            self.ready.cfg,
        )
        return built and self.journal.collector.failure is None and error is None
