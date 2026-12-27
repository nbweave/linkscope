# -*- coding: utf-8 -*-
"""competitor-approval admission policy for automatically discovered competitors.

Organic visibility rows are candidate evidence only. For a client-capable
source, auto discovery must terminate before any client or competitor subject
metrics are requested; only an explicit suitable set of three to six rivals may
cross that boundary.

The public ``collect()`` signature stays unchanged. Existing collector logic
still owns normalization, preflight, retry and provider failures. This module
owns only the approval decision; checkpoint serialization lives in
``linkscope.collect.approval_checkpoint``.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from linkscope.collect import engine as _engine
from linkscope.collect.approval_checkpoint import (
    CANDIDATE_CHECKPOINT_NAME as CANDIDATE_CHECKPOINT_NAME,
    CANDIDATE_CHECKPOINT_VERSION as CANDIDATE_CHECKPOINT_VERSION,
    build_checkpoint as _build_checkpoint,
    candidate_rows as _candidate_rows,
    checkpoint_path as _checkpoint_path,
    unlink_with_tmp as _unlink_with_tmp,
)
from linkscope.collect.models import CollectIncompleteError
from linkscope.pipeline.status import DiagnosticCode, ResultStatus

FAILURE_COMPETITOR_APPROVAL = "competitor_approval"


class _CandidateDiscoveryGuard:
    """Narrow guard around one client-capable source during auto discovery.

    This is deliberately not described as a transparent proxy. Python
    ``__getattr__`` delegation does not make an arbitrary wrapper identical to
    its delegate. The guard intercepts only the two methods required by the approval policy
    and delegates ordinary preflight/lifecycle attributes for one collection
    call.
    """

    def __init__(self, source: Any) -> None:
        self._source = source
        self.discovery_attempted = False
        self.discovery_completed = False
        self.candidates: list[Any] = []
        self.partial_fallback_blocked = False

    def organic_competitors(
        self,
        target: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Capture a completed candidate response, then stop before admission."""
        self.discovery_attempted = True
        rows = self._source.organic_competitors(target, *args, **kwargs)
        self.candidates = list(rows or ())
        self.discovery_completed = True
        raise _approval_stop(target)

    def domain_rating(self, target: str, *args: Any, **kwargs: Any) -> Any:
        """An auto-discovery guard never admits subject metrics.

        Partial provider responses can reach this seam after telemetry turns
        them into missing data. A future collector must also fail closed if it
        reaches the seam without attempting discovery at all.
        """
        self.partial_fallback_blocked = True
        raise _approval_stop(target)

    def __getattr__(self, name: str) -> Any:
        # Preflight and collection legitimately inspect source capabilities such
        # as row limits, unit plan, telemetry hooks and lifecycle methods. the approval policy
        # does not own those behaviors, so keep those reads on the real source.
        return getattr(self._source, name)


def _approval_stop(target: str) -> CollectIncompleteError:
    return CollectIncompleteError(
        target,
        "competitor_approval",
        "operator suitability approval required before subject collection",
        kind=FAILURE_COMPETITOR_APPROVAL,
    )


def collect_with_approval_gate(
    domain: str,
    competitors: Sequence[str] | None = None,
    settings: Mapping[str, Any] | None = None,
    *,
    source: Any = None,
    out_path: str | Path | None = None,
    run_id: str | None = None,
    ahrefs_date: date | str | None = None,
    domain_ages: Mapping[str, Any] | None = None,
    indexed_pages: Mapping[str, Any] | None = None,
    site_structure: Any = None,
    n_select: int | None = None,
    now: datetime | None = None,
) -> _engine.CollectResult:
    """Enforce competitor-approval while preserving the stable module-1 API."""
    form = _engine._as_mapping(settings)
    explicit = _explicit_competitor_values(competitors, form)
    client_capable = _requires_approval(source)
    checkpoint = _checkpoint_path(out_path)

    gated_auto = explicit is None and client_capable
    precheck = _prepare_approval_checkpoint(
        domain, explicit, client_capable, gated_auto, form, checkpoint, out_path, run_id,
    )
    if precheck is not None:
        return precheck

    # An explicitly empty CSV is auto mode, just like an empty sequence. Use
    # [] rather than None: None would fall back to a possibly unrelated list in
    # settings and silently turn an auto request into approved competitors.
    if isinstance(competitors, str) and explicit is None:
        competitors = []
    guard = _CandidateDiscoveryGuard(source) if gated_auto else None
    result = _engine._run_collection(
        domain,
        competitors,
        settings,
        source=guard if guard is not None else source,
        out_path=out_path,
        run_id=run_id,
        ahrefs_date=ahrefs_date,
        domain_ages=domain_ages,
        indexed_pages=indexed_pages,
        site_structure=site_structure,
        n_select=n_select,
        now=now,
    )

    return _finish_approval_discovery(
        result, guard, domain, checkpoint, out_path,
        settings=settings, ahrefs_date=ahrefs_date, now=now,
    )


