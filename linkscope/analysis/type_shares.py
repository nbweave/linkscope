"""Classified donor counts and the distinct showcase/tariff share views.

Spam and homepage are overlays in the showcase, not extra primary categories.
Tariff inputs retain the legacy non-spam partition."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from linkscope.analysis.constants import _FIXTURE_CAT_TO_SCHEMA, FIXTURE_TYPE_KEYS, SCHEMA_CATEGORIES
from linkscope.analysis.models import workbook_average
from linkscope.analysis.subjects import _SubjectIn

_FIXTURE_COUNT_ALIASES = {
    "article": "articles",
    "submit": "submits",
    "catalog": "regional_directory",
}
_SHARE_BASIS = {
    True: (
        "primary category count / unique classified donor sample; spam and "
        "homepage are independent overlays, not extra primary categories. "
        "The legacy fixture key set omits other; the published schema carries "
        "the complete primary partition, including unknown aggregate spam types."
    ),
    False: (
        "type_count / unique classified non-spam donor sample; spam "
        "excluded and remaining sample types renormalised (TZ 7.4)"
    ),
}


def _classified_inputs(
    classified: Mapping[str, Any],
    type_counts: Mapping[str, Mapping[str, float | int]] | None,
) -> tuple[dict[str, dict[str, int]], list[Any]]:
    counts_from_arg = type_counts
    counts_from_cls = classified.get("type_counts") if isinstance(classified, Mapping) else None
    type_count_map = _coerce_type_counts(counts_from_arg or counts_from_cls)
    donors_now = list(classified.get("donors") or [])
    # Historical classified samples cannot establish historical population metrics.
    return type_count_map, donors_now


def _non_spam_from_type_counts(types: Mapping[str, int]) -> int:
    # Only the seven schema categories. homepage is an overlay, else double count.
    return sum(int(types.get(key) or 0) for key in SCHEMA_CATEGORIES)


def _subject_type_counts(
    subject: _SubjectIn,
    donors_now: Sequence[Mapping[str, Any]],
    type_counts: Mapping[str, float | int] | None,
) -> dict[str, int]:
    from_donors = _count_donors(subject.domain, donors_now, include_spam=False)
    if from_donors is not None:
        return from_donors
    if type_counts:
        out = {key: 0 for key in (*SCHEMA_CATEGORIES, "spam", "homepage")}
        for key, raw in type_counts.items():
            count = int(raw)
            if key == "spam":
                out["spam"] = count
            elif key == "homepage":
                out["homepage"] = count
                out["other"] += count
            elif key in _FIXTURE_CAT_TO_SCHEMA:
                out[_FIXTURE_CAT_TO_SCHEMA[key]] += count
            elif key in SCHEMA_CATEGORIES:
                out[key] += count
        return out
    return {}


def _count_donors(
    domain: str, donors: Sequence[Mapping[str, Any]], *, include_spam: bool
) -> dict[str, int] | None:
    """Count the first row for each donor, preserving the two sample semantics.

    Tariffs exclude spam from primary categories and homepage counts. The
    showcase includes it in both and records spam as an independent overlay.
    A missing subject is distinct from a present subject with no valid donors.
    """
    rows = [row for row in donors if _donor_subject(row) == domain]
    if not rows:
        return None
    out = {key: 0 for key in (*SCHEMA_CATEGORIES, "spam", "homepage")}
    seen: set[str] = set()
    for row in rows:
        donor = str(row.get("donor_domain") or row.get("root_name_source") or "")
        if not donor or donor in seen:
            continue
        seen.add(donor)
        if not include_spam and row.get("is_spam"):
            out["spam"] += 1
            continue
        category = row.get("primary_category") or "other"
        if category not in SCHEMA_CATEGORIES:
            category = "other"
        out[category] += 1
        if include_spam and row.get("is_spam"):
            out["spam"] += 1
        if row.get("placement") == "homepage":
            out["homepage"] += 1
    return out


def _donor_subject(row: Mapping[str, Any]) -> str:
    return str(row.get("subject_domain") or row.get("target_domain") or "")


def _other_share_of(types: Mapping[str, int]) -> float | None:
    non_spam = _non_spam_from_type_counts(types)
    if non_spam <= 0:
        return None
    return types.get("other", 0) / non_spam


def _type_shares(
    client_domain: str,
    competitor_domains: Sequence[str],
    type_rows: Mapping[str, Mapping[str, int]],
    donors: Sequence[Mapping[str, Any]],
    *,
    empty: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build each final share view once; never overwrite a provisional view."""
    schema: dict[str, Any] = {}
    fixture: dict[str, Any] = {}
    for basis, include_spam in (("with_spam", True), ("without_spam", False)):
        schema[basis], fixture[basis] = _share_view(
            client_domain,
            competitor_domains,
            type_rows,
            donors,
            include_spam=include_spam,
            empty=empty,
        )
    return schema, fixture


