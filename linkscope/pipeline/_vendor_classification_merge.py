"""Pure priority merge and paired all-donor audit views; no model execution."""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
import re
from typing import Any, Callable, Mapping

from linkscope.modules.classify import (
    METRIC_PBN_PRECISION, PBN_PRECISION_MIN_CANDIDATES, _diagnostics, pbn_candidate_count,
)
from linkscope.pipeline._vendor_classification_policy import POLICY_ID

_CURRENT_WARNING_CODES = {"LOW_CLASSIFICATION_COVERAGE", "OTHER_SHARE_ABOVE_THRESHOLD"}
_STOCK_PBN_DETAIL = re.compile(
    rf"{re.escape(METRIC_PBN_PRECISION)}: (?:"
    rf"PBN-кандидатов (?:0|[1-9][0-9]*) < {PBN_PRECISION_MIN_CANDIDATES}, "
    r"метрика не измеряется"
    rf"|доноров нет, измерять не на чем \(кандидатов 0 < {PBN_PRECISION_MIN_CANDIDATES}\)"
    rf"|PBN-кандидатов (?:0|[1-9][0-9]*) >= {PBN_PRECISION_MIN_CANDIDATES}, "
    r"метрика по-прежнему не измерена)"
)


def _refresh_retained_pbn_detail(retained, fresh, rows) -> None:
    detail = next((item["detail"] for item in fresh if item.get("metric") == METRIC_PBN_PRECISION), None)
    if detail is None:
        # Preserve unmeasured status at and above the sample-size threshold.
        detail = (f"{METRIC_PBN_PRECISION}: PBN-кандидатов {pbn_candidate_count(rows)} >= "
                  f"{PBN_PRECISION_MIN_CANDIDATES}, метрика по-прежнему не измерена")
    for item in retained:
        if (item["code"] == "NOT_MEASURED" and item.get("metric") == METRIC_PBN_PRECISION
                and "subject" not in item and "subjects" not in item
                and _STOCK_PBN_DETAIL.fullmatch(item.get("detail", ""))):
            item["detail"] = detail


def _refresh_current_warnings(document: dict[str, Any]) -> None:
    retained = [item for item in document.get("diagnostics", []) if item["code"] not in _CURRENT_WARNING_CODES]
    fresh = _diagnostics(document["donors"], [])
    current = [item for item in fresh if item["code"] in _CURRENT_WARNING_CODES]
    _refresh_retained_pbn_detail(retained, fresh, document["donors"])
    if "diagnostics" in document or retained or current:
        document["diagnostics"] = [*current, *retained]


def _view(rows: list[Mapping[str, Any]], categories: tuple[str, ...]) -> dict[str, Any]:
    counts = Counter(row["primary_category"] for row in rows)
    return {
        "categories": {category: counts[category] for category in categories},
        "named_coverage": (len(rows) - counts["other"]) / len(rows) if rows else None,
        "unknown_count": counts["other"], "spam_count": sum(row["is_spam"] for row in rows),
    }


def views(documents: Mapping[str, Any], subjects: list[str],
          categories: tuple[str, ...]) -> dict[str, Any]:
    return {name: {
        "aggregate": _view(document["donors"], categories),
        "subjects": {subject: _view([row for row in document["donors"] if row["subject_domain"] == subject], categories)
                     for subject in subjects},
    } for name, document in documents.items()}


def merge(baseline: Mapping[str, Any], packet: Mapping[str, Any], predictions: list[Mapping[str, Any]],
          *, basis_sha256: str, priority: tuple[str, ...], pick_primary: Callable[..., str]
          ) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    document = deepcopy(baseline)
    donor_rows = {item["donor_id"]: item for item in packet["donors"]}
    by_key = {(row["subject_domain"], row["donor_domain"]): row for row in document["donors"]}
    host_rows, conflicts = [], []
    for prediction in predictions:
        donor = donor_rows[prediction["donor_id"]]
        row = by_key[(donor["subject_domain"], donor["donor_domain"])]
        category = prediction["category"]
        host_rows.append(dict(subject_domain=row["subject_domain"], donor_domain=row["donor_domain"],
                              primary_category=category, is_spam=row["is_spam"]))
        if category == "articles":
            conflicting = [item["row_id"] for item in donor["rows"] if item["fields"]["is_content"] is False]
            if conflicting:
                conflicts.append(dict(code="VENDOR_IS_CONTENT_FALSE", donor_id=donor["donor_id"],
                                      subject_domain=donor["subject_domain"], row_ids=conflicting,
                                      supplied_value=False, inference_status="inferred_unverified",
                                      evidence_scope="vendor_record_context",
                                      not_verified=["current_href", "dom_placement"]))
        if category == "other" or category in row["all_categories"]:
            continue
        categories = set(row["all_categories"]) | {category}
        categories.discard("other")
        primary = pick_primary(categories)
        if primary != row["primary_category"]:
            row["confidence"] = 0.0
        row.update(primary_category=primary, all_categories=sorted(categories, key=priority.index),
                   method="llm", needs_human_review=True, model_version=None)
        row["evidence"].append("vendor_host:" + POLICY_ID + ":" + basis_sha256)
        row["evidence"].append("vendor_host:inferred_unverified")
        if category == "pbn":
            row["evidence"].append("vendor_host:pbn_network_inference_not_ownership_proof")
            families = {family["family_id"]: family for family in packet.get("network_families", [])}
            for ref in prediction.get("network_refs", []):
                row["evidence"].append("vendor_host:network_family:" + ref["summary_sha256"])
                family = families.get(ref["family_id"])
                if family is not None:
                    row["evidence"].append("vendor_host:network_basis:" + family["signal_basis"])
                    row["evidence"].append("vendor_host:network_hypothesis_not_purchase_or_dom_proof")
    _refresh_current_warnings(document)
    return document, {"donors": host_rows}, conflicts
