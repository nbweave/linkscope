"""Refresh retained PBN candidate detail without manufacturing precision."""

from copy import deepcopy

from openpyxl import Workbook
import pytest

from linkscope.modules import classify as classifier
from linkscope.modules.classify_rules import CATEGORY_PRIORITY, pick_primary
from linkscope.narrative.io import canonical_json_bytes
from linkscope.pipeline import _vendor_classification_merge as merger
from linkscope.reporting.warnings import english_phrase, russian_description, sheet_warnings


def row(index, *, category="other", score=0.0):
    return dict(subject_domain="synthetic.example", donor_domain="donor-%s.example" % index,
                primary_category=category, all_categories=[category], pbn_score=score,
                is_spam=False, confidence=0.0, method="rule", needs_human_review=False,
                model_version=None, evidence=[])


def pbn_diagnostics(document):
    return [item for item in document["diagnostics"]
            if item.get("metric") == classifier.METRIC_PBN_PRECISION and item["code"] == "NOT_MEASURED"]


def unrelated_diagnostics(document):
    return [item for item in document["diagnostics"]
            if item["code"] not in merger._CURRENT_WARNING_CODES
            and item.get("metric") != classifier.METRIC_PBN_PRECISION]


def merge_candidates(count, *, source="category", gold_labels=None):
    rows = [row(index) for index in range(max(1, count))]
    diagnostics = classifier._diagnostics(rows, [], gold_labels=gold_labels)
    diagnostics.insert(1, dict(code="API_PARTIAL_DATA", detail="Retained synthetic source limitation.",
                               subjects=["synthetic.example"]))
    if source in {"score", "both"}:
        for item in rows[:count]:
            item["pbn_score"] = classifier.PBN_REVIEW_LOW
    baseline = dict(donors=rows, diagnostics=diagnostics)
    packet = {"donors": [dict(donor_id="d:%s" % index, subject_domain=item["subject_domain"],
                              donor_domain=item["donor_domain"], rows=[])
                         for index, item in enumerate(rows)], "network_families": []}
    predictions = [dict(donor_id="d:%s" % index,
                        category="pbn" if source in {"category", "both"} and index < count else "other",
                        network_refs=[]) for index in range(len(rows))]
    original = canonical_json_bytes(baseline)
    result, _, _ = merger.merge(baseline, packet, predictions, basis_sha256="a" * 64,
                                priority=CATEGORY_PRIORITY, pick_primary=pick_primary)
    assert canonical_json_bytes(baseline) == original
    assert [item["pbn_score"] for item in result["donors"]] == [item["pbn_score"] for item in rows]
    return result, baseline


@pytest.mark.parametrize("count", [0, 1, 29, 30, 31])
@pytest.mark.parametrize("source", ["category", "score", "both"])
def test_candidate_detail_tracks_current_predicate_and_retains_unmeasured(count, source):
    current, baseline = merge_candidates(count, source=source)
    assert classifier.pbn_candidate_count(current["donors"]) == count
    before, after = pbn_diagnostics(baseline), pbn_diagnostics(current)
    assert len(before) == len(after) == 1
    assert {key: value for key, value in after[0].items() if key != "detail"} == {
        key: value for key, value in before[0].items() if key != "detail"}
    threshold = classifier.PBN_PRECISION_MIN_CANDIDATES
    if count < threshold:
        expected = classifier._acceptance_not_measured(current["donors"])
        assert after[0]["detail"] == next(item["detail"] for item in expected
                                          if item["metric"] == classifier.METRIC_PBN_PRECISION)
    else:
        assert f"PBN-кандидатов {count} >= {threshold}" in after[0]["detail"]
        assert "по-прежнему не измерена" in after[0]["detail"]
        assert not any(item.get("metric") == classifier.METRIC_PBN_PRECISION
                       for item in classifier._diagnostics(current["donors"], []))
    assert canonical_json_bytes(unrelated_diagnostics(current)) == canonical_json_bytes(unrelated_diagnostics(baseline))
    refreshed = deepcopy(current)
    merger._refresh_current_warnings(refreshed)
    assert canonical_json_bytes(refreshed) == canonical_json_bytes(current)


