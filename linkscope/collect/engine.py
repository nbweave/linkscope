# -*- coding: utf-8 -*-
"""Collection lifecycle and compatibility seams behind linkscope.modules.collect.

Admission, subject work, wave acceptance, exact-G, enrichment and publication
have separate owners. This module keeps the historical import paths and binds
only the runtime operations that those owners actually need. No phase imports
this coordinator or receives its globals as a service namespace.
"""

from __future__ import annotations

import math as math
import uuid as uuid
from contextlib import ExitStack as _ExitStack
from dataclasses import dataclass as _dataclass  # noqa: F401
from datetime import date, datetime
from datetime import timedelta as timedelta, timezone as timezone
from pathlib import Path
from threading import Event as _Event
from typing import Any, Callable, Mapping, Sequence

from linkscope.budget.gate import (
    _PreflightEvidence,
    _evaluate_collect_preflight_evidence as _evaluate_collect_preflight_evidence,
    evaluate_collect_preflight,
)
from linkscope.collect import _admission, _exact, _projection, _subjects, _wave
from linkscope.collect import constants as _collection_constants
from linkscope.collect import enrichment as _enrichment
from linkscope.collect import inputs as _inputs
from linkscope.collect import serialization as _serialization
from linkscope.collect import telemetry as _telemetry
from linkscope.collect.models import (
    CollectError as _ModelCollectError,
    CollectIncompleteError as _ModelCollectIncompleteError,
    CollectResult as _ModelCollectResult,
    CollectSourceError as _ModelCollectSourceError,
    Scratch as _ModelScratch,
    _AcceptedWave as _AcceptedWave,
    _AdmittedSource as _AdmittedSource,
    _AuxiliaryInputs,
    _CollectionLaunch as _CollectionLaunch,
    _PRELOADED_UNSET as _PRELOADED_UNSET,
    _SelectedSubjects as _SelectedSubjects,
    _SubjectInputs,
    _SubjectJob as _SubjectJob,
    _SubjectOutcome as _SubjectOutcome,
)
from linkscope.constants import (
    MAX_COMPETITORS,
    MIN_COMPETITORS,
    MVP_CLASSIFICATION_SAMPLE_LIMIT,
    MVP_ORGANIC_KEYWORDS_LIMIT,
    MVP_TOP_PAGES_LIMIT,
)
from linkscope.modules.rdap import lookup_domain_age
from linkscope.modules.structure import discover_structure
from linkscope.pipeline import donor_read_hook as _donor_read_hook
from linkscope.pipeline.concurrency import (
    ConcurrentWorkCancelled as _ConcurrentWorkCancelled,  # noqa: F401
    ordered_parallel_map as _ordered_parallel_map,
)
from linkscope.pipeline.deadline import DeadlineExceeded as _DeadlineExceeded  # noqa: F401
from linkscope.pipeline.deadline import current_deadline as _current_deadline
from linkscope.pipeline.status import DiagnosticCode as DiagnosticCode
from linkscope.sources.base import (
    CLASSIFICATION_FIELDS,
    AnchorRow as AnchorRow,
    ClassificationBacklink,
    DofollowSample as DofollowSample,
    ExactNonSpamRefdomains,
    HomepageUrlRating as HomepageUrlRating,
    MetricSource,
    OrganicCompetitor,
    OrganicKeyword as OrganicKeyword,
    PreflightRefused as PreflightRefused,
    SourceError as _SourceError,
    TopPage as TopPage,
    build_dofollow_sample,
    normalize_host,
)

