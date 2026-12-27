"""Current-view classification warnings after an actual offline host merge.

Synthetic source/DOM/host fixtures exercise real merge, continuation, launcher
and report owners. Coverage uses every donor including spam. Thresholds remain
the existing classifier's; no gold, accuracy or acceptance is inferred. The
frozen baseline and unrelated diagnostics remain audit evidence, never repaired.
"""

from __future__ import annotations

from collections import Counter
from copy import deepcopy

# Import while the process-wide offline guard preserves socket.socket as a
# class; the per-test constructor guard otherwise breaks SSL's lazy subclass.
import ssl  # noqa: F401

import pytest

from linkscope.launch import runtime, security
from linkscope.modules import classify as classifier
from linkscope.modules.classify_rules import CATEGORIES, CATEGORY_PRIORITY, pick_primary
from linkscope.narrative.io import canonical_json_bytes
from linkscope.pipeline import _vendor_classification_merge as merger
from linkscope.pipeline import runner
from linkscope.pipeline.report_binding import is_valid_bound_report
from tests.donor_read_fakes import write_author_response
from tests.offline_ahrefs import block_sockets
from tests.test_portable_launch_vendor_classification import start_host
from tests.test_vendor_classification_continuation import bomb, predicted
from tests.test_vendor_context_collection import (
    CLIENT, RIVALS, complete, owner, read, ready, walk,
)


CURRENT_WARNING_CODES = {"LOW_CLASSIFICATION_COVERAGE", "OTHER_SHARE_ABOVE_THRESHOLD"}


@pytest.fixture(autouse=True)
def offline():
    with block_sockets():
        yield


def _warnings(document):
    return [item for item in document["diagnostics"] if item["code"] in CURRENT_WARNING_CODES]


def _assert_current_warning_coherence(document):
    rows = document["donors"]
    assert classifier.COVERAGE_FLOOR == 0.50
    assert classifier.OTHER_SHARE_THRESHOLD == 0.20
    # The unchanged deterministic diagnostic owner defines warning fields and
    # scopes. Compare its current-row result rather than pinning Russian prose.
    expected = [item for item in classifier._diagnostics(rows, [])
                if item["code"] in CURRENT_WARNING_CODES]
    assert _warnings(document) == expected


def _assert_all_donor_counts(outdir, document, *, named, spam=4):
    counts = Counter(row["primary_category"] for row in document["donors"])
    assert len(document["donors"]) == sum(counts.values()) == 20
    assert counts["other"] == 20 - named
    assert sum(row["is_spam"] is True for row in document["donors"]) == spam
    audit = read(outdir / "vendor-classification.json")
    views = [item for item in walk(audit) if isinstance(item, dict)
             and isinstance(item.get("categories"), dict) and set(item["categories"]) == set(CATEGORIES)]
    aggregate = [item for item in views if sum(item["categories"].values()) == 20]
    assert len(aggregate) >= 4
    assert all(item["spam_count"] == spam for item in aggregate)
    current = [item for item in aggregate
               if Counter(item["categories"]) == Counter({key: counts[key] for key in CATEGORIES})]
    assert current and all(item["named_coverage"] == named / 20 for item in current)


def _apply(outdir, monkeypatch, prediction):
    _, _, _, handoff = ready(outdir, monkeypatch, reads=True)
    path = outdir / "classification-baseline.json"
    original = path.read_bytes()
    baseline = read(path)
    complete(handoff, predictions=prediction)
    owner().apply_handoff(outdir, handoff)
    assert path.read_bytes() == original
    assert read(path) == baseline
    return read(outdir / "classified.json"), baseline


def _assert_terminal_financial_other_scope(outdir, final, finished):
    from linkscope.analysis import diagnostics as analysis_diagnostics
    from linkscope.analysis.subjects import _SubjectIn

    analysis = read(outdir / "analysis.json")
    record = read(outdir / "run.json")
    subjects = (CLIENT, *RIVALS)
    counts = {}
    financial = analysis["type_shares"]["without_spam"]
    facts = {item["domain"]: item for item in [financial["client"], *financial["competitors"]]}
    assert analysis_diagnostics.OTHER_SHARE_THRESHOLD == 0.20
    for subject in subjects:
        nonspam = [row for row in final["donors"] if row["subject_domain"] == subject and not row["is_spam"]]
        counts[subject] = Counter(row["primary_category"] for row in nonspam)
        assert len(nonspam) == 4 and counts[subject]["other"] == 1
        assert facts[subject]["categories"] == {
            category: {"count": counts[subject][category], "share": counts[subject][category] / 4}
            for category in CATEGORIES
        }
    expected = analysis_diagnostics._other_share_diagnostics(
        [_SubjectIn(domain=subject, input_host=None) for subject in subjects], counts,
    )
    assert len(expected) == 4 and {tuple(item["subjects"]) for item in expected} == {(subject,) for subject in subjects}
    analysis_other = [item for item in analysis["diagnostics"] if item["code"] == "OTHER_SHARE_ABOVE_THRESHOLD"]
    assert analysis_other == expected
    run_other = [item for item in record["diagnostics"] if item["code"] == "OTHER_SHARE_ABOVE_THRESHOLD"]
    assert run_other == [{"code": item["code"], "message": item["detail"], "subject": item["subjects"][0]}
                         for item in expected]
    assert "LOW_CLASSIFICATION_COVERAGE" not in finished["codes"]
    assert not any(item["code"] == "LOW_CLASSIFICATION_COVERAGE" for item in record["diagnostics"])
    assert CURRENT_WARNING_CODES & set(finished["codes"]) == {item["code"] for item in expected}


