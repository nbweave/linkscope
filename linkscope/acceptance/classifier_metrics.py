"""Bundle-level classifier acceptance metrics over saved evidence."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from linkscope.modules.classify import (
    CLASSIFICATION_CATEGORIES,
    COVERAGE_FLOOR,
    PBN_PRECISION_MIN_CANDIDATES,
    PBN_REVIEW_LOW,
    coverage,
)


MACRO_F1_FLOOR = 0.70
PBN_PRECISION_FLOOR = 0.90
MACRO_F1_SAMPLE_SIZE = 100


@dataclass(frozen=True)
class ClassifierEvidence:
    """One project's classified document and independently supplied gold."""

    project_id: str
    document: Mapping[str, Any]
    oracle: Mapping[str, Any]


@dataclass(frozen=True)
class _GoldLabel:
    category: str
    roles: frozenset[str]
    approved: bool


ClassifierIdentity = tuple[str, str, str]


def _check(
    check_id: str,
    status: str,
    *,
    blocking: bool,
    value: float | None,
    threshold: float | None,
    authority: str,
) -> dict[str, Any]:
    return {
        "id": check_id,
        "group": "classifier",
        "status": status,
        "blocking": blocking,
        "value": value,
        "threshold": threshold,
        "authority": authority,
    }


def _rows(document: Any) -> list[Mapping[str, Any]]:
    if not isinstance(document, Mapping):
        return []
    donors = document.get("donors")
    if not isinstance(donors, list):
        return []
    return [row for row in donors if isinstance(row, Mapping)]


def _identity(project_id: str, row: Mapping[str, Any]) -> ClassifierIdentity:
    return (
        project_id,
        str(row.get("subject_domain") or "").lower(),
        str(row.get("donor_domain") or "").lower(),
    )


def _predicted(
    evidence: Sequence[ClassifierEvidence],
) -> dict[ClassifierIdentity, Mapping[str, Any]]:
    by_identity: dict[ClassifierIdentity, Mapping[str, Any]] = {}
    for item in evidence:
        for row in _rows(item.document):
            identity = _identity(item.project_id, row)
            if all(identity):
                by_identity[identity] = row
    return by_identity


def _gold(
    evidence: Sequence[ClassifierEvidence],
) -> tuple[dict[ClassifierIdentity, _GoldLabel], bool]:
    result: dict[ClassifierIdentity, _GoldLabel] = {}
    duplicate_identity = False
    for item in evidence:
        block = item.oracle.get("classifier_gold")
        if not isinstance(block, Mapping):
            continue
        approval = block.get("approval")
        approved = isinstance(approval, Mapping) and approval.get("status") == "approved"
        labels = block.get("labels")
        if not isinstance(labels, list):
            continue
        for label in labels:
            if not isinstance(label, Mapping):
                continue
            identity = _identity(item.project_id, label)
            category = str(label.get("primary_category") or "")
            roles = label.get("roles")
            if identity in result:
                duplicate_identity = True
                continue
            if (
                not all(identity)
                or category not in CLASSIFICATION_CATEGORIES
                or not isinstance(roles, list)
            ):
                continue
            result[identity] = _GoldLabel(
                category=category,
                roles=frozenset(str(role) for role in roles),
                approved=approved,
            )
    return result, duplicate_identity


def _macro_f1(
    predicted: Mapping[ClassifierIdentity, Mapping[str, Any]],
    gold: Mapping[ClassifierIdentity, _GoldLabel],
) -> float:
    classes = sorted(
        {str(predicted[identity].get("primary_category") or "") for identity in gold}
        | {label.category for label in gold.values()}
    )
    scores: list[float] = []
    for category in classes:
        true_positive = sum(
            str(predicted[identity].get("primary_category") or "") == category
            and label.category == category
            for identity, label in gold.items()
        )
        false_positive = sum(
            str(predicted[identity].get("primary_category") or "") == category
            and label.category != category
            for identity, label in gold.items()
        )
        false_negative = sum(
            str(predicted[identity].get("primary_category") or "") != category
            and label.category == category
            for identity, label in gold.items()
        )
        denominator = 2 * true_positive + false_positive + false_negative
        scores.append(2 * true_positive / denominator if denominator else 0.0)
    return sum(scores) / len(scores) if scores else 0.0