@pytest.mark.parametrize("gold_labels", [None, {"independently-labelled.example": "articles"}])
def test_retained_not_measured_does_not_establish_absence_of_all_gold_labels(gold_labels):
    current, baseline = merge_candidates(classifier.PBN_PRECISION_MIN_CANDIDATES, gold_labels=gold_labels)
    assert len(pbn_diagnostics(baseline)) == len(pbn_diagnostics(current)) == 1
    diagnostic = pbn_diagnostics(current)[0]
    display = russian_description(diagnostic["code"], diagnostic["detail"])
    assert "не измерена" in display
    assert "само по себе не подтверждает точность" in display
    assert "нет размеченной" not in diagnostic["detail"]
    assert "нет проверенных" not in display
    assert "данных для оценки недостаточно" not in display


def test_exact_candidate_predicate_counts_category_or_score_only_once():
    threshold = classifier.PBN_REVIEW_LOW
    rows = [row(0, category="pbn"), row(1, score=threshold), row(2, category="pbn", score=threshold),
            row(3, score=threshold - 0.001), row(4, score="not-a-score")]
    document = dict(donors=rows, diagnostics=classifier._diagnostics([row(0)], []))
    original_rows = canonical_json_bytes(rows)
    merger._refresh_current_warnings(document)
    assert classifier.pbn_candidate_count(rows) == 3
    assert "PBN-кандидатов 3 <" in pbn_diagnostics(document)[0]["detail"]
    assert canonical_json_bytes(document["donors"]) == original_rows


def test_candidate_independent_precision_reason_and_other_metrics_are_preserved():
    diagnostics = [
        dict(code="NOT_MEASURED", metric=classifier.METRIC_PBN_PRECISION,
             detail="pbn_precision: independently labelled reference set is incomplete"),
        dict(code="NOT_AVAILABLE", metric=classifier.METRIC_PBN_PRECISION,
             detail="Retained synthetic unavailable measurement."),
        dict(code="NOT_MEASURED", metric="another_metric", detail="Retained unrelated uncertainty."),
    ]
    document = dict(donors=[row(0, category="pbn")], diagnostics=deepcopy(diagnostics))
    merger._refresh_current_warnings(document)
    retained = [item for item in document["diagnostics"] if item["code"] not in merger._CURRENT_WARNING_CODES]
    assert canonical_json_bytes(retained) == canonical_json_bytes(diagnostics)


@pytest.mark.parametrize("count", [1, 30, 31])
def test_refresh_does_not_add_an_absent_precision_diagnostic(count):
    document = dict(donors=[row(index, category="pbn") for index in range(count)], diagnostics=[])
    merger._refresh_current_warnings(document)
    assert pbn_diagnostics(document) == []


def test_duplicate_retained_diagnostics_keep_identity_subjects_and_order():
    original = classifier._acceptance_not_measured([row(0)])
    pbn = next(item for item in original if item["metric"] == classifier.METRIC_PBN_PRECISION)
    diagnostics = [dict(pbn, subjects=["first.example"]),
                   dict(code="API_PARTIAL_DATA", detail="Retained marker.", subjects=["middle.example"]),
                   dict(pbn, subjects=["last.example"])]
    document = dict(donors=[row(0, category="pbn")], diagnostics=deepcopy(diagnostics))
    merger._refresh_current_warnings(document)
    retained = [item for item in document["diagnostics"] if item["code"] not in merger._CURRENT_WARNING_CODES]
    assert [{key: value for key, value in item.items() if key != "detail"} for item in retained] == [
        {key: value for key, value in item.items() if key != "detail"} for item in diagnostics]
    assert len(pbn_diagnostics(document)) == 2
    assert canonical_json_bytes(retained) == canonical_json_bytes(diagnostics)


@pytest.mark.parametrize("local_candidates", [0, 1])
@pytest.mark.parametrize("scope", [{"subjects": ["client.example"]}, {"subject": "client.example"}])
def test_subject_scoped_stock_detail_preserves_its_scope_with_foreign_candidates(local_candidates, scope):
    local = [dict(row(0, category="pbn" if local_candidates else "other"), subject_domain="client.example")]
    foreign = [dict(row(index + 1, category="pbn"), subject_domain="foreign.example")
               for index in range(classifier.PBN_PRECISION_MIN_CANDIDATES)]
    diagnostic = next(item for item in classifier._acceptance_not_measured(local)
                      if item["metric"] == classifier.METRIC_PBN_PRECISION)
    diagnostic.update(scope)
    baseline = dict(donors=[*local, *foreign], diagnostics=[diagnostic])
    original = canonical_json_bytes(baseline)
    document = deepcopy(baseline)
    assert classifier.pbn_candidate_count(local) == local_candidates
    assert classifier.pbn_candidate_count(document["donors"]) >= classifier.PBN_PRECISION_MIN_CANDIDATES
    merger._refresh_current_warnings(document)
    assert canonical_json_bytes(pbn_diagnostics(document)) == canonical_json_bytes([diagnostic])
    assert canonical_json_bytes(baseline) == original
    retained = deepcopy(document)
    merger._refresh_current_warnings(retained)
    assert canonical_json_bytes(retained) == canonical_json_bytes(document)


