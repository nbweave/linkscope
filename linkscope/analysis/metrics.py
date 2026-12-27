"""Subject metrics, competitor aggregates and donor-DR histograms.

Population non-spam evidence must never be replaced by sample counts.
Dofollow interpretation here is intentionally distinct from source adapters."""

from __future__ import annotations

import statistics
from typing import Any, Mapping, Sequence

from linkscope.analysis.constants import (
    ANOMALY_FACTOR,
    ANOMALY_LEVEL_KEYS,
    AVERAGED_SCHEMA,
    GROWTH_SCHEMA,
)
from linkscope.analysis.models import (
    NegativeGrowthMode,
    ZeroCompetitorMeanError,
    _mv,
)
from linkscope.analysis.subjects import _as_number, _SubjectIn
from linkscope.analysis.type_shares import (
    _subject_type_counts,
)
from linkscope.pipeline.status import DiagnosticCode


def _collect_subject_metrics(
    subjects: Sequence[_SubjectIn],
    *,
    donors_now: Sequence[Mapping[str, Any]],
    type_count_map: Mapping[str, Mapping[str, int]],
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, dict[str, float]],
    dict[str, dict[str, str]],
    dict[str, dict[str, int]],
]:
    per_domain: dict[str, dict[str, Any]] = {}
    given_not_computed: dict[str, dict[str, float]] = {}
    methods: dict[str, dict[str, str]] = {}
    type_rows: dict[str, dict[str, int]] = {}
    for subject in subjects:
        computed, given, method, types = _analyze_subject(
            subject,
            donors_now=donors_now,
            type_counts=type_count_map.get(subject.domain),
        )
        per_domain[subject.domain] = computed
        if given:
            given_not_computed[subject.domain] = given
        methods[subject.domain] = method
        type_rows[subject.domain] = types
    return per_domain, given_not_computed, methods, type_rows


def _analyze_subject(
    subject: _SubjectIn,
    *,
    donors_now: Sequence[Mapping[str, Any]],
    type_counts: Mapping[str, float | int] | None,
) -> tuple[dict[str, Any], dict[str, float], dict[str, str], dict[str, int]]:
    method: dict[str, str] = {}
    given: dict[str, float] = {}
    types = _subject_type_counts(subject, donors_now, type_counts)

    backlinks = _scalar(subject.backlinks, "backlinks", method)
    rd = _scalar(subject.referring_domains, "referring_domains", method)
    ns = _non_spam_rd_metric(subject, method, given)
    url_rating = _scalar(subject.url_rating, "url_rating", method)
    domain_rating = _scalar(subject.domain_rating, "domain_rating", method)
    url_traffic = _scalar(subject.url_traffic, "url_traffic", method)
    keywords = _scalar(subject.keywords, "keywords", method)
    dofollow = _dofollow_metric(subject)

    links_growth = _record_year_growth(
        subject.backlinks,
        subject.backlinks_year_ago,
        subject.links_growth_given,
        method_key="links_growth_year",
        given_key="links_growth",
        method=method,
        given=given,
    )
    rd_growth = _record_year_growth(
        subject.referring_domains,
        subject.referring_domains_year_ago,
        subject.rd_growth_given,
        method_key="referring_domains_growth_year",
        given_key="referring_domains_growth",
        method=method,
        given=given,
    )
    ns_growth = _non_spam_growth_metric(subject, ns, method, given)
    rd_value = rd["value"] if rd["available"] else None
    dynamics, dynamics_ns = _dynamics_pair(rd_value, rd_growth, ns_growth, subject, method, given)

    metrics = {
        "backlinks": backlinks,
        "referring_domains": rd,
        "referring_domains_non_spam": ns,
        "url_rating": url_rating,
        "domain_rating": domain_rating,
        "url_traffic": url_traffic,
        "keywords": keywords,
        "dofollow_nofollow": dofollow,
        "links_growth_year": links_growth,
        "referring_domains_growth_year": rd_growth,
        "referring_domains_non_spam_growth_year": ns_growth,
        "dynamics_f": dynamics,
        "dynamics_f_non_spam": dynamics_ns,
    }
    return metrics, given, method, types


def _non_spam_rd_metric(
    subject: _SubjectIn, method: dict[str, str], given: dict[str, float]
) -> dict[str, Any]:
    # Sampled non-spam donor counts must never populate the canonical
    # referring_domains_non_spam population metric. Only an exact
    # upstream population metric is used; otherwise it is not_available.
    if subject.referring_domains_non_spam is not None:
        method["referring_domains_non_spam"] = "given_not_computed"
        given["referring_domains_non_spam"] = subject.referring_domains_non_spam
        return _mv(subject.referring_domains_non_spam)
    method["referring_domains_non_spam"] = "not_available"
    return _mv(None, DiagnosticCode.API_PARTIAL_DATA.value)