SCHEMA_VERSION = _collection_constants.SCHEMA_VERSION
_DEFAULT_EVALUATE_COLLECT_PREFLIGHT = evaluate_collect_preflight
ORGANIC_KEYWORDS_LIMIT = _collection_constants.ORGANIC_KEYWORDS_LIMIT
ORGANIC_COMPETITORS_LIMIT = _collection_constants.ORGANIC_COMPETITORS_LIMIT
BACKLINK_SAMPLE_LIMIT = _collection_constants.BACKLINK_SAMPLE_LIMIT
ANCHORS_LIMIT = _collection_constants.ANCHORS_LIMIT
TOP_PAGES_LIMIT = _collection_constants.TOP_PAGES_LIMIT
AHREFS_LINK_TYPES = _collection_constants.AHREFS_LINK_TYPES
SOLD_LINK_TYPES = _collection_constants.SOLD_LINK_TYPES
CURRENCIES = _collection_constants.CURRENCIES
VERTICALS = _collection_constants.VERTICALS
AGE_SOURCES = _collection_constants.AGE_SOURCES
INDEX_SOURCES = _collection_constants.INDEX_SOURCES
STRUCTURE_SOURCES = _collection_constants.STRUCTURE_SOURCES
SELECTION_MODES = _collection_constants.SELECTION_MODES
FAILURE_EMPTY_URL = _collection_constants.FAILURE_EMPTY_URL
FAILURE_PREFLIGHT = _collection_constants.FAILURE_PREFLIGHT
FAILURE_CREDENTIALS = _collection_constants.FAILURE_CREDENTIALS
FAILURE_RATE_LIMIT = _collection_constants.FAILURE_RATE_LIMIT
FAILURE_INCOMPLETE = _collection_constants.FAILURE_INCOMPLETE
_MISSING = _collection_constants.MISSING


def _bind_facade_runtime(bindings: Mapping[str, Any]) -> None:
    """Use the facade's current public bindings for one call.

    The former single module let tests and operators replace public limits and
    optional hooks at runtime. The stable facade keeps that behavior while
    this implementation is split out. Normal production calls only bind the
    same objects already imported here.
    """
    for name, value in bindings.items():
        globals()[name] = value
    for name in (
        "CURRENCIES", "FixtureSource", "MetricSource", "SOLD_LINK_TYPES",
        "VERTICALS", "normalize_host",
    ):
        if name in bindings:
            setattr(_inputs, name, bindings[name])


CollectError = _ModelCollectError
CollectSourceError = _ModelCollectSourceError
CollectIncompleteError = _ModelCollectIncompleteError
CollectResult = _ModelCollectResult
_Scratch = _ModelScratch

resolve_source = _inputs.resolve_source
is_empty_or_invalid_url = _inputs.is_empty_or_invalid_url
split_host = _inputs.split_host
_as_mapping = _inputs.as_mapping
_build_settings = _inputs.build_settings
_fetch = _telemetry.fetch
_merge_scratch = _telemetry.merge_scratch
_status_for = _serialization.status_for
# This is an identity-preserving alias, not a writer wrapper.
_write_json = _serialization.write_json
_failed = _serialization.failed


@_exact.collection_invocation()
def _run_collection(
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
) -> CollectResult:
    """Collect raw.json for one launch. Never sys.exit, never open paid APIs.

    `source` is a MetricSource. If omitted, FixtureSource is used.
    Domain age, indexed pages and site structure are injected when given.
    Without a transport they stay unavailable, as before.
    """
    scratch = _Scratch()
    launch = _prepare_collection_launch(
        domain, settings, run_id=run_id, ahrefs_date=ahrefs_date, now=now,
        domain_ages=domain_ages, indexed_pages=indexed_pages,
        site_structure=site_structure, scratch=scratch,
    )
    if isinstance(launch, CollectResult):
        return launch
    admitted = _admit_collection_source(launch, source, competitors, n_select, scratch)
    if isinstance(admitted, CollectResult):
        return admitted
    # Renew exact authority only after the existing preflight accepted this
    # launch, and before paid selection. This optional capability does not add
    # a lifecycle requirement to third-party MetricSource implementations.
    with _ExitStack() as scopes:
        exact_scope = getattr(admitted.source, "_exact_run_scope", None)
        if callable(exact_scope):
            n_planned = (
                len(admitted.supplied)
                if admitted.supplied is not None else max(1, admitted.n_select)
            )
            try:
                scopes.enter_context(exact_scope(on=launch.on, subjects=n_planned + 1))
            except _SourceError as exc:
                return _failed(
                    run_id=launch.run, error=str(exc), scratch=scratch,
                    failure=FAILURE_INCOMPLETE,
                )
        # Only scope-entry refusal is normalized above. Existing exceptions,
        # cancellation and publication errors retain their original contracts;
        # ExitStack closes run-scoped evidence on every exit, without counters.
        selected = _select_collection_subjects(launch, admitted, scratch)
        if isinstance(selected, CollectResult):
            return selected
        wave = _run_collection_subject_wave(launch, selected, scratch)
        if isinstance(wave, CollectResult):
            return wave
        exact_failure = _run_exact_nonspam_phase(
            selected.source, wave.profiles, on=launch.on, year_ago=launch.year_ago,
            scratch=scratch, commit_telemetry=wave.commit_telemetry,
            aux_session=wave.aux_session, run_id=launch.run,
        )
        if exact_failure is not None:
            return exact_failure
        _enrich_collection_profiles(launch, wave, scratch)
        return _publish_collection(launch, selected, wave, scratch, out_path)