@pytest.mark.parametrize("detail", [
    "pbn_precision: PBN-кандидатов 0; независимая контрольная разметка неполна",
    "pbn_precision: PBN-кандидатов 0 < 30, метрика не измеряется; независимая разметка неполна",
    "pbn_precision: доноров нет, измерять не на чем; независимая контрольная разметка неполна",
    "pbn_precision: PBN-кандидатов 30 >= 30, метрика по-прежнему не измерена; ручная проверка не завершена",
])
def test_custom_candidate_prefixed_reason_is_preserved_exactly(detail):
    diagnostic = dict(code="NOT_MEASURED", metric=classifier.METRIC_PBN_PRECISION, detail=detail)
    baseline = dict(donors=[row(0, category="pbn")], diagnostics=[diagnostic])
    original = canonical_json_bytes(baseline)
    document = deepcopy(baseline)
    merger._refresh_current_warnings(document)
    assert canonical_json_bytes(pbn_diagnostics(document)) == canonical_json_bytes([diagnostic])
    assert canonical_json_bytes(baseline) == original


def test_duplicate_aggregate_stock_diagnostics_refresh_without_deduplication():
    pbn = next(item for item in classifier._acceptance_not_measured([row(0)])
               if item["metric"] == classifier.METRIC_PBN_PRECISION)
    diagnostics = [deepcopy(pbn), dict(code="API_PARTIAL_DATA", detail="Retained marker."), deepcopy(pbn)]
    document = dict(donors=[row(0, category="pbn")], diagnostics=deepcopy(diagnostics))
    merger._refresh_current_warnings(document)
    retained = [item for item in document["diagnostics"] if item["code"] not in merger._CURRENT_WARNING_CODES]
    assert [{key: value for key, value in item.items() if key != "detail"} for item in retained] == [
        {key: value for key, value in item.items() if key != "detail"} for item in diagnostics]
    assert retained[1] == diagnostics[1]
    assert len(pbn_diagnostics(document)) == 2
    assert all("PBN-кандидатов 1 <" in item["detail"] for item in pbn_diagnostics(document))


@pytest.mark.parametrize("empty", [False, True])
def test_zero_candidates_localize_without_inventing_measured_precision(empty):
    rows = [] if empty else [row(0)]
    document = dict(donors=rows, diagnostics=classifier._diagnostics(rows, []))
    merger._refresh_current_warnings(document)
    diagnostic = pbn_diagnostics(document)[0]
    display = russian_description(diagnostic["code"], diagnostic["detail"])
    assert "Точность распознавания сетей сайтов не измерена" in display
    assert "кандидатов 0" in display
    assert ("доноров нет" in display) is empty
    assert english_phrase(display) is None


@pytest.mark.parametrize("count", [1, 29, 30, 31])
def test_workbook_copy_preserves_code_and_displays_current_count(count):
    current, baseline = merge_candidates(count)
    diagnostic = pbn_diagnostics(current)[0]
    original = canonical_json_bytes(current)
    workbook = Workbook()
    sheet = sheet_warnings(workbook, [diagnostic, dict(code="API_PARTIAL_DATA", detail="Unrelated marker.")])
    assert sheet["A4"].value == "NOT_MEASURED" and sheet["A5"].value == "API_PARTIAL_DATA"
    display = sheet["C4"].value
    assert f"кандидатов {count}" in display
    assert str(classifier.PBN_PRECISION_MIN_CANDIDATES) in display
    assert "не измерена" in display
    assert english_phrase(display) is None
    assert "pbn_precision" not in display and "TZ" not in display
    if count >= classifier.PBN_PRECISION_MIN_CANDIDATES:
        assert "само по себе не подтверждает точность" in display
    assert canonical_json_bytes(current) == original
    assert "PBN-кандидатов 0 <" in pbn_diagnostics(baseline)[0]["detail"]
    workbook.close()
