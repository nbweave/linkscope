"""Ordered endpoint work and isolated journals for one collection subject."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Callable, Mapping, Sequence

from linkscope.collect import _projection
from linkscope.collect.constants import MISSING
from linkscope.collect.models import (
    CollectIncompleteError,
    CollectSourceError,
    Scratch,
    _PRELOADED_UNSET,
    _SubjectJob,
    _SubjectOutcome,
)
from linkscope.pipeline.concurrency import ConcurrentWorkCancelled
from linkscope.sources.base import (
    ORGANIC_KEYWORD_FIELDS,
    ClassificationBacklink,
    DofollowSample,
    HomepageUrlRating,
    MetricSource,
)
from linkscope.sources.classification_profiles import profile_for_source


@dataclass(frozen=True, slots=True)
class _SubjectBindings:
    """Only the replaceable operations used inside a subject's endpoint work.

    Value suppliers are invoked at the original lookup points, after any
    preceding source call; they do not snapshot the facade's runtime limits.
    """

    fetch: Callable[..., Any]
    normalize: Callable[[str], str]
    build_sample: Callable[..., DofollowSample]
    classification_fields: Callable[[], Any]
    link_types: Callable[[], Any]
    selection_modes: Callable[[], Any]


def classification_sample_rows(
    raw: Any, *, requested: int, subject: str, scratch: Scratch,
    normalize: Callable[[str], str],
) -> tuple[ClassificationBacklink, ...]:
    if raw is MISSING:
        return ()
    rows = _projection.unique_classification_rows(tuple(raw or ()), normalize=normalize)
    if len(rows) < requested:
        scratch.partial(
            subject,
            f"classification unique donor sample {len(rows)} of requested {requested}",
        )
    return rows[:requested]


def note_subject_partials(
    raw_dr: Any, raw_stats: Any, raw_ov: Any, domain: str, scratch: Scratch,
) -> None:
    if raw_dr is not MISSING and getattr(raw_dr, "partial", False):
        scratch.partial(domain, "domain_rating incomplete")
    if raw_stats is not MISSING:
        if getattr(raw_stats.today, "partial", False):
            scratch.partial(domain, "backlinks-stats today incomplete")
        if getattr(raw_stats.year_ago, "partial", False):
            scratch.partial(domain, "backlinks-stats year_ago incomplete")
    if raw_ov is not MISSING and getattr(raw_ov, "partial", False):
        scratch.partial(domain, "organic_metrics incomplete")


def subject_dofollow(
    source: MetricSource, class_rows: Sequence[ClassificationBacklink],
    domain: str, sample_limit: int, scratch: Scratch, *,
    fetch: Callable[..., Any], build_sample: Callable[..., DofollowSample],
    allow_fallback: bool = True,
) -> dict[str, Any]:
    if class_rows:
        dof_rows = [
            {} if row.is_dofollow is None else {"is_dofollow": row.is_dofollow}
            for row in class_rows
        ]
        sample = _projection.map_dofollow(
            build_sample(dof_rows, domain, requested_limit=sample_limit)
        )
        if any(row.is_dofollow is None for row in class_rows):
            scratch.partial(domain, "dofollow sample incomplete")
            sample["available"] = False
    elif not allow_fallback:
        # Invalid/lost rows in an already returned sample are a source-data
        # defect, not authorization for a new paid fallback request.
        scratch.partial(domain, "classification response has no usable live donor rows")
        sample = {"available": False, "dofollow_count": None,
                  "nofollow_count": None, "sample_size": 0}
    else:
        raw_dof = fetch(
            scratch,
            domain,
            "dofollow_sample",
            lambda: source.dofollow_sample(domain, limit=sample_limit),
        )
        sample = (
            _projection.map_dofollow(raw_dof)
            if isinstance(raw_dof, DofollowSample)
            else {
                "available": False,
                "dofollow_count": None,
                "nofollow_count": None,
                "sample_size": None,
            }
        )
    return sample


def collect_subject(
    source: MetricSource,
    domain: str,
    input_host: str,
    *,
    on: date,
    year_ago: date,
    scratch: Scratch,
    selection: str | None,
    is_client: bool,
    sample_limit: int,
    top_pages_limit: int,
    preloaded_domain_rating: Any = _PRELOADED_UNSET,
    bindings: _SubjectBindings,
) -> dict[str, Any]:
    profile = profile_for_source(source)
    raw_dr = preloaded_domain_rating
    if raw_dr is _PRELOADED_UNSET:
        raw_dr = bindings.fetch(
            scratch, domain, "domain_rating", lambda: source.domain_rating(domain, on=on),
        )
    raw_stats = bindings.fetch(
        scratch, domain, "backlink_stats",
        lambda: source.backlink_stats(domain, today=on, year_ago=year_ago),
    )
    raw_ov = bindings.fetch(
        scratch, domain, "organic_metrics", lambda: source.organic_metrics(domain, on=on),
    )
    raw_ur = bindings.fetch(
        scratch, domain, "homepage_url_rating",
        lambda: source.homepage_url_rating(domain, on=on),
    )
    raw_pages = bindings.fetch(
        scratch, domain, "top_pages",
        lambda: source.top_pages(domain, on=on, limit=top_pages_limit),
    )
    raw_class = bindings.fetch(
        scratch, domain, "classification_backlinks",
        lambda: source.classification_backlinks(
            domain,
            fields=profile.fields if profile.id == "vendor-context-v1" else bindings.classification_fields(),
            limit=sample_limit,
        ),
    )

    if isinstance(raw_ur, HomepageUrlRating) and raw_ur.extra_history_call:
        scratch.extra_homepage_ur_calls += 1
        scratch.call_log.append({"subject": domain, "call": "url_rating_history"})

    note_subject_partials(raw_dr, raw_stats, raw_ov, domain, scratch)
    url_rating, url_rating_url = (
        _projection.homepage_metric(raw_ur)
        if isinstance(raw_ur, HomepageUrlRating)
        else (_projection.optional_number(None, reason="API_PARTIAL_DATA"), None)
    )
    donors: list[dict[str, Any]] = []
    class_rows = classification_sample_rows(
        raw_class, requested=sample_limit, subject=domain, scratch=scratch,
        normalize=bindings.normalize,
    )
    retained_rows = _projection.retained_classification_rows(
        () if raw_class is MISSING else tuple(raw_class or ()),
        normalize=bindings.normalize, donor_limit=sample_limit,
    )
    for row in retained_rows:
        mapped = _projection._donor(row, scratch, domain, bindings.link_types())
        if mapped is not None:
            donors.append(mapped)

    sample = subject_dofollow(
        source, class_rows, domain, sample_limit, scratch,
        fetch=bindings.fetch, build_sample=bindings.build_sample,
        allow_fallback=raw_class is MISSING or not bool(raw_class),
    )
    pages_out: list[dict[str, Any]] = []
    if raw_pages is not MISSING:
        for page in raw_pages:
            mapped = _projection.map_top_page(page)
            if mapped is not None:
                pages_out.append(mapped)

    metrics = {
        "backlinks": _projection.optional_number(
            None if raw_stats is MISSING else raw_stats.today.live,
            reason="API_PARTIAL_DATA",
        ),
        "backlinks_year_ago": _projection.optional_number(
            None if raw_stats is MISSING else raw_stats.year_ago.live,
            reason="API_PARTIAL_DATA",
        ),
        "referring_domains": _projection.optional_number(
            None if raw_stats is MISSING else raw_stats.today.live_refdomains,
            reason="API_PARTIAL_DATA",
        ),
        "referring_domains_year_ago": _projection.optional_number(
            None if raw_stats is MISSING else raw_stats.year_ago.live_refdomains,
            reason="API_PARTIAL_DATA",
        ),
        "url_rating": url_rating,
        "url_rating_url": url_rating_url,
        "domain_rating": _projection.optional_number(
            None if raw_dr is MISSING else raw_dr.domain_rating,
            reason="API_PARTIAL_DATA",
        ),
        "organic_traffic": _projection.optional_number(
            None if raw_ov is MISSING else raw_ov.org_traffic,
            reason="API_PARTIAL_DATA",
        ),
        "organic_keywords_count": _projection.optional_number(
            None if raw_ov is MISSING else raw_ov.org_keywords,
            reason="API_PARTIAL_DATA",
        ),
        "dofollow_sample": sample,
    }
    profile: dict[str, Any] = {
        "domain": domain,
        "metrics": metrics,
        "domain_age": {"available": False, "registration_date": None, "age_years": None},
        "indexed_pages": {"available": False, "count": None},
        "donors": donors,
        "top_pages": pages_out,
    }
    if input_host and input_host != domain:
        profile["input_host"] = input_host
    if selection in bindings.selection_modes() and not is_client:
        profile["selection"] = selection
    return profile


# Selected keyword fields. map_keyword leaves an omitted one absent and keeps an
# explicit vendor null, so the saved rows show which of the two happened.
_KEYWORD_FIELDS = ORGANIC_KEYWORD_FIELDS


def _note_incomplete_keywords(
    scratch: Scratch, domain: str, keywords: Sequence[Mapping[str, Any]],
) -> None:
    """Keep rows as returned and flag the client as partial data when any is incomplete.

    A row that omits a selected field and a row with an explicit vendor null are
    counted apart, so a keyword-only row never reads as complete data. Module 6
    skips a row without a keyword or a ranking URL (linkscope/plan/inputs.py). Raw
    diagnostics keep one entry per code with its first detail, so this count can
    be masked by an earlier note; the client in the entry's subjects and the saved
    rows stay the durable record.
    """
    omitted = sum(1 for row in keywords if any(name not in row for name in _KEYWORD_FIELDS))
    nulls = sum(
        1 for row in keywords
        if any(name in row and row[name] is None for name in _KEYWORD_FIELDS)
    )
    skipped = sum(
        1 for row in keywords if not row.get("keyword") or not row.get("best_position_url")
    )
    if not omitted and not nulls and not skipped:
        return
    scratch.partial(
        domain,
        f"organic_keywords: {omitted} of {len(keywords)} rows omit a selected field, "
        f"{nulls} carry a vendor null; {skipped} lack a keyword or ranking URL "
        "and cannot select a page",
    )


def collect_client_extensions(
    source: MetricSource, profile: dict[str, Any], domain: str, *,
    country: str, on: date, scratch: Scratch, organic_keywords_limit: int,
    fetch: Callable[..., Any], anchors_limit: Callable[[], int],
) -> None:
    raw_kw = fetch(
        scratch, domain, "organic_keywords",
        lambda: source.organic_keywords(
            domain, country=country, on=on, limit=organic_keywords_limit,
        ),
    )
    if raw_kw is not MISSING:
        keywords = [
            _projection.map_keyword(row) for row in list(raw_kw)[:organic_keywords_limit]
        ]
        profile["organic_keywords"] = keywords
        _note_incomplete_keywords(scratch, domain, keywords)
    raw_an = fetch(
        scratch, domain, "anchors",
        lambda: source.anchors(domain, on=on, limit=anchors_limit()),
    )
    if raw_an is MISSING:
        return
    anchors: list[dict[str, Any]] = []
    for row in raw_an:
        mapped = _projection.map_anchor(row, scratch, domain)
        if mapped is not None:
            anchors.append(mapped)
    profile["anchors"] = anchors


def collect_subject_job(
    source: MetricSource, job: _SubjectJob, *,
    on: date, year_ago: date, country: str, sample_limit: int,
    top_pages_limit: int, organic_keywords_limit: int,
    collect: Callable[..., dict[str, Any]], extend_client: Callable[..., None],
    subject_rows: Callable[[str, Sequence[Mapping[str, Any]]], None] | None = None,
) -> _SubjectOutcome:
    """Collect one subject without mutating any coordinator-owned state.

    ``subject_rows`` (live donor reads only) receives the subject's projected
    donor rows once, after its base calls and before the client extensions.
    """
    scratch = Scratch()
    captured: list[Any] = []
    capture = getattr(source, "_capture_collection_telemetry", None)

    def execute() -> dict[str, Any]:
        profile = collect(
            source, job.domain, job.input_host,
            on=on, year_ago=year_ago, scratch=scratch, selection=job.selection,
            is_client=job.is_client, sample_limit=sample_limit,
            top_pages_limit=top_pages_limit,
            preloaded_domain_rating=job.preloaded_domain_rating,
        )
        if subject_rows is not None:
            subject_rows(job.domain, profile.get("donors") or [])
        if job.is_client:
            extend_client(
                source, profile, job.domain, country=country, on=on,
                scratch=scratch, organic_keywords_limit=organic_keywords_limit,
            )
        return profile

    try:
        if callable(capture):
            with capture() as captured:
                profile = execute()
        else:
            profile = execute()
    except (CollectIncompleteError, CollectSourceError) as exc:
        # Cancellation is a consequence, not a new cause for aborting siblings.
        if not isinstance(exc.__cause__, ConcurrentWorkCancelled):
            abort = getattr(source, "_abort_collection_wave", None)
            if callable(abort):
                abort()
        return _SubjectOutcome(
            profile=None, scratch=scratch, telemetry=tuple(captured), error=exc,
        )
    return _SubjectOutcome(profile=profile, scratch=scratch, telemetry=tuple(captured))