# Compatibility adapters below preserve old signatures. Suppliers resolve the
# facade binding when used, not when an earlier phase or worker is prepared.
_optional_number = _projection.optional_number
_map_top_page = _projection.map_top_page
_map_dofollow = _projection.map_dofollow
_map_keyword = _projection.map_keyword
_map_anchor = _projection.map_anchor
_homepage_metric = _projection.homepage_metric
_note_subject_partials = _subjects.note_subject_partials
_years_between = _enrichment.years_between
_parse_numeric_age = _enrichment.parse_numeric_age
_parse_iso_date = _enrichment.parse_iso_date
_parse_count_val = _enrichment.parse_count_val
_lookup_injected = _enrichment.lookup_injected
_int_or_none = _admission.int_or_none
_collection_competitor_values = _admission.collection_competitor_values
_required_source_inputs = _admission.required_source_inputs
_preflight_override_evidence = _admission.preflight_override_evidence
_append_preflight_evidence = _admission.append_preflight_evidence
_enforce_preflight = _admission.enforce_preflight
_is_cancelled_outcome = _wave.is_cancelled_outcome
_failed_aux = _wave.failed_aux
_apply_exact_metric = _exact.apply_exact_metric
_admit_exact_nonspam_aggregate = _exact.admit_exact_nonspam_aggregate
_admit_exact_cohort = _exact.admit_exact_cohort


def _unique_classification_rows(
    rows: Sequence[ClassificationBacklink],
) -> tuple[ClassificationBacklink, ...]:
    return _projection.unique_classification_rows(rows, normalize=lambda value: normalize_host(value))


def _classification_sample_rows(
    raw: Any, *, requested: int, subject: str, scratch: _Scratch,
) -> tuple[ClassificationBacklink, ...]:
    return _subjects.classification_sample_rows(
        raw, requested=requested, subject=subject, scratch=scratch,
        normalize=lambda value: normalize_host(value),
    )


def _map_candidate(row: OrganicCompetitor) -> dict[str, Any] | None:
    return _projection.map_candidate(row, normalize=lambda value: normalize_host(value))


def _subject_bindings() -> _subjects._SubjectBindings:
    return _subjects._SubjectBindings(
        fetch=lambda *args, **kwargs: _fetch(*args, **kwargs),
        normalize=lambda value: normalize_host(value),
        build_sample=lambda *args, **kwargs: build_dofollow_sample(*args, **kwargs),
        classification_fields=lambda: CLASSIFICATION_FIELDS,
        link_types=lambda: AHREFS_LINK_TYPES,
        selection_modes=lambda: SELECTION_MODES,
    )


def _subject_dofollow(
    source: MetricSource, class_rows: Sequence[ClassificationBacklink],
    domain: str, sample_limit: int, scratch: _Scratch,
) -> dict[str, Any]:
    return _subjects.subject_dofollow(
        source, class_rows, domain, sample_limit, scratch,
        fetch=lambda *args, **kwargs: _fetch(*args, **kwargs),
        build_sample=lambda *args, **kwargs: build_dofollow_sample(*args, **kwargs),
    )


def _collect_subject(
    source: MetricSource, domain: str, input_host: str, *, on: date, year_ago: date,
    scratch: _Scratch, selection: str | None, is_client: bool, sample_limit: int,
    top_pages_limit: int, preloaded_domain_rating: Any = _PRELOADED_UNSET,
) -> dict[str, Any]:
    return _subjects.collect_subject(
        source, domain, input_host, on=on, year_ago=year_ago, scratch=scratch,
        selection=selection, is_client=is_client, sample_limit=sample_limit,
        top_pages_limit=top_pages_limit, preloaded_domain_rating=preloaded_domain_rating,
        bindings=_subject_bindings(),
    )


def _collect_client_extensions(
    source: MetricSource, profile: dict[str, Any], domain: str, *,
    country: str, on: date, scratch: _Scratch, organic_keywords_limit: int,
) -> None:
    _subjects.collect_client_extensions(
        source, profile, domain, country=country, on=on, scratch=scratch,
        organic_keywords_limit=organic_keywords_limit,
        fetch=lambda *args, **kwargs: _fetch(*args, **kwargs), anchors_limit=lambda: ANCHORS_LIMIT,
    )