def _base_input_validation_reached(domain: str, form: Mapping[str, Any]) -> bool:
    """Avoid changing historical error precedence before the approval gate.

    The direct facade should enforce competitor count only after the same cheap
    URL/settings validation the underlying collector performs before source
    admission. No provider or external operation occurs here.
    """
    client_host, _ = _engine.split_host(domain)
    if not client_host:
        return False
    try:
        _engine._build_settings(form)
    except _engine.CollectError:
        return False
    return True


def _insufficient_explicit_result(
    approved_hosts: Sequence[str],
    *,
    form: Mapping[str, Any],
    run_id: str | None,
) -> _engine.CollectResult:
    """Reject an explicit client approval set below the 3-domain floor."""
    run = run_id or str(form.get("run_id") or uuid.uuid4())
    scratch = _engine._Scratch()
    scratch.note(
        DiagnosticCode.INSUFFICIENT_COMPETITORS,
        subjects=list(approved_hosts),
        detail=(
            f"got {len(approved_hosts)}, approved client competitors require "
            f"{_engine.MIN_COMPETITORS}..{_engine.MAX_COMPETITORS}"
        ),
    )
    return _engine._failed(
        run_id=run,
        error=(
            f"approved competitors must contain {_engine.MIN_COMPETITORS}.."
            f"{_engine.MAX_COMPETITORS} unique domains; got {len(approved_hosts)}"
        ),
        scratch=scratch,
        failure=FAILURE_COMPETITOR_APPROVAL,
    )


def _withhold_boundary_change(
    result: _engine.CollectResult,
    out_path: str | Path | None,
) -> _engine.CollectResult:
    """Fail closed if a future collector invalidates the guarded boundary."""
    if out_path is not None:
        _unlink_with_tmp(Path(out_path))
    result.status = ResultStatus.FAILED
    result.document = None
    result.failure = FAILURE_COMPETITOR_APPROVAL
    result.error = (
        "competitor approval boundary changed unexpectedly; automatic collection withheld"
    )
    return result


def _explicit_competitor_values(
    competitors: Sequence[str] | None,
    form: Mapping[str, Any],
) -> list[str] | None:
    """Reuse collector decoding without advancing invalid-input error precedence."""
    value: Any = competitors if competitors is not None else form.get("competitors")
    if not isinstance(value, Sequence) or isinstance(value, bytes):
        return None
    return _engine._collection_competitor_values(competitors, form) or None


def _approved_hosts(domain: str, values: Sequence[str]) -> list[str]:
    client_host, _ = _engine.split_host(domain)
    return [
        host
        for host, _original in _engine._unique_hosts(values)
        if host != client_host
    ]


def _requires_approval(source: Any) -> bool:
    """Return whether an already-resolved source can feed client calculations.

    ``linkscope.modules.collect.collect`` intentionally does not resolve named source
    strings; the pipeline resolves them before entering this facade. Leave a
    bare string to the historical collector validation instead of letting the approval policy
    replace its source error with an unrelated competitor-approval outcome.
    """
    if source is None or isinstance(source, str):
        return False
    fixture_type = _engine._inputs.FixtureSource
    if isinstance(source, fixture_type):
        return bool(getattr(source, "is_live", False))
    return True


