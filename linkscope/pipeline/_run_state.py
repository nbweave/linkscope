# -*- coding: utf-8 -*-
"""Runner-side intent, accepted effects and tentative progress.

These records do not resolve sources, read artifacts or decide delivery. Policy
leaves must not import them. The runner supplies invocation-time operations to
phase owners rather than putting a module object or service registry in state.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping, Sequence

from linkscope.pipeline.diagnostics import DiagnosticCollector
from linkscope.pipeline.logging import RunLog
from linkscope.pipeline.settings import PipelineSettings


@dataclass(frozen=True, eq=False)
class _RunnerSettingsOverrides:
    """Private frozen raw carrier for runner settings overrides."""

    page_checker: Any = None
    page_transport: Any = None
    geo: str | None = None
    vertical: str | None = None
    currency: str | None = None
    client_budget: float | Decimal | None = None
    horizon: int | None = None
    monotonicity: bool | None = None
    k: Decimal | float | str | None = None
    gamma: float | None = None
    taxonomy: str | None = None
    g_basis: str | None = None
    country_code: str | None = None
    region: str | None = None
    language_code: str | None = None
    priority_pages: Sequence[str] | None = None
    anchor_wishes: Sequence[str] | None = None
    excluded_link_types: Sequence[str] | None = None
    backlink_sample_limit: int | None = None
    top_pages_limit: int | None = None
    organic_keywords_limit: int | None = None
    exact_nonspam_row_budget: int | None = None
    narrative_mode: str | None = None
    narrative_handoff: str | None = None
    narrative_response: str | None = None
    rebuild_saved: bool = False
    classification_mode: str | None = None
    classification_handoff: str | None = None
    continue_classification: bool = False
    tier_profile: Any = None


@dataclass(kw_only=True)
class _RunJournal:
    """Accepted stage effects and the arguments of the final publication boundary."""

    collector: DiagnosticCollector
    log: RunLog
    paths: dict[str, Path]
    requested_level: str
    source_provenance: str
    ran: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    documents: dict[str, Any] = field(default_factory=dict)
    writer_claim: Any = None
    requested_run_id: str | None = None

    def publication_arguments(
        self, error: str | None, *, report_built: bool = False
    ) -> dict[str, Any]:
        return {
            "collector": self.collector,
            "log": self.log,
            "ran": self.ran,
            "skipped": self.skipped,
            "paths": self.paths,
            "documents": self.documents,
            "error": error,
            "report_built": report_built,
            "requested_level": self.requested_level,
            "source_provenance": self.source_provenance,
        }

    def stage_arguments(self, name: str) -> dict[str, Any]:
        """One publication identity for every JSON-producing stage."""
        return {
            "dest": self.paths[name],
            "run_id": self.log.run_id,
            "log": self.log,
            "collector": self.collector,
        }


@dataclass(frozen=True, kw_only=True)
class _RunControls:
    force: bool
    force_from_idx: int | None
    stop_idx: int | None
    rebuild_saved: bool = False
    continue_classification: bool = False

    def forced(self, index: int) -> bool:
        return bool(self.force) or (
            self.force_from_idx is not None and index >= self.force_from_idx
        )

    def reference_only(self, limit: int) -> _RunControls:
        return _RunControls(
            force=self.force,
            force_from_idx=self.force_from_idx,
            stop_idx=limit if self.stop_idx is None else min(self.stop_idx, limit),
            rebuild_saved=self.rebuild_saved,
            continue_classification=self.continue_classification,
        )


@dataclass(frozen=True, kw_only=True)
class _RunRequest:
    domain: str
    competitors: Sequence[str] | None
    source: Any
    page_checks: Sequence[Mapping[str, Any]] | None
    reference_mode: bool


@dataclass(frozen=True, kw_only=True)
class _ReadyPipeline:
    """Only a planned collect owns a resolved source; rebind has already succeeded."""

    cfg: PipelineSettings
    request: _RunRequest
    source: Any
    controls: _RunControls
    planned: dict[str, bool]
    preserve_report_bundle: bool


class _RunRejected(Exception):
    """An already-classified launch failure; not a public pipeline exception."""


class _StageIncomplete(Exception):
    """A producer returned no document after its after-stage deadline check."""

    def __init__(self, error: str | None) -> None:
        self.error = error
        super().__init__(error)


@dataclass(kw_only=True)
class _StageProgress:
    """Tentative values are not the accepted journal or a validation cache."""

    values: dict[str, Any]
    page_session: Any = None
    report_published: bool = False
    # Live donor reads (contract LIVE-DONOR-READS-20261004 s6): the session, the
    # tap that kept its offers, the run log for its accounting entry, and the
    # joined result waiting for the classify stage. None when reads are off.
    donor_session: Any = None
    donor_tap: Any = None
    donor_log: Any = None
    donor_pending: Any = None
    donor_record: Any = None  # the donor-reads.json document, written once classify is accepted
    donor_settled: bool = False
    donor_denial_logged: bool = False
    donor_closed: bool = False
    donor_unquiet: tuple[int, int] = (0, 0)  # abandoned threads, unresolved resolvers found at close (12.6)

    def cancel_donor_reads(self, reason: str) -> None:
        """Cancel once, before a join; log one accounting entry without URLs."""
        session = self.donor_session
        if session is None or self.donor_settled:
            return
        self.donor_settled = True
        session.cancel(reason)
        self._log_donor_reads(session, f"cancelled:{reason}")

    def _log_donor_reads(self, session: Any, status: str) -> None:
        if self.donor_log is None:
            return
        from linkscope.pipeline.donor_reads_record import log_accounting

        denial = getattr(session, "denial", None)
        self.donor_denial_logged = self.donor_denial_logged or denial is not None
        log_accounting(self.donor_log, session, status=status,
                       guard_denial=None if denial is None else type(denial).__name__)

    def abort_pages(self) -> None:
        self.cancel_donor_reads("stage_failed")
        if self.page_session is not None:
            self.page_session.abort()

    def close_donor_reads(self) -> Any:
        """Close the session once (bounded by its own rules) and return the guard denial any of its reads met, even
        after the join or the cancel (contract 11.8/11.9); a late one is logged."""
        session = self.donor_session
        if session is None:
            return None
        if not self.donor_closed:
            self.donor_closed = True
            self.cancel_donor_reads("closed")
            session.close()
            counts = (session.accounting() if callable(getattr(session, "accounting", None)) else None) or {}
            self.donor_unquiet = (int(counts.get("abandoned_threads") or 0),
                                  int(counts.get("unresolved_resolvers") or 0))
            late_denial = getattr(session, "denial", None) is not None and not self.donor_denial_logged
            if late_denial or any(self.donor_unquiet):
                # a denial a read met after the join or the cancel, or work still unresolved: logged here
                self._log_donor_reads(session, "closed")
        return getattr(session, "denial", None)

    def close_pages(self) -> None:
        try:
            if self.page_session is not None:
                self.page_session.close()
        finally:
            self.close_donor_reads()  # the run's own error, if any, stays the primary one


@dataclass(frozen=True, kw_only=True)
class _StageNames:
    """A use-time view of the historical runner's stage vocabulary."""

    order: Sequence[str]
    collect: str
    classify: str
    analyze: str
    tariffs: str
    forecast: str
    plan: str
    report: str


@dataclass(frozen=True, kw_only=True)
class _CompetitorBounds:
    minimum: int
    maximum: int


@dataclass(frozen=True, kw_only=True)
class _RunErrors:
    """Named catch families, supplied when an exception is matched, not earlier."""

    pipeline: type[Exception]
    deadline: type[Exception]
    manifest: type[Exception]
    binding: type[Exception]
    collect: type[Exception]
    zero_mean: type[Exception]
    forecast: type[Exception]
    tariff_input: tuple[type[Exception], ...]
    tariff_form: tuple[type[Exception], ...]
    report: tuple[type[Exception], ...]
    source: tuple[type[Exception], ...]


# Keep the established record class paths while the runner re-exports them.
_RunnerSettingsOverrides.__module__ = "linkscope.pipeline.runner"
_RunJournal.__module__ = "linkscope.pipeline.runner"
_RunControls.__module__ = "linkscope.pipeline.runner"
_RunRequest.__module__ = "linkscope.pipeline.runner"
_ReadyPipeline.__module__ = "linkscope.pipeline.runner"
_RunRejected.__module__ = "linkscope.pipeline.runner"
_StageIncomplete.__module__ = "linkscope.pipeline.runner"