def _collect_subject_job(
    source: MetricSource, job: _SubjectJob, *, on: date, year_ago: date,
    country: str, sample_limit: int, top_pages_limit: int, organic_keywords_limit: int,
    subject_rows: Callable[..., None] | None = None,
) -> _SubjectOutcome:
    delivery = {} if subject_rows is None else {"subject_rows": subject_rows}
    return _subjects.collect_subject_job(
        source, job, on=on, year_ago=year_ago, country=country, sample_limit=sample_limit,
        top_pages_limit=top_pages_limit, organic_keywords_limit=organic_keywords_limit,
        collect=lambda *args, **kwargs: _collect_subject(*args, **kwargs),
        extend_client=lambda *args, **kwargs: _collect_client_extensions(*args, **kwargs),
        **delivery,
    )


def _collect_subjects(
    source: MetricSource, jobs: Sequence[_SubjectJob], *, on: date, year_ago: date,
    country: str, sample_limit: int, top_pages_limit: int, organic_keywords_limit: int,
    abort_event: _Event | None = None, subject_rows: Callable[..., None] | None = None,
) -> list[_SubjectOutcome]:
    # The offer travels in the worker closure, never through a worker's context.
    delivery = {} if subject_rows is None else {"subject_rows": subject_rows}
    return _wave.collect_subjects(
        source, jobs,
        worker=lambda job: _collect_subject_job(
            source, job, on=on, year_ago=year_ago, country=country, sample_limit=sample_limit,
            top_pages_limit=top_pages_limit, organic_keywords_limit=organic_keywords_limit,
            **delivery,
        ),
        current_deadline=lambda: _current_deadline(),
        parallel_map=lambda *args, **kwargs: _ordered_parallel_map(*args, **kwargs),
        abort_event=abort_event,
    )


def _normalize_domain_age(injected: Any, today: date) -> dict[str, Any] | None:
    return _enrichment.normalize_domain_age(injected, today, sources=lambda: AGE_SOURCES)


def _apply_domain_age(
    profile: dict[str, Any], injected: Any, today: date, scratch: _Scratch,
) -> None:
    _enrichment.apply_domain_age(profile, injected, today, scratch, sources=lambda: AGE_SOURCES)


def _normalize_indexed_pages(injected: Any, captured_at: str) -> dict[str, Any] | None:
    return _enrichment.normalize_indexed_pages(injected, captured_at, sources=lambda: INDEX_SOURCES)


def _apply_indexed_pages(
    profile: dict[str, Any], injected: Any, captured_at: str, scratch: _Scratch,
) -> None:
    _enrichment.apply_indexed_pages(
        profile, injected, captured_at, scratch, sources=lambda: INDEX_SOURCES,
    )


def _unique_hosts(raw_items: Sequence[str]) -> list[tuple[str, str]]:
    return _admission.unique_hosts(raw_items, split=lambda value: split_host(value))


def _auto_select(
    source: MetricSource, client: str, on: date, country: str,
    n_select: int, scratch: _Scratch,
) -> tuple[list[tuple[str, str]], list[dict[str, Any]]]:
    return _admission.auto_select(
        source, client, on, country, n_select, scratch,
        fetch=lambda *args, **kwargs: _fetch(*args, **kwargs),
        map_candidate=lambda row: _map_candidate(row), limit=lambda: ORGANIC_COMPETITORS_LIMIT,
    )


def _preflight_evidence_for_run(
    source: MetricSource, n_planned: int, *, on: date, remaining: int | None,
    dept_daily_use: float, policy: str, sample_limit: int, auto_selection: bool,
    top_pages_limit: int, organic_keywords_limit: int,
) -> _PreflightEvidence:
    return _admission.preflight_evidence_for_run(
        source, n_planned, on=on, remaining=remaining, dept_daily_use=dept_daily_use,
        policy=policy, sample_limit=sample_limit, auto_selection=auto_selection,
        top_pages_limit=top_pages_limit, organic_keywords_limit=organic_keywords_limit,
        gate_fn=globals().get("evaluate_collect_preflight"),
        default_gate=_DEFAULT_EVALUATE_COLLECT_PREFLIGHT,
    )