def _record_year_growth(
    now: float | None,
    year_ago: float | None,
    given_value: float | None,
    *,
    method_key: str,
    given_key: str,
    method: dict[str, str],
    given: dict[str, float],
) -> dict[str, Any]:
    cell, label = _year_growth(now, year_ago, given_value)
    method[method_key] = label
    if label == "given_not_computed" and given_value is not None:
        given[given_key] = given_value
    return cell


def _non_spam_growth_metric(
    subject: _SubjectIn,
    ns: Mapping[str, Any],
    method: dict[str, str],
    given: dict[str, float],
) -> dict[str, Any]:
    # Dated donor rows are still a classified sample. Only exact current and
    # exact historical upstream populations may produce the canonical growth.
    ns_now_value = ns["value"] if ns["available"] else None
    ns_then_value = subject.referring_domains_non_spam_year_ago
    if ns_now_value is not None and ns_then_value is not None:
        ns_growth = _mv(float(ns_now_value) - float(ns_then_value))
        method["referring_domains_non_spam_growth_year"] = "computed"
    else:
        ns_growth = _mv(None, DiagnosticCode.NOT_AVAILABLE.value)
        method["referring_domains_non_spam_growth_year"] = "not_available"
    if not ns_growth["available"] and subject.rd_ns_growth_given is not None:
        given["referring_domains_growth_non_spam"] = subject.rd_ns_growth_given
        method["referring_domains_non_spam_growth_year"] = "given_not_computed"
    return ns_growth


def _dynamics_pair(
    rd_value: float | None,
    rd_growth: Mapping[str, Any],
    ns_growth: Mapping[str, Any],
    subject: _SubjectIn,
    method: dict[str, str],
    given: dict[str, float],
) -> tuple[dict[str, Any], dict[str, Any]]:
    if rd_value == 0:
        method["dynamics_f"] = "omitted"
        method["dynamics_f_non_spam"] = "omitted"
        reason = "zero referring domains for dynamics_f"
        return _mv(None, reason), _mv(None, reason)
    if rd_value is None:
        method["dynamics_f"] = "not_available"
        method["dynamics_f_non_spam"] = "not_available"
        reason = DiagnosticCode.API_PARTIAL_DATA.value
        return _mv(None, reason), _mv(None, reason)
    if rd_growth["available"]:
        dynamics = _mv(float(rd_growth["value"]) / float(rd_value))
        method["dynamics_f"] = "computed"
    else:
        dynamics = _mv(
            None, rd_growth.get("absence_reason") or DiagnosticCode.API_PARTIAL_DATA.value
        )
        method["dynamics_f"] = "not_available"
    if ns_growth["available"]:
        # Same denominator as row 12: Referring Domains (TZ 5.2 row 13).
        dynamics_ns = _mv(float(ns_growth["value"]) / float(rd_value))
        method["dynamics_f_non_spam"] = "computed"
        return dynamics, dynamics_ns
    dynamics_ns = _mv(None, DiagnosticCode.NOT_AVAILABLE.value)
    method["dynamics_f_non_spam"] = "not_available"
    if subject.rd_ns_growth_given is not None and rd_value:
        given["dinamika_f_non_spam"] = float(subject.rd_ns_growth_given) / float(rd_value)
        method["dynamics_f_non_spam"] = "given_not_computed"
    return dynamics, dynamics_ns


def _scalar(value: float | None, key: str, method: dict[str, str]) -> dict[str, Any]:
    if value is None:
        method[key] = "not_available"
        return _mv(None, DiagnosticCode.API_PARTIAL_DATA.value)
    method[key] = "computed"
    return _mv(value)


def _year_growth(
    now: float | None, year_ago: float | None, given: float | None
) -> tuple[dict[str, Any], str]:
    if now is not None and year_ago is not None:
        return _mv(float(now) - float(year_ago)), "computed"
    if given is not None:
        return _mv(float(given)), "given_not_computed"
    return _mv(None, DiagnosticCode.API_PARTIAL_DATA.value), "not_available"


def _dofollow_metric(subject: _SubjectIn) -> dict[str, Any]:
    if subject.dofollow is None or subject.nofollow is None:
        out: dict[str, Any] = {
            "available": False,
            "dofollow": None,
            "nofollow": None,
            "absence_reason": DiagnosticCode.API_PARTIAL_DATA.value,
        }
        if subject.dofollow_sample_size is not None:
            out["sample_size"] = subject.dofollow_sample_size
        return out
    out = {
        "available": True,
        "dofollow": float(subject.dofollow),
        "nofollow": float(subject.nofollow),
    }
    if subject.dofollow_sample_size is not None:
        out["sample_size"] = subject.dofollow_sample_size
    return out


