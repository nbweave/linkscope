"""Collection-side exact-G cohort admission, evidence and ordered application.

The source owns reservation, pagination, retries and unit accounting. Indexed
journals outlive failed workers and discarded scheduler results. Serial exact
metrics retain immediate application except for bounded cohorts, whose metrics
are staged together. Parallel metrics require the whole wave and its handoff.
"""

from __future__ import annotations

import math
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from threading import Event
from typing import Any, Callable, Iterator, Sequence

from linkscope.collect import enrichment
from linkscope.collect._exact_journal import ExactJournal, ExactWave, capture_journal
from linkscope.collect._wave import failed_aux
from linkscope.collect.constants import FAILURE_CREDENTIALS, FAILURE_INCOMPLETE
from linkscope.collect.models import CollectIncompleteError, CollectResult, CollectSourceError, Scratch
from linkscope.pipeline.concurrency import ConcurrentWorkCancelled
from linkscope.pipeline.deadline import DeadlineExceeded
from linkscope.pipeline.status import DiagnosticCode
from linkscope.sources.base import ExactNonSpamRefdomains, MetricSource


@contextmanager
def collection_invocation() -> Iterator[None]:
    """Bind source preflight and scope entry to this collector invocation."""
    from linkscope.sources import _exact_run

    with _exact_run.collection_invocation():
        yield


@dataclass(frozen=True, slots=True)
class _ExactBindings:
    """Late-bound collection seams; no collection launch or worker state."""

    fetch: Callable[..., Any]
    validate: Callable[[Any, str, dict[str, Any]], ExactNonSpamRefdomains]
    merge_journal: Callable[[Scratch, Scratch], None]
    default_implementation: Callable[[], Any]
    parallel_map: Callable[..., Any]


def apply_exact_metric(
    profile: dict[str, Any], evidence: ExactNonSpamRefdomains | None,
) -> None:
    if isinstance(evidence, ExactNonSpamRefdomains):
        profile.setdefault("metrics", {})["referring_domains_non_spam"] = {
            "available": True,
            "value": evidence.current,
            "basis": evidence.basis,
            "source": evidence.source,
        }
        if evidence.year_ago is not None:
            profile["metrics"]["referring_domains_non_spam_year_ago"] = {
                "available": True,
                "value": evidence.year_ago,
                "basis": evidence.basis,
                "source": evidence.source,
            }


def validate_exact_evidence(
    evidence: Any, domain: str, profile: dict[str, Any], *,
    normalize: Callable[[str], str],
) -> ExactNonSpamRefdomains:
    if not isinstance(evidence, ExactNonSpamRefdomains):
        raise TypeError("exact_non_spam_refdomains returned an unsupported value")
    if normalize(evidence.target) != domain:
        raise ValueError("exact non-spam target does not match subject")
    current_total = profile.get("metrics", {}).get("referring_domains", {}).get("value")
    if current_total is not None and evidence.current > current_total:
        raise ValueError("exact non-spam current exceeds referring domains")
    historical_total = profile.get("metrics", {}).get("referring_domains_year_ago", {}).get("value")
    if (
        historical_total is not None
        and evidence.year_ago is not None
        and evidence.year_ago > historical_total
    ):
        raise ValueError("exact non-spam year_ago exceeds referring domains")
    return evidence


def acquire_exact_subject(
    source: MetricSource, profile: dict[str, Any], *, on: date, year_ago: date,
    bindings: _ExactBindings, journal: ExactJournal | None = None,
    abort_event: Event | None = None,
) -> tuple[Scratch, tuple[Any, ...], ExactNonSpamRefdomains | None]:
    journal = journal if journal is not None else ExactJournal()
    domain = profile["domain"]
    exact_reader = getattr(source, "exact_non_spam_refdomains", None)

    def read_exact_non_spam() -> ExactNonSpamRefdomains | None:
        assert callable(exact_reader)
        evidence = exact_reader(domain, today=on, year_ago=year_ago)
        if evidence is None:
            return None
        return bindings.validate(evidence, domain, profile)

    with capture_journal(source, journal, abort_event):
        evidence = bindings.fetch(
            journal.scratch, domain, "exact_non_spam_refdomains",
            read_exact_non_spam, counts_as_success=False,
        )
        if evidence is None:
            budget_val = getattr(source, "exact_nonspam_row_budget", None)
            if budget_val is not None and int(budget_val) > 0:
                journal.scratch.partial(domain, "exact_non_spam_refdomains returned no evidence")
        journal.evidence = evidence
    return journal.scratch, journal.telemetry, journal.evidence


def admit_exact_nonspam_aggregate(profiles: Sequence[dict[str, Any]], budget: int) -> bool:
    totals: list[float] = []
    for p in profiles:
        t = p.get("metrics", {}).get("referring_domains", {}).get("value")
        if (
            t is None
            or isinstance(t, bool)
            or not isinstance(t, (int, float))
            or not math.isfinite(t)
            or t < 0
        ):
            totals = []
            break
        totals.append(float(t))
    return bool(totals) and sum(totals) <= budget