def _run_collect_preflight(
    source: MetricSource, n_planned: int, form: Mapping[str, Any], on: date,
    scratch: _Scratch, *, sample_limit: int, auto_selection: bool,
    top_pages_limit: int, organic_keywords_limit: int,
) -> None:
    _admission.run_collect_preflight(
        source, n_planned, form, on, scratch, sample_limit=sample_limit,
        auto_selection=auto_selection, top_pages_limit=top_pages_limit,
        organic_keywords_limit=organic_keywords_limit,
        evidence_for_run=lambda *args, **kwargs: _preflight_evidence_for_run(*args, **kwargs),
    )


def _collection_depths(form: Mapping[str, Any]) -> tuple[int, int, int]:
    return _admission.collection_depths(form, (
        ("backlink_sample_limit", BACKLINK_SAMPLE_LIMIT, MVP_CLASSIFICATION_SAMPLE_LIMIT),
        ("top_pages_limit", TOP_PAGES_LIMIT, MVP_TOP_PAGES_LIMIT),
        ("organic_keywords_limit", ORGANIC_KEYWORDS_LIMIT, MVP_ORGANIC_KEYWORDS_LIMIT),
    ))


def _prepare_collection_launch(
    domain: str, settings: Mapping[str, Any] | None, *, run_id: str | None,
    ahrefs_date: date | str | None, now: datetime | None,
    domain_ages: Mapping[str, Any] | None, indexed_pages: Mapping[str, Any] | None,
    site_structure: Any, scratch: _Scratch,
) -> _CollectionLaunch | CollectResult:
    return _admission.prepare_collection_launch(
        domain, settings, run_id=run_id, ahrefs_date=ahrefs_date, now=now,
        domain_ages=domain_ages, indexed_pages=indexed_pages,
        site_structure=site_structure, scratch=scratch,
        mapping=lambda value: _as_mapping(value), split=lambda value: split_host(value),
        settings_snapshot=lambda form: _build_settings(form),
        depths=lambda form: _collection_depths(form),
    )


def _admit_collection_source(
    launch: _CollectionLaunch, source: Any, competitors: Sequence[str] | None,
    n_select: int | None, scratch: _Scratch,
) -> _AdmittedSource | CollectResult:
    return _admission.admit_collection_source(
        launch, source, competitors, n_select, scratch,
        resolve=lambda value: resolve_source(value), minimum=lambda: MIN_COMPETITORS,
        preflight=lambda *args, **kwargs: _run_collect_preflight(*args, **kwargs),
    )


def _select_collection_subjects(
    launch: _CollectionLaunch, admitted: _AdmittedSource, scratch: _Scratch,
) -> _SelectedSubjects | CollectResult:
    return _admission.select_collection_subjects(
        launch, admitted, scratch, automatic=lambda *args, **kwargs: _auto_select(*args, **kwargs),
        unique=lambda values: _unique_hosts(values),
        minimum=lambda: MIN_COMPETITORS, maximum=lambda: MAX_COMPETITORS,
    )


def _collection_transports(form: Mapping[str, Any]) -> tuple[Any, Any]:
    return form.get("rdap_transport"), form.get("structure_transport")


def _auxiliary_inputs(launch: _CollectionLaunch) -> _AuxiliaryInputs:
    rdap_transport, structure_transport = _collection_transports(launch.form)
    return _AuxiliaryInputs(
        launch.ages_store, launch.structure_in, rdap_transport, structure_transport,
    )


def _run_collection_subject_wave(
    launch: _CollectionLaunch, selected: _SelectedSubjects, scratch: _Scratch,
) -> _AcceptedWave | CollectResult:
    # Read once in the coordinator; with no listener every call is the base's.
    listener = _donor_read_hook.current()
    delivery = {} if listener is None else {"donor_rows": listener}
    return _wave.run_collection_subject_wave(
        selected.source, (launch.client_host, launch.client_input), selected.chosen,
        selected.selection,
        _SubjectInputs(
            launch.on, launch.year_ago, launch.country_param, launch.sample_limit,
            launch.top_pages_limit, launch.organic_keywords_limit,
        ),
        launch.run, scratch, auxiliary_inputs=lambda: _auxiliary_inputs(launch),
        fetch=lambda *args, **kwargs: _fetch(*args, **kwargs),
        collect=lambda *args, **kwargs: _collect_subjects(*args, **kwargs),
        current_deadline=lambda: _current_deadline(),
        merge_journal=lambda target, incoming: _merge_scratch(target, incoming),
        **delivery,
    )


