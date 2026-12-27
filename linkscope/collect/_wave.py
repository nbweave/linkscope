"""Subject-wave admission, scheduling, ordered acceptance and cleanup."""

from __future__ import annotations

from threading import Event
from typing import Any, Callable, Sequence

from linkscope.collect import enrichment
from linkscope.collect.constants import FAILURE_CREDENTIALS, FAILURE_INCOMPLETE
from linkscope.collect.models import (
    CollectIncompleteError, CollectResult, CollectSourceError, Scratch,
    _AcceptedWave, _AuxiliaryInputs, _SubjectInputs, _SubjectJob, _SubjectOutcome,
)
from linkscope.collect.serialization import failed
from linkscope.pipeline import donor_read_hook
from linkscope.pipeline.concurrency import ConcurrentWorkCancelled
from linkscope.pipeline.deadline import DeadlineExceeded
from linkscope.sources.base import MetricSource


def collect_subjects(
    source: MetricSource, jobs: Sequence[_SubjectJob], *,
    worker: Callable[[_SubjectJob], _SubjectOutcome],
    current_deadline: Callable[[], Any], parallel_map: Callable[..., Any],
    abort_event: Event | None = None,
) -> list[_SubjectOutcome]:
    """Use source opt-in concurrency; generic MetricSource stays serial."""
    parallelism = max(1, min(8, int(getattr(source, "_collection_parallelism", 1))))
    if parallelism <= 1:
        outcomes: list[_SubjectOutcome] = []
        for job in jobs:
            outcome = worker(job)
            outcomes.append(outcome)
            if outcome.error is not None:
                break
        return outcomes

    active = current_deadline()
    if active is not None:
        active.run.start_local("ahrefs")
    abort_event = abort_event or Event()
    abort_scope = getattr(source, "_collection_abort_scope", None)
    if callable(abort_scope):
        with abort_scope(abort_event):
            return parallel_map(
                worker, jobs, max_workers=parallelism, thread_name_prefix="ahrefs-subject",
            )
    return parallel_map(
        worker, jobs, max_workers=parallelism, thread_name_prefix="ahrefs-subject",
    )


def is_cancelled_outcome(outcome: _SubjectOutcome) -> bool:
    error = outcome.error
    return error is not None and isinstance(error.__cause__, ConcurrentWorkCancelled)


def failed_aux(
    aux_session: Any | None, *, run_id: str, error: str,
    scratch: Scratch, failure: str,
) -> CollectResult:
    if aux_session is not None:
        aux_session.discard()
    return failed(
        run_id=run_id, error=error, scratch=scratch,
        extra_homepage_ur_calls=scratch.extra_homepage_ur_calls, failure=failure,
    )


def accept_collection_outcomes(
    run_id: str, jobs: Sequence[_SubjectJob], outcomes: Sequence[_SubjectOutcome],
    aux_session: Any | None, scratch: Scratch, *, current_deadline: Callable[[], Any],
) -> CollectResult | None:
    active = current_deadline()
    if active is not None:
        try:
            active.check("ahrefs-subject:after-telemetry")
        except DeadlineExceeded as exc:
            if aux_session is not None:
                aux_session.discard()
            return failed(
                run_id=run_id, error=str(exc), scratch=scratch,
                extra_homepage_ur_calls=scratch.extra_homepage_ur_calls,
                failure=FAILURE_INCOMPLETE,
            )

    # Keep input-order precedence. A sibling cancellation is not the primary
    # provider error; the legacy all-cancelled fallback remains fail-closed.
    first_error = next(
        (
            outcome.error
            for outcome in outcomes
            if outcome.error is not None and not is_cancelled_outcome(outcome)
        ),
        next((outcome.error for outcome in outcomes if outcome.error is not None), None),
    )
    if isinstance(first_error, CollectIncompleteError):
        return failed_aux(
            aux_session, run_id=run_id, error=str(first_error),
            scratch=scratch, failure=first_error.kind,
        )
    if isinstance(first_error, CollectSourceError):
        return failed_aux(
            aux_session, run_id=run_id, error=str(first_error),
            scratch=scratch, failure=FAILURE_CREDENTIALS,
        )
    profiles = [outcome.profile for outcome in outcomes]
    if len(profiles) != len(jobs) or any(profile is None for profile in profiles):
        return failed_aux(
            aux_session, run_id=run_id,
            error="collection scheduler returned an incomplete subject set",
            scratch=scratch, failure=FAILURE_INCOMPLETE,
        )
    if scratch.successful_calls == 0:
        return failed_aux(
            aux_session, run_id=run_id, error="source returned no usable responses",
            scratch=scratch, failure=FAILURE_INCOMPLETE,
        )
    return None