def _prepare_approval_checkpoint(
    domain: str, explicit: list[str] | None, client_capable: bool, gated_auto: bool,
    form: Mapping[str, Any], checkpoint: Path | None, out_path: str | Path | None,
    run_id: str | None,
) -> _engine.CollectResult | None:
    """Validate explicit approval and retire only the checkpoint it answers."""
    approved_hosts: list[str] | None = None
    explicit_precheck_ready = (
        explicit is not None
        and client_capable
        and _base_input_validation_reached(domain, form)
    )
    if explicit_precheck_ready:
        approved_hosts = _approved_hosts(domain, explicit or ())
        if len(approved_hosts) < _engine.MIN_COMPETITORS:
            # run_pipeline already rejects this before source construction. The
            # direct stable collect() facade must enforce the same admission
            # floor rather than spending subject units and merely emitting a
            # diagnostic afterwards.
            if out_path is not None:
                _unlink_with_tmp(Path(out_path))
            return _insufficient_explicit_result(
                approved_hosts,
                form=form,
                run_id=run_id,
            )

    if gated_auto:
        # A failed refresh must not leave a prior candidate pool looking current.
        if out_path is not None:
            _unlink_with_tmp(Path(out_path))
        if checkpoint is not None:
            _unlink_with_tmp(checkpoint)
    elif (
        explicit_precheck_ready
        and approved_hosts is not None
        and _engine.MIN_COMPETITORS <= len(approved_hosts) <= _engine.MAX_COMPETITORS
        and checkpoint is not None
    ):
        # A valid explicit approval set answers the pending operator task. Do
        # not consume it for an invalid (<3) or analysis-only (>6) list merely
        # because some competitor text happened to be supplied.
        _unlink_with_tmp(checkpoint)

    return None


def _finish_approval_discovery(
    result: _engine.CollectResult, guard: _CandidateDiscoveryGuard | None,
    domain: str, checkpoint: Path | None, out_path: str | Path | None, *,
    settings: Mapping[str, Any] | None, ahrefs_date: date | str | None, now: datetime | None,
) -> _engine.CollectResult:
    """Publish candidate evidence before removing the synthetic admission log entry."""
    if guard is not None and result.failure == FAILURE_COMPETITOR_APPROVAL:
        if not guard.discovery_attempted or result.document is not None:
            return _withhold_boundary_change(result, out_path)

        candidates = _candidate_rows(guard.candidates, domain)
        checkpoint_doc = _build_checkpoint(
            result.run_id,
            domain,
            candidates,
            response_complete=guard.discovery_completed,
            settings=settings,
            ahrefs_date=ahrefs_date,
            now=now,
        )
        if checkpoint is not None:
            _engine._write_json(checkpoint, checkpoint_doc)

        # Only the partial-data fallback reaches telemetry.fetch for the
        # synthetic admission call, so remove exactly that non-provider entry.
        if guard.partial_fallback_blocked:
            if not result.call_log or result.call_log[-1].get("call") != "domain_rating":
                return _withhold_boundary_change(result, out_path)
            result.call_log.pop()

        hosts = ", ".join(row["domain"] for row in candidates) or "<none>"
        location = f"; review {checkpoint.name}" if checkpoint is not None else ""
        completeness = (
            "candidate response completed"
            if guard.discovery_completed
            else "candidate response returned partial/unavailable data"
        )
        result.error = (
            "automatic competitor candidates require operator suitability approval "
            "before subject collection"
            f"{location}; {completeness}; discovered: {hosts}; rerun with 3..6 "
            "approved competitors supplied explicitly (new outdir or --force in "
            "the pipeline)"
        )
        return result

    if guard is not None and guard.discovery_attempted and result.document is not None:
        # Defensive postcondition: a future collector change must never convert
        # auto-discovered candidates into raw.json by accidentally swallowing the
        # typed approval stop.
        return _withhold_boundary_change(result, out_path)

    # Fatal provider failures inside organic_competitors keep their original
    # provider semantics and do not create an approval checkpoint.
    return result