def admit_exact_cohort(
    source: MetricSource, profiles: Sequence[dict[str, Any]], scratch: Scratch,
) -> bool:
    budget_val = getattr(source, "exact_nonspam_row_budget", None)
    if budget_val is None:
        return True
    budget = max(0, int(budget_val))
    if budget <= 0:
        return False
    hosts = [p["domain"] for p in profiles]
    admit_cohort = getattr(source, "admit_exact_nonspam_cohort", None)
    if callable(admit_cohort):
        admitted = bool(admit_cohort(hosts))
    else:
        admitted = admit_exact_nonspam_aggregate(profiles, budget)
    if not admitted:
        scratch.note(
            DiagnosticCode.API_PARTIAL_DATA,
            subjects=hosts,
            detail="exact non-spam row budget refused: aggregate referring domains exceed budget",
        )
        return False
    return True


def _acquire_serial(wave: ExactWave, profiles: Sequence[dict[str, Any]]) -> None:
    for index, profile in enumerate(profiles):
        wave.worker(index)
        error = wave.replay((wave.journals[index],))
        if error is not None:
            raise error
        wave.check_acceptance()
        apply_exact_metric(profile, wave.journals[index].evidence)


def _apply_parallel(wave: ExactWave, profiles: Sequence[dict[str, Any]]) -> None:
    error = wave.replay()
    if error is not None:
        raise error
    wave.check_acceptance()
    for profile, journal in zip(profiles, wave.journals):
        apply_exact_metric(profile, journal.evidence)


def _acquire_bounded(source: MetricSource, wave: ExactWave, profiles: Sequence[dict[str, Any]]) -> None:
    for index in range(len(profiles)):
        wave.worker(index)
        error = wave.replay((wave.journals[index],))
        if error is not None:
            raise error
        wave.check_acceptance()
    if source._exact_nonspam_cohort_accepted():
        for profile, journal in zip(profiles, wave.journals):
            apply_exact_metric(profile, journal.evidence)
    else:
        wave.scratch.note(
            DiagnosticCode.API_PARTIAL_DATA,
            subjects=[profile["domain"] for profile in profiles],
            detail="exact non-spam cohort withheld: bounded envelope refused",
        )


def acquire_exact_nonspam(
    source: MetricSource, profiles: Sequence[dict[str, Any]], *,
    on: date, year_ago: date, scratch: Scratch, bindings: _ExactBindings,
    commit_telemetry: Callable[[Sequence[Any]], None] | None = None,
    abort_event: Event | None = None,
) -> None:
    exact_reader = getattr(source, "exact_non_spam_refdomains", None)
    exact_implementation = getattr(type(source), "exact_non_spam_refdomains", None)
    if not callable(exact_reader) or exact_implementation is bindings.default_implementation():
        return
    if not profiles or not admit_exact_cohort(source, profiles, scratch):
        return
    parallelism = max(1, min(8, int(getattr(source, "_collection_parallelism", 1))))
    wave = ExactWave(
        source, len(profiles), scratch,
        acquire=lambda index, journal, abort: acquire_exact_subject(
            source, profiles[index], on=on, year_ago=year_ago,
            bindings=bindings, journal=journal, abort_event=abort,
        ),
        merge=bindings.merge_journal, commit=commit_telemetry, abort_event=abort_event,
    )
    try:
        bounded = bool(getattr(source, "_exact_nonspam_bounded_cohort", False))
        if bounded:
            _acquire_bounded(source, wave, profiles)
        elif parallelism <= 1:
            _acquire_serial(wave, profiles)
        else:
            bindings.parallel_map(
                wave.worker, range(len(profiles)), max_workers=parallelism,
                thread_name_prefix="ahrefs-exact",
            )
            wave.require_complete()
            _apply_parallel(wave, profiles)
    except BaseException as exc:
        # The production map joins before raising. Serial/previously replayed
        # slots are claimed, so all unwind paths are one-shot handoffs.
        primary = wave.failure(exc)
        if primary is not exc:
            raise primary
        raise


def run_exact_nonspam_phase(
    source: MetricSource, profiles: Sequence[dict[str, Any]], *,
    on: date, year_ago: date, scratch: Scratch,
    commit_telemetry: Callable[[Sequence[Any]], None] | None,
    aux_session: Any | None, run_id: str, bindings: _ExactBindings,
) -> CollectResult | None:
    try:
        # Let the existing guard see typed errors too. Cleanup is secondary to
        # the acquisition/handoff error and happens once before FAILED mapping.
        with enrichment.discard_aux_on_failure(aux_session):
            event = getattr(aux_session, "event", None)
            acquire_exact_nonspam(
                source, profiles, on=on, year_ago=year_ago, scratch=scratch,
                commit_telemetry=commit_telemetry, bindings=bindings,
                abort_event=event if isinstance(event, Event) else None,
            )
    except CollectIncompleteError as exc:
        return failed_aux(
            None, run_id=run_id, error=str(exc), scratch=scratch, failure=exc.kind,
        )
    except CollectSourceError as exc:
        return failed_aux(
            None, run_id=run_id, error=str(exc),
            scratch=scratch, failure=FAILURE_CREDENTIALS,
        )
    except ConcurrentWorkCancelled as exc:
        return failed_aux(
            None, run_id=run_id, error=str(exc),
            scratch=scratch, failure=FAILURE_INCOMPLETE,
        )
    except DeadlineExceeded as exc:
        return failed_aux(
            None, run_id=run_id, error=str(exc),
            scratch=scratch, failure=FAILURE_INCOMPLETE,
        )
    return None