def run_collection_subject_wave(
    source: MetricSource, client: tuple[str, str], chosen: Sequence[tuple[str, str]],
    selection: str, inputs: _SubjectInputs, run_id: str, scratch: Scratch, *,
    auxiliary_inputs: Callable[[], _AuxiliaryInputs], fetch: Callable[..., Any],
    collect: Callable[..., list[_SubjectOutcome]], current_deadline: Callable[[], Any],
    merge_journal: Callable[[Scratch, Scratch], None],
    donor_rows: Any = None,
) -> _AcceptedWave | CollectResult:
    # This serial request is the admission barrier, before any competitor or
    # auxiliary work can start. Its telemetry is never buffered in a worker.
    try:
        client_domain_rating = fetch(
            scratch, client[0], "domain_rating",
            lambda: source.domain_rating(client[0], on=inputs.on),
        )
    except CollectIncompleteError as exc:
        return failed(run_id=run_id, error=str(exc), scratch=scratch, failure=exc.kind)
    except CollectSourceError as exc:
        return failed(
            run_id=run_id, error=str(exc), scratch=scratch, failure=FAILURE_CREDENTIALS,
        )

    jobs = [
        _SubjectJob(client[0], client[1], None, True, client_domain_rating),
        *(_SubjectJob(host, original, selection, False) for host, original in chosen),
    ]
    # Read mutable-form transport bindings only after the admission request.
    auxiliary = auxiliary_inputs()
    abort_event = Event()
    subject_pairs = [client, *chosen]
    age_hosts = [
        host for host, original in subject_pairs
        if enrichment.lookup_injected(auxiliary.ages_store, host, original) is None
    ]
    aux_session = enrichment.start_aux_session(
        source, age_hosts, client[0], fetch_structure=auxiliary.structure_in is None,
        rdap_transport=auxiliary.rdap_transport,
        structure_transport=auxiliary.structure_transport,
        on=inputs.on, abort_event=abort_event,
    )
    # The wave owns pending auxiliary work through ordered journal acceptance,
    # not merely until the scheduler returns. Runtime telemetry/deadline hooks
    # may also fail before ownership can pass to the exact/enrichment phases.
    with enrichment.discard_aux_on_failure(aux_session):
        # Live donor reads only: the listener is bound before any subject runs.
        offer = (
            None if donor_rows is None
            else donor_read_hook.bind(donor_rows, [job.domain for job in jobs], abort_event)
        )
        delivery = {} if offer is None else {"subject_rows": offer}
        outcomes = collect(
            source, jobs, on=inputs.on, year_ago=inputs.year_ago,
            country=inputs.country, sample_limit=inputs.sample_limit,
            top_pages_limit=inputs.top_pages_limit,
            organic_keywords_limit=inputs.organic_keywords_limit, abort_event=abort_event,
            **delivery,
        )
        commit_telemetry = getattr(source, "_commit_collection_telemetry", None)
        for outcome in outcomes:
            merge_journal(scratch, outcome.scratch)
            if callable(commit_telemetry) and outcome.telemetry:
                commit_telemetry(outcome.telemetry)

        failure = accept_collection_outcomes(
            run_id, jobs, outcomes, aux_session, scratch, current_deadline=current_deadline,
        )
        if failure is not None:
            return failure
        return _AcceptedWave([outcome.profile for outcome in outcomes], aux_session, commit_telemetry)