def _accept_collection_outcomes(
    launch: _CollectionLaunch, jobs: Sequence[_SubjectJob],
    outcomes: Sequence[_SubjectOutcome], aux_session: Any | None, scratch: _Scratch,
) -> CollectResult | None:
    return _wave.accept_collection_outcomes(
        launch.run, jobs, outcomes, aux_session, scratch, current_deadline=lambda: _current_deadline(),
    )


def _exact_bindings() -> _exact._ExactBindings:
    return _exact._ExactBindings(
        fetch=lambda *args, **kwargs: _fetch(*args, **kwargs),
        validate=lambda *args, **kwargs: _validate_exact_evidence(*args, **kwargs),
        merge_journal=lambda target, incoming: _merge_scratch(target, incoming),
        default_implementation=lambda: MetricSource.exact_non_spam_refdomains,
        parallel_map=lambda *args, **kwargs: _ordered_parallel_map(*args, **kwargs),
    )


def _validate_exact_evidence(
    evidence: Any, domain: str, profile: dict[str, Any],
) -> ExactNonSpamRefdomains:
    return _exact.validate_exact_evidence(
        evidence, domain, profile, normalize=lambda value: normalize_host(value),
    )


def _acquire_exact_subject(
    source: MetricSource, profile: dict[str, Any], *, on: date, year_ago: date,
) -> tuple[_Scratch, tuple[Any, ...], ExactNonSpamRefdomains | None]:
    return _exact.acquire_exact_subject(
        source, profile, on=on, year_ago=year_ago, bindings=_exact_bindings(),
    )


def _acquire_exact_nonspam(
    source: MetricSource, profiles: Sequence[dict[str, Any]], *, on: date, year_ago: date,
    scratch: _Scratch, commit_telemetry: Callable[[Sequence[Any]], None] | None = None,
) -> None:
    _exact.acquire_exact_nonspam(
        source, profiles, on=on, year_ago=year_ago, scratch=scratch,
        commit_telemetry=commit_telemetry, bindings=_exact_bindings(),
    )


def _run_exact_nonspam_phase(
    source: MetricSource, profiles: Sequence[dict[str, Any]], *, on: date, year_ago: date,
    scratch: _Scratch, commit_telemetry: Callable[[Sequence[Any]], None] | None,
    aux_session: Any | None, run_id: str,
) -> CollectResult | None:
    return _exact.run_exact_nonspam_phase(
        source, profiles, on=on, year_ago=year_ago, scratch=scratch,
        commit_telemetry=commit_telemetry, aux_session=aux_session, run_id=run_id,
        bindings=_exact_bindings(),
    )


def _enrich_collection_profiles(
    launch: _CollectionLaunch, wave: _AcceptedWave, scratch: _Scratch,
) -> None:
    _enrichment.enrich_collection_profiles(
        wave.profiles, on=launch.on, produced_at=launch.produced_at,
        ages_store=launch.ages_store, index_store=launch.index_store,
        structure_in=launch.structure_in, aux_session=wave.aux_session, scratch=scratch,
        transports=lambda: _collection_transports(launch.form),
        lookup_age=lambda *args, **kwargs: lookup_domain_age(*args, **kwargs),
        discover=lambda *args, **kwargs: discover_structure(*args, **kwargs),
        deadline=lambda: _current_deadline(),
        apply_age=lambda *args, **kwargs: _apply_domain_age(*args, **kwargs),
        apply_index=lambda *args, **kwargs: _apply_indexed_pages(*args, **kwargs),
        structure_sources=lambda: STRUCTURE_SOURCES,
    )


def _publish_collection(
    launch: _CollectionLaunch, selected: _SelectedSubjects, wave: _AcceptedWave,
    scratch: _Scratch, out_path: str | Path | None,
) -> CollectResult:
    return _serialization.publish_collection(
        run_id=launch.run, produced_at=launch.produced_at, on=launch.on, year_ago=launch.year_ago,
        settings=launch.snap, competitor_count=len(selected.chosen), profiles=wave.profiles,
        candidate_rows=selected.candidate_rows, scratch=scratch, out_path=out_path,
        schema_version=lambda: SCHEMA_VERSION,
        write=lambda *args, **kwargs: _write_json(*args, **kwargs),
        status=lambda diagnostics: _status_for(diagnostics),
    )