def _share_view(
    client_domain: str,
    competitor_domains: Sequence[str],
    type_rows: Mapping[str, Mapping[str, int]],
    donors: Sequence[Mapping[str, Any]],
    *,
    include_spam: bool,
    empty: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    competitors: list[dict[str, Any]] = []
    by_domain: dict[str, dict[str, float]] = {}
    for domain in (client_domain, *competitor_domains):
        types = type_rows.get(domain) or {}
        if include_spam:
            types = _showcase_counts(domain, donors, types)
        if empty:
            types = {}
        denominator = _non_spam_from_type_counts(types)
        subject: dict[str, Any] = {
            "domain": domain,
            "categories": _schema_shares(types, denominator),
        }
        if include_spam:
            spam_count = int(types.get("spam") or 0)
            subject["spam"] = {
                "count": spam_count,
                "share": spam_count / denominator if denominator else 0.0,
            }
        if domain == client_domain:
            client = subject
        else:
            competitors.append(subject)
        homepage = None if include_spam else _homepage_without_sold_type(domain, donors)
        by_domain[domain] = _fixture_shares(types, denominator, include_spam=include_spam, homepage=homepage)
    schema = {
        "client": client,
        "competitors": competitors,
        "competitor_average": _average_category_shares(competitors),
    }
    fixture = {
        "basis": _SHARE_BASIS[include_spam],
        "by_domain": {} if empty else by_domain,
    }
    return schema, fixture


def _showcase_counts(
    domain: str,
    donors: Sequence[Mapping[str, Any]],
    fallback: Mapping[str, int],
) -> dict[str, int]:
    counts = _count_donors(domain, donors, include_spam=True)
    if counts is None:
        # Aggregate inputs cannot recover the primary category of spam donors.
        # Keep that unknown mass in other; do not invent a saleable category.
        counts = dict(fallback)
        counts["other"] = int(counts.get("other") or 0) + int(counts.get("spam") or 0)
    return counts


def _fixture_shares(
    types: Mapping[str, int], denominator: float | None, *, include_spam: bool,
    homepage: int | None = None,
) -> dict[str, float]:
    """Legacy fixture shares; homepage, when given, replaces the overlay count.

    The tariff basis sums to the non-spam sample, so its homepage key counts
    only homepage donors outside every sold primary type. A homepage donor that
    is already articles or crowd is not sold twice. The aggregate route needs no
    override: there a homepage row is already counted in other.
    """
    keys = FIXTURE_TYPE_KEYS if include_spam else tuple(k for k in FIXTURE_TYPE_KEYS if k != "spam")
    den = float(denominator or 0)
    counts = {key: _fixture_type_count(types, key) for key in keys}
    if homepage is not None:
        counts["homepage"] = homepage
    return {key: (counts[key] / den) if den else 0.0 for key in keys}


def _homepage_without_sold_type(domain: str, donors: Sequence[Mapping[str, Any]]) -> int | None:
    """Non-spam homepage donors of one subject whose primary type is other; None without donor rows."""
    rows = [row for row in donors if _donor_subject(row) == domain]
    if not rows:
        return None
    seen: set[str] = set()
    count = 0
    for row in rows:
        donor = str(row.get("donor_domain") or row.get("root_name_source") or "")
        if not donor or donor in seen:
            continue
        seen.add(donor)
        category = row.get("primary_category") or "other"
        if category not in SCHEMA_CATEGORIES:
            category = "other"
        if not row.get("is_spam") and row.get("placement") == "homepage" and category == "other":
            count += 1
    return count


def _schema_shares(
    types: Mapping[str, int], denominator: float | None
) -> dict[str, dict[str, Any]]:
    den = float(denominator or 0)
    out: dict[str, dict[str, Any]] = {}
    for key in SCHEMA_CATEGORIES:
        count = int(types.get(key) or 0)
        out[key] = {
            "count": count,
            "share": (count / den) if den else 0.0,
        }
    return out


def _average_category_shares(
    subjects: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    n = len(subjects) or 1
    for key in SCHEMA_CATEGORIES:
        counts = [
            float((s.get("categories") or {}).get(key, {}).get("count") or 0) for s in subjects
        ]
        shares = [
            float((s.get("categories") or {}).get(key, {}).get("share") or 0) for s in subjects
        ]
        out[key] = {
            "count": (sum(counts) / n) if subjects else 0.0,
            "share": (sum(shares) / n) if subjects else 0.0,
        }
    return out


def _algorithm_type_count_averages(
    competitor_domains: Sequence[str],
    type_rows: Mapping[str, Mapping[str, int]],
) -> dict[str, Any]:
    values: dict[str, float] = {}
    for fixture_key in FIXTURE_TYPE_KEYS:
        by_domain: dict[str, float] = {}
        for domain in competitor_domains:
            types = type_rows.get(domain) or {}
            by_domain[domain] = float(_fixture_type_count(types, fixture_key))
        mean = workbook_average(by_domain)
        values[fixture_key] = 0.0 if mean is None else mean
    return {
        "values": values,
        "formula": "arithmetic mean of all competitors (default: include all)",
        "excluded_competitors": [],
    }


def _fixture_type_count(types: Mapping[str, int], fixture_key: str) -> int:
    return int(types.get(_FIXTURE_COUNT_ALIASES.get(fixture_key, fixture_key)) or 0)


def _to_fixture_type_counts(types: Mapping[str, int]) -> dict[str, int]:
    return {key: _fixture_type_count(types, key) for key in FIXTURE_TYPE_KEYS}


def _coerce_type_counts(
    raw: Mapping[str, Any] | None,
) -> dict[str, dict[str, int]]:
    if not raw:
        return {}
    out: dict[str, dict[str, int]] = {}
    for domain, block in raw.items():
        if not isinstance(block, Mapping):
            continue
        out[str(domain)] = {str(k): int(v) for k, v in block.items() if v is not None}
    return out
