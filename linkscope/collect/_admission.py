"""Launch admission, preflight evidence and ordered subject selection.

Settings normalization remains in inputs. This module decides whether those
inputs admit a source and a cohort; it neither schedules workers nor publishes
profiles, and it does not implement source transport or budget accounting.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Sequence

from linkscope.budget.gate import _PreflightEvidence, _evaluate_collect_preflight_evidence
from linkscope.collect import inputs
from linkscope.collect.constants import (
    FAILURE_CREDENTIALS, FAILURE_EMPTY_URL, FAILURE_PREFLIGHT, MISSING,
)
from linkscope.collect.models import (
    CollectError, CollectIncompleteError, CollectResult, CollectSourceError,
    Scratch, _AdmittedSource, _CollectionLaunch, _SelectedSubjects,
)
from linkscope.collect.serialization import failed
from linkscope.pipeline.status import DiagnosticCode
from linkscope.sources.base import MetricSource, PreflightRefused


def collection_depths(
    form: Mapping[str, Any], specifications: Sequence[tuple[str, int, int]],
) -> tuple[int, int, int]:
    limits = []
    for name, default, cap in specifications:
        value = inputs._positive_int_capped(form.get(name) or default, name, cap)
        limits.append(default if value < 1 else value)
    return tuple(limits)


def prepare_collection_launch(
    domain: str, settings: Mapping[str, Any] | None, *, run_id: str | None,
    ahrefs_date: date | str | None, now: datetime | None,
    domain_ages: Mapping[str, Any] | None, indexed_pages: Mapping[str, Any] | None,
    site_structure: Any, scratch: Scratch,
    mapping: Callable[[Any], Mapping[str, Any]], split: Callable[[str], tuple[str, str]],
    settings_snapshot: Callable[..., dict[str, Any]],
    depths: Callable[[Mapping[str, Any]], tuple[int, int, int]],
) -> _CollectionLaunch | CollectResult:
    form = mapping(settings)
    run = run_id or str(form.get("run_id") or uuid.uuid4())
    clock = now or datetime.now(timezone.utc)
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=timezone.utc)
    produced_at = clock.isoformat().replace("+00:00", "Z")
    if isinstance(ahrefs_date, date):
        on = ahrefs_date
    elif isinstance(ahrefs_date, str) and ahrefs_date:
        on = date.fromisoformat(ahrefs_date[:10])
    else:
        on = clock.date()
    year_ago = on - timedelta(days=365)

    client_host, client_input = split(domain)
    if not client_host:
        return failed(run_id=run, error="client URL is empty", failure=FAILURE_EMPTY_URL)
    try:
        snap = settings_snapshot(form)
        sample_limit, top_pages_limit, organic_keywords_limit = depths(form)
    except CollectError as exc:
        return failed(run_id=run, error=str(exc), scratch=scratch)
    country = snap["geography"].get("country_code")
    country_param = str(country).lower() if country else ""
    ages_store = domain_ages if domain_ages is not None else form.get("domain_ages")
    index_store = indexed_pages if indexed_pages is not None else form.get("indexed_pages")
    structure_in = site_structure if site_structure is not None else form.get("site_structure")
    return _CollectionLaunch(
        form, run, produced_at, on, year_ago, client_host, client_input, snap,
        sample_limit, top_pages_limit, organic_keywords_limit, country_param,
        ages_store, index_store, structure_in,
    )


def collection_competitor_values(
    competitors: Sequence[str] | None, form: Mapping[str, Any],
) -> list[str] | None:
    if competitors is None:
        raw_comp = form.get("competitors")
        if isinstance(raw_comp, str):
            supplied: list[str] | None = [
                part.strip() for part in raw_comp.split(",") if part.strip()
            ]
        elif isinstance(raw_comp, Sequence):
            supplied = [str(item) for item in raw_comp]
        else:
            supplied = None
        if supplied == []:
            supplied = None
    elif isinstance(competitors, str):
        supplied = [part.strip() for part in competitors.split(",") if part.strip()]
    else:
        supplied = [str(item) for item in competitors]
        if supplied == []:
            supplied = None
    return supplied


def unique_hosts(
    raw_items: Sequence[str], *, split: Callable[[str], tuple[str, str]],
) -> list[tuple[str, str]]:
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for item in raw_items:
        host, original = split(str(item))
        if not host or host in seen:
            continue
        seen.add(host)
        out.append((host, original))
    return out


def int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def required_source_inputs(
    launch: _CollectionLaunch, source: Any, supplied: list[str] | None, scratch: Scratch,
) -> CollectResult | None:
    source_requires_country = source is not None and (
        not isinstance(source, inputs.FixtureSource)
        or bool(getattr(source, "is_live", False))
    )
    if not launch.country_param and (supplied is None or source_requires_country):
        return failed(
            run_id=launch.run,
            error=(
                "country is required for live sources or automatic "
                "competitor selection"
            ),
            scratch=scratch,
        )
    if source_requires_country:
        missing_depths = [
            name
            for name in (
                "backlink_sample_limit", "top_pages_limit", "organic_keywords_limit",
            )
            if launch.form.get(name) is None
        ]
        if missing_depths:
            return failed(
                run_id=launch.run,
                error=(
                    "explicit depth is required for live sources: "
                    + ", ".join(missing_depths)
                ),
                scratch=scratch,
            )
    return None


def preflight_override_evidence(
    gate_fn: Any, source: MetricSource, n_planned: int, *,
    on: date, remaining: int | None, dept_daily_use: float, policy: str,
    sample_limit: int, auto_selection: bool, top_pages_limit: int,
    organic_keywords_limit: int,
) -> _PreflightEvidence:
    try:
        gate = gate_fn(
            source, n_planned, today=on, remaining=remaining,
            dept_daily_use=dept_daily_use, unknown_policy=policy,
            backlink_sample_limit=sample_limit, auto_selection=auto_selection,
            top_pages_limit=top_pages_limit, organic_keywords_limit=organic_keywords_limit,
        )
    except PreflightRefused as exc:
        result = exc.result
        return _PreflightEvidence(
            allowed=False, reason=result.reason, needed=result.needed,
            remaining_after_dept=result.remaining_after_dept,
            n_estimated=result.n_competitors, unknown=False, skipped=False,
            message=str(exc), operator_ceiling=remaining, effective=result.balance,
            refusal=exc,
        )
    return _PreflightEvidence(
        allowed=gate.allowed, reason=gate.reason, needed=gate.needed,
        remaining_after_dept=gate.remaining_after_dept, n_estimated=gate.n_estimated,
        unknown=gate.unknown, skipped=gate.skipped, message=gate.message,
        operator_ceiling=remaining,
    )


def preflight_evidence_for_run(
    source: MetricSource, n_planned: int, *,
    on: date, remaining: int | None, dept_daily_use: float, policy: str,
    sample_limit: int, auto_selection: bool, top_pages_limit: int,
    organic_keywords_limit: int, gate_fn: Any, default_gate: Any,
) -> _PreflightEvidence:
    kwargs = {
        "on": on,
        "remaining": remaining,
        "dept_daily_use": dept_daily_use,
        "policy": policy,
        "sample_limit": sample_limit,
        "auto_selection": auto_selection,
        "top_pages_limit": top_pages_limit,
        "organic_keywords_limit": organic_keywords_limit,
    }
    if gate_fn is not None and gate_fn is not default_gate:
        return preflight_override_evidence(gate_fn, source, n_planned, **kwargs)
    return _evaluate_collect_preflight_evidence(
        source, n_planned, today=on, remaining=remaining,
        dept_daily_use=dept_daily_use, unknown_policy=policy,
        backlink_sample_limit=sample_limit, auto_selection=auto_selection,
        top_pages_limit=top_pages_limit, organic_keywords_limit=organic_keywords_limit,
    )


def append_preflight_evidence(
    scratch: Scratch, evidence: _PreflightEvidence, dept_daily_use: float,
) -> None:
    scratch.call_log.append(
        {
            "kind": "preflight",
            "subject": "preflight",
            "call": "preflight",
            "allowed": evidence.allowed,
            "reason": evidence.reason,
            "message": evidence.message,
            "operator_ceiling": evidence.operator_ceiling,
            "measured": evidence.measured,
            "effective": evidence.effective,
            "remaining_after_dept": evidence.remaining_after_dept,
            "needed": evidence.needed,
            "dept_daily_use": dept_daily_use,
            "unknown": evidence.unknown,
            "skipped": evidence.skipped,
        }
    )
    from linkscope.sources._safe_diagnostics import balance_diagnostic

    diagnostic = balance_diagnostic(evidence.measurement_diagnostic)
    if diagnostic is not None:
        scratch.call_log[-1]["measurement_diagnostic"] = diagnostic


def enforce_preflight(scratch: Scratch, evidence: _PreflightEvidence) -> None:
    if evidence.refusal is not None:
        scratch.note(DiagnosticCode.API_PARTIAL_DATA, subjects=[], detail=evidence.message)
        raise evidence.refusal
    if not evidence.allowed:
        scratch.note(DiagnosticCode.API_PARTIAL_DATA, subjects=[], detail=evidence.message)
        raise CollectSourceError(f"preflight refused ({evidence.reason}): {evidence.message}")
    if evidence.unknown and not evidence.skipped:
        scratch.note(DiagnosticCode.API_PARTIAL_DATA, subjects=[], detail=evidence.message)


def run_collect_preflight(
    source: MetricSource, n_planned: int, form: Mapping[str, Any], on: date,
    scratch: Scratch, *, sample_limit: int, auto_selection: bool,
    top_pages_limit: int, organic_keywords_limit: int,
    evidence_for_run: Callable[..., _PreflightEvidence],
) -> None:
    """TZ 4.4: do not start paid calls when the remaining balance is not enough."""
    raw_policy = str(form.get("preflight_unknown") or form.get("preflight") or "warn")
    policy = "refuse" if raw_policy in {"require", "refuse_unknown"} else raw_policy
    if policy not in {"warn", "refuse", "skip"}:
        policy = "warn"
    remaining = int_or_none(form.get("remaining_units", form.get("ahrefs_remaining")))
    # Default 0: 5750 is one observation and does not enter the gate by itself.
    dept = form.get("dept_daily_use", 0)
    try:
        dept_f = float(dept)
    except (TypeError, ValueError):
        dept_f = 0.0
    evidence = evidence_for_run(
        source, n_planned, on=on, remaining=remaining, dept_daily_use=dept_f,
        policy=policy, sample_limit=sample_limit, auto_selection=auto_selection,
        top_pages_limit=top_pages_limit, organic_keywords_limit=organic_keywords_limit,
    )
    append_preflight_evidence(scratch, evidence, dept_f)
    enforce_preflight(scratch, evidence)


def admit_collection_source(
    launch: _CollectionLaunch, source: Any, competitors: Sequence[str] | None,
    n_select: int | None, scratch: Scratch, *, resolve: Callable[[Any], MetricSource],
    minimum: Callable[[], int], preflight: Callable[..., None],
) -> _AdmittedSource | CollectResult:
    supplied = collection_competitor_values(competitors, launch.form)
    missing = required_source_inputs(launch, source, supplied, scratch)
    if missing is not None:
        return missing
    try:
        resolved = resolve(source)
    except CollectSourceError as exc:
        return failed(run_id=launch.run, error=str(exc), scratch=scratch)
    if n_select is None:
        raw_n = launch.form.get("n_competitors", launch.form.get("n_select"))
        n_select = int(raw_n) if raw_n is not None else minimum()
    # Organic selection is paid too, so preflight precedes it.
    n_planned = len(supplied) if supplied is not None else max(1, n_select)
    try:
        preflight(
            resolved, n_planned, launch.form, launch.on, scratch,
            sample_limit=launch.sample_limit, auto_selection=supplied is None,
            top_pages_limit=launch.top_pages_limit,
            organic_keywords_limit=launch.organic_keywords_limit,
        )
    except (PreflightRefused, CollectSourceError) as exc:
        return failed(
            run_id=launch.run, error=str(exc), scratch=scratch, failure=FAILURE_PREFLIGHT,
        )
    return _AdmittedSource(resolved, supplied, n_select)


def auto_select(
    source: MetricSource, client: str, on: date, country: str,
    n_select: int, scratch: Scratch, *, fetch: Callable[..., Any],
    map_candidate: Callable[..., dict[str, Any] | None], limit: Callable[[], int],
) -> tuple[list[tuple[str, str]], list[dict[str, Any]]]:
    raw = fetch(
        scratch, client, "organic_competitors",
        lambda: source.organic_competitors(client, country=country, on=on, limit=limit()),
    )
    rows = () if raw is MISSING else raw
    candidates: list[dict[str, Any]] = []
    selected: list[tuple[str, str]] = []
    seen: set[str] = set()
    for row in rows:
        mapped = map_candidate(row)
        if mapped is None:
            scratch.partial(client, "organic-competitors row dropped")
            continue
        if mapped["domain"] == client:
            continue
        candidates.append(mapped)
        if mapped["domain"] in seen:
            continue
        if len(selected) < n_select:
            seen.add(mapped["domain"])
            selected.append((mapped["domain"], mapped["domain"]))
    return selected, candidates


def select_collection_subjects(
    launch: _CollectionLaunch, admitted: _AdmittedSource, scratch: Scratch, *,
    automatic: Callable[..., Any], unique: Callable[..., list[tuple[str, str]]],
    minimum: Callable[[], int], maximum: Callable[[], int],
) -> _SelectedSubjects | CollectResult:
    candidate_rows: list[dict[str, Any]] = []
    selection = "client_list"
    try:
        if admitted.supplied is None:
            selection = "auto_visibility"
            chosen, candidate_rows = automatic(
                admitted.source, launch.client_host, launch.on,
                launch.country_param, max(1, admitted.n_select), scratch,
            )
        else:
            chosen = [
                pair for pair in unique(admitted.supplied) if pair[0] != launch.client_host
            ]
    except CollectIncompleteError as exc:
        return failed(run_id=launch.run, error=str(exc), scratch=scratch, failure=exc.kind)
    except CollectSourceError as exc:
        return failed(
            run_id=launch.run, error=str(exc), scratch=scratch, failure=FAILURE_CREDENTIALS,
        )
    n = len(chosen)
    if n < minimum():
        scratch.note(
            DiagnosticCode.INSUFFICIENT_COMPETITORS,
            subjects=[host for host, _ in chosen],
            detail=f"got {n}, calibration is {minimum()}..{maximum()}",
        )
    if n > maximum():
        scratch.note(
            DiagnosticCode.OUTSIDE_CALIBRATION_RANGE,
            subjects=[host for host, _ in chosen],
            detail=f"got {n}, calibration max is {maximum()}; collecting all",
        )
    return _SelectedSubjects(admitted.source, chosen, candidate_rows, selection)