def test_actual_no_budget_wrapper_final_report_uses_combined_coverage_warnings(tmp_path, monkeypatch):
    run, outdir, handoff, _, observations = start_host(tmp_path, monkeypatch, no_budget=True)
    baseline_path = outdir / "classification-baseline.json"
    baseline_bytes = baseline_path.read_bytes()
    baseline = read(baseline_path)
    assert classifier.coverage(baseline["donors"]) == pytest.approx(0.20)
    assert CURRENT_WARNING_CODES <= {item["code"] for item in baseline["diagnostics"]}
    complete(handoff, predictions=predicted)
    monkeypatch.setattr(runner, "resolve_source", bomb)
    monkeypatch.setattr(security, "authorize", bomb)
    continued = runtime.continue_classification(run)
    assert continued["status"] == "AWAITING_HOST_RESPONSE", continued
    write_author_response(outdir / ".narrative-handoff")
    finished = runtime.finish(run)
    assert finished["returncode"] == 0 and finished["provisional_report"], finished
    assert finished["report"] is None and finished["client_approved"] is False
    assert is_valid_bound_report(outdir / "report.xlsx")
    assert len(observations[2]) == len(observations[1]) == 1
    assert baseline_path.read_bytes() == baseline_bytes
    assert read(baseline_path)["diagnostics"] == baseline["diagnostics"]
    final = read(outdir / "classified.json")
    _assert_all_donor_counts(outdir, final, named=16)
    assert classifier.coverage(final["donors"]) == 0.80
    assert classifier.other_share(final["donors"]) == 0.20
    classified_codes = {item["code"] for item in _warnings(final)}
    assert classified_codes == set()
    _assert_current_warning_coherence(final)
    _assert_terminal_financial_other_scope(outdir, final, finished)
    assert "NOT_MEASURED" in finished["codes"]


def test_low_combined_coverage_warning_has_current_value_and_subject_scope(tmp_path, monkeypatch):
    def predictions(donor):
        subject, domain = donor["subject_domain"], donor["donor_domain"]
        if subject == CLIENT and domain.startswith(("story-", "spam-")):
            return "articles"
        if subject == RIVALS[0] and domain.startswith("story-"):
            return "articles"
        return "other"

    final, baseline = _apply(tmp_path, monkeypatch, predictions)
    _assert_all_donor_counts(tmp_path, final, named=7)
    assert classifier.coverage(final["donors"]) == 0.35
    assert classifier.coverage(baseline["donors"]) == pytest.approx(0.20)
    _assert_current_warning_coherence(final)
    low = [item for item in _warnings(final) if item["code"] == "LOW_CLASSIFICATION_COVERAGE"]
    assert len(low) == 1 and set(low[0]["subjects"]) == set(RIVALS)
    assert {item["code"] for item in _warnings(final)} == CURRENT_WARNING_CODES


def test_exact_half_coverage_keeps_floor_and_other_share_threshold_unchanged(tmp_path, monkeypatch):
    def predictions(donor):
        if donor["donor_domain"].startswith("story-"):
            return "articles"
        if donor["subject_domain"] in {CLIENT, RIVALS[0]} and donor["donor_domain"].startswith("talk-"):
            return "crowd"
        return "other"

    final, baseline = _apply(tmp_path, monkeypatch, predictions)
    _assert_all_donor_counts(tmp_path, final, named=10)
    assert classifier.coverage(final["donors"]) == classifier.COVERAGE_FLOOR == 0.50
    assert classifier.other_share(final["donors"]) == 0.50 > classifier.OTHER_SHARE_THRESHOLD
    assert classifier.coverage(baseline["donors"]) == pytest.approx(0.20)
    _assert_current_warning_coherence(final)
    assert {item["code"] for item in _warnings(final)} == {"OTHER_SHARE_ABOVE_THRESHOLD"}


def test_real_merge_preserves_partial_and_unmeasured_diagnostics_and_baseline_input(tmp_path, monkeypatch):
    _, _, _, handoff = ready(tmp_path, monkeypatch, reads=True, row_changes={"is_spam": None})
    baseline_path = tmp_path / "classification-baseline.json"
    baseline_bytes = baseline_path.read_bytes()
    baseline = read(baseline_path)
    original_input = deepcopy(baseline)
    unrelated = [item for item in baseline["diagnostics"] if item["code"] not in CURRENT_WARNING_CODES]
    assert "API_PARTIAL_DATA" in {item["code"] for item in unrelated}
    unmeasured_metrics = {item.get("metric") for item in unrelated if item["code"] == "NOT_MEASURED"}
    assert unmeasured_metrics == {"macro_f1", "pbn_precision"}
    complete(handoff, predictions=predicted)
    validated = owner().validate_handoff(handoff, outdir=tmp_path)
    final, _, _ = merger.merge(
        baseline, read(handoff / "packet.json"), validated["predictions"],
        basis_sha256="f" * 64, priority=CATEGORY_PRIORITY, pick_primary=pick_primary,
    )
    retained = [item for item in final["diagnostics"] if item["code"] not in CURRENT_WARNING_CODES]
    assert canonical_json_bytes(retained) == canonical_json_bytes(unrelated)
    assert baseline == original_input and baseline_path.read_bytes() == baseline_bytes
    assert len(final["donors"]) == len(baseline["donors"]) == 20
    assert [(item["subject_domain"], item["donor_domain"], item["is_spam"], item["pbn_score"])
            for item in final["donors"]] == [
        (item["subject_domain"], item["donor_domain"], item["is_spam"], item["pbn_score"])
        for item in baseline["donors"]]