def _is_pbn_candidate(row: Mapping[str, Any]) -> bool:
    if row.get("primary_category") == "pbn":
        return True
    try:
        return float(row.get("pbn_score") or 0.0) >= PBN_REVIEW_LOW
    except (TypeError, ValueError, ArithmeticError):
        return False


def _metric_status(value: float, threshold: float, *, approved: bool) -> str:
    if not approved:
        return "UNAPPROVED"
    return "PASS" if value >= threshold else "FAIL"


def case_coverage_check(document: Any) -> dict[str, Any]:
    """Evaluate the 50% coverage floor for one control project."""

    rows = _rows(document)
    if not rows:
        return _check(
            "classifier:coverage",
            "NOT_MEASURED",
            blocking=True,
            value=None,
            threshold=COVERAGE_FLOOR,
            authority="contract",
        )
    observed = coverage(rows)
    return _check(
        "classifier:coverage",
        "PASS" if observed >= COVERAGE_FLOOR else "FAIL",
        blocking=True,
        value=observed,
        threshold=COVERAGE_FLOOR,
        authority="contract",
    )


def _invalid_gold_checks() -> list[dict[str, Any]]:
    return [
        _check(
            "classifier:gold-integrity",
            "FAIL",
            blocking=True,
            value=None,
            threshold=None,
            authority="contract",
        ),
        _check(
            "classifier:macro-f1",
            "NOT_MEASURED",
            blocking=True,
            value=None,
            threshold=MACRO_F1_FLOOR,
            authority="none",
        ),
        _check(
            "classifier:pbn-precision",
            "NOT_MEASURED",
            blocking=True,
            value=None,
            threshold=PBN_PRECISION_FLOOR,
            authority="none",
        ),
    ]


def bundle_classifier_checks(
    evidence: Sequence[ClassifierEvidence],
) -> list[dict[str, Any]]:
    """Evaluate the classifier quality contract across the complete bundle."""

    predicted = _predicted(evidence)
    gold, duplicate_identity = _gold(evidence)
    if duplicate_identity:
        return _invalid_gold_checks()
    checks: list[dict[str, Any]] = []
    macro_gold = {identity: label for identity, label in gold.items() if "macro_f1" in label.roles}
    macro_measurable = len(macro_gold) == MACRO_F1_SAMPLE_SIZE and set(macro_gold) <= set(predicted)
    if macro_measurable:
        macro_f1 = _macro_f1(predicted, macro_gold)
        macro_approved = all(label.approved for label in macro_gold.values())
        macro_status = _metric_status(
            macro_f1,
            MACRO_F1_FLOOR,
            approved=macro_approved,
        )
        macro_authority = "approved_evidence" if macro_approved else "pending"
    else:
        macro_f1 = None
        macro_status = "NOT_MEASURED"
        macro_authority = "none"
    checks.append(
        _check(
            "classifier:macro-f1",
            macro_status,
            blocking=True,
            value=macro_f1,
            threshold=MACRO_F1_FLOOR,
            authority=macro_authority,
        )
    )
    candidates = {identity: row for identity, row in predicted.items() if _is_pbn_candidate(row)}
    if len(candidates) < PBN_PRECISION_MIN_CANDIDATES:
        checks.append(
            _check(
                "classifier:pbn-precision",
                "NOT_MEASURED",
                blocking=False,
                value=None,
                threshold=PBN_PRECISION_FLOOR,
                authority="contract_not_applicable_below_30",
            )
        )
        return checks
    pbn_gold = {
        identity: label for identity, label in gold.items() if "pbn_precision" in label.roles
    }
    if not set(candidates) <= set(pbn_gold):
        checks.append(
            _check(
                "classifier:pbn-precision",
                "NOT_MEASURED",
                blocking=True,
                value=None,
                threshold=PBN_PRECISION_FLOOR,
                authority="none",
            )
        )
        return checks
    precision = sum(pbn_gold[identity].category == "pbn" for identity in candidates) / len(
        candidates
    )
    precision_approved = all(pbn_gold[identity].approved for identity in candidates)
    checks.append(
        _check(
            "classifier:pbn-precision",
            _metric_status(
                precision,
                PBN_PRECISION_FLOOR,
                approved=precision_approved,
            ),
            blocking=True,
            value=precision,
            threshold=PBN_PRECISION_FLOOR,
            authority="approved_evidence" if precision_approved else "pending",
        )
    )
    return checks