def _average_metrics(
    competitor_metrics: Sequence[Mapping[str, Any]],
    *,
    mode: NegativeGrowthMode,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in AVERAGED_SCHEMA:
        values: list[float] = []
        for block in competitor_metrics:
            cell = block.get(key) or {}
            if not cell.get("available"):
                continue
            value = cell.get("value")
            if value is None:
                continue
            number = float(value)
            if mode is NegativeGrowthMode.EXCLUDE_NEGATIVE and key in GROWTH_SCHEMA and number < 0:
                continue
            values.append(number)
        if key == "referring_domains_non_spam" and len(values) != len(competitor_metrics):
            out[key] = _mv(None, DiagnosticCode.NOT_AVAILABLE.value)
            continue
        if not values:
            reason = DiagnosticCode.NOT_AVAILABLE.value
            out[key] = _mv(None, reason)
        else:
            out[key] = _mv(sum(values) / len(values))
    return out


def _gap_metrics(averages: Mapping[str, Any], client: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in AVERAGED_SCHEMA:
        avg = averages.get(key) or {}
        ours = client.get(key) or {}
        if avg.get("available") and ours.get("available"):
            out[key] = _mv(float(avg["value"]) - float(ours["value"]))
        else:
            reason = (
                avg.get("absence_reason")
                or ours.get("absence_reason")
                or DiagnosticCode.NOT_AVAILABLE.value
            )
            out[key] = _mv(None, reason)
    return out


def _fail_on_zero_mean(averages: Mapping[str, Any]) -> None:
    for key in ("url_traffic", "referring_domains"):
        cell = averages.get(key) or {}
        if cell.get("available") and float(cell["value"]) == 0.0:
            raise ZeroCompetitorMeanError(key, 0.0)


def competitor_median(values: Sequence[float]) -> float | None:
    """Median over the available competitor observations.

    One definition, shared by the ANOMALOUS_COMPETITOR diagnostic and by the
    client-facing benchmark of the annual growth rows. No observation is
    dropped or clipped here.
    """
    numbers = [float(value) for value in values]
    return statistics.median(numbers) if numbers else None


def _flag_anomalous(
    competitors: Sequence[_SubjectIn],
    per_domain: Mapping[str, Mapping[str, Any]],
) -> tuple[list[str], str]:
    hits: dict[str, list[str]] = {}
    bits: list[str] = []
    for key in ANOMALY_LEVEL_KEYS:
        values: list[tuple[str, float]] = []
        for comp in competitors:
            cell = per_domain[comp.domain].get(key) or {}
            if cell.get("available") and cell.get("value") is not None:
                values.append((comp.domain, float(cell["value"])))
        if len(values) < 2:
            continue
        median = competitor_median([v for _, v in values])
        if median is None:
            continue
        for domain, value in values:
            if _is_anomalous(value, median):
                hits.setdefault(domain, []).append(key)
                bits.append(f"{domain} {key}={value} median={median}")
    # One 5x metric in the casino sample hits almost everyone. Two or more
    # is a profile outlier, not a single heavy tail. Detail names only the
    # flagged subjects so the warning object column and the prose stay aligned.
    flagged = [domain for domain, keys in hits.items() if len(keys) >= 2]
    flagged_set = set(flagged)
    flagged_bits = [bit for bit in bits if bit.split(" ", 1)[0] in flagged_set]
    return flagged, "; ".join(flagged_bits)


def _is_anomalous(value: float, median: float) -> bool:
    if median == 0:
        return value != 0
    return abs(value) > ANOMALY_FACTOR * abs(median) or (
        value != 0 and abs(median) > ANOMALY_FACTOR * abs(value)
    )


def _dr_distribution(
    client: _SubjectIn,
    competitors: Sequence[_SubjectIn],
    buckets: Sequence[tuple[float, float]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    def one(subject: _SubjectIn) -> dict[str, Any]:
        return {
            "domain": subject.domain,
            "buckets": _histogram(subject.raw_donors, buckets),
        }

    schema = {
        "client": one(client),
        "competitors": [one(c) for c in competitors],
    }
    fixture = {
        subject.domain: {
            "kind": "buckets",
            "buckets": schema_block["buckets"],
        }
        for subject, schema_block in (
            (client, schema["client"]),
            *zip(competitors, schema["competitors"]),
        )
    }
    return schema, fixture


def _histogram(
    donors: Sequence[Mapping[str, Any]],
    buckets: Sequence[tuple[float, float]],
) -> list[dict[str, Any]]:
    counts = [0] * len(buckets)
    for row in donors:
        dr = row.get("domain_rating_source")
        if dr is None:
            dr = row.get("domain_rating")
        number = _as_number(dr)
        if number is None:
            continue
        idx = _bucket_index(number, buckets)
        if idx is not None:
            counts[idx] += 1
    total = sum(counts)
    out: list[dict[str, Any]] = []
    last = len(buckets) - 1
    for i, ((lo, hi), count) in enumerate(zip(buckets, counts)):
        out.append(
            {
                "dr_min": lo,
                "dr_max": hi,
                "count": count,
                "share": (count / total) if total else 0.0,
            }
        )
        if i == last:
            out[-1]["dr_max"] = hi
    return out


def _bucket_index(dr: float, buckets: Sequence[tuple[float, float]]) -> int | None:
    last = len(buckets) - 1
    for i, (lo, hi) in enumerate(buckets):
        if i == last:
            if lo <= dr <= hi:
                return i
        elif lo <= dr < hi:
            return i
    return None
