"""No donor sample is not evidence that a type is absent. Runtime: UNEXECUTED."""

from copy import deepcopy

import openpyxl
import pytest

from linkscope.analysis.type_shares import _type_shares
from linkscope.modules.report import SHEET_OFFER, build_workbook
from linkscope.reporting.tariff_options import sample_type_note
from tests.test_report import make_contracts


def test_empty_or_incomplete_full_sample_does_not_claim_type_absence():
    analysis = make_contracts()[0]
    for basis in ("with_spam", "without_spam"):
        for subject in analysis["type_shares"][basis]["competitors"]:
            for entry in subject["categories"].values():
                entry.update(count=0, share=0)
    assert "Нет сопоставимых данных" in sample_type_note(analysis, "articles")
    analysis = make_contracts()[0]
    del analysis["type_shares"]["with_spam"]["competitors"][0]["categories"]["other"]
    assert "Нет сопоставимых данных" in sample_type_note(analysis, "articles")


def test_empty_nonspam_sample_can_still_prove_observed_types_were_filtered():
    analysis = make_contracts()[0]
    for subject in analysis["type_shares"]["without_spam"]["competitors"]:
        for entry in subject["categories"].values():
            entry.update(count=0, share=0)
    assert "отмечены как спам" in sample_type_note(analysis, "articles")


def _sample_contracts(*, sample_count=3, spam=False, category="crowd"):
    """Synthetic donors through the real analysis share owner, not copied averages."""
    contracts = make_contracts()
    analysis, tariffs = contracts[:2]
    domains = [subject["domain"] for subject in analysis["competitors"]]
    donors = [
        {"subject_domain": domain, "donor_domain": f"donor.{domain}",
         "primary_category": category, "is_spam": spam}
        for domain in domains[:sample_count]
    ]
    counts = {domain: {} if spam else {category: 1} for domain in domains[:sample_count]}
    analysis["type_shares"], _fixture = _type_shares(
        analysis["client"]["domain"], domains, counts, donors, empty=False,
    )
    tariffs["type_proportions"] = {"crowd": 0.125}
    return contracts


def _saved_offer(tmp_path, contracts):
    path = tmp_path / "empty-sample.xlsx"
    build_workbook(*contracts, path)
    return openpyxl.load_workbook(path)[SHEET_OFFER]


def test_an_entirely_empty_competitor_sample_publishes_no_mean(tmp_path):
    contracts = _sample_contracts(sample_count=0)
    before = deepcopy(contracts)
    # The real analysis owner persists a numeric placeholder even without a denominator.
    assert contracts[0]["type_shares"]["with_spam"]["competitor_average"]["crowd"]["share"] == 0
    ws = _saved_offer(tmp_path, contracts)
    assert ws["B45"].value == ws["C45"].value == "нет среднего"
    assert "выборка доноров конкурентов пуста" in ws["A51"].value
    assert "после исключения спама доноров в выборке не осталось" in ws["A51"].value
    assert "нет сопоставимых данных о типе" in ws["A51"].value
    assert ws["D45"].value == 0.125  # Saved allocation weight is a separate input.
    assert ws["J36"].value == 2000
    assert contracts == before


def test_a_partial_sample_publishes_the_mean_the_allocator_reads_with_its_denominator(tmp_path):
    """The bridge may not deny a mean that the allocation weight was taken from."""
    contracts = _sample_contracts(sample_count=2)
    average = contracts[0]["type_shares"]["with_spam"]["competitor_average"]["crowd"]
    assert average["share"] == 2 / 3
    ws = _saved_offer(tmp_path, contracts)
    assert ws["B45"].value == ws["C45"].value == 2 / 3
    # The empty third site is disclosed as a zero in the mean, not hidden.
    assert "входят в среднее как ноль" in ws["A51"].value
    assert "нет сопоставимых данных о типе" in ws["A51"].value
    assert ws["D45"].value == 0.125


def test_all_spam_has_unknown_clean_percentage_but_a_known_filtering_explanation(tmp_path):
    ws = _saved_offer(tmp_path, _sample_contracts(spam=True))
    assert ws["B45"].value == 1
    assert ws["C45"].value == "нет среднего"
    assert "после исключения спама доноров в выборке не осталось" in ws["A51"].value
    assert "отмечены как спам" in ws["A51"].value


def test_measured_zero_survives_and_client_sample_does_not_control_competitor_mean(tmp_path):
    # Each competitor has an article, but no crowd donor; the client sample is empty.
    ws = _saved_offer(tmp_path, _sample_contracts(category="articles"))
    assert ws["B45"].value == ws["C45"].value == 0
    assert ws["B46"].value == ws["C46"].value == 1
    assert "не распознан в доступной выборке" in ws["A51"].value


@pytest.mark.parametrize("broken", ["count", "subject", "identity"])
def test_incomplete_or_mismatched_nonspam_samples_do_not_publish_a_mean(tmp_path, broken):
    contracts = _sample_contracts()
    rows = contracts[0]["type_shares"]["without_spam"]["competitors"]
    if broken == "count":
        del rows[0]["categories"]["other"]
    elif broken == "subject":
        rows.pop()
    else:
        rows[0]["domain"] = rows[1]["domain"]
    ws = _saved_offer(tmp_path, contracts)
    assert ws["B45"].value == 1
    assert ws["C45"].value == "нет среднего"
    assert "выборки конкурентов несопоставимы" in ws["A51"].value
    assert "нет сопоставимых данных о типе" in ws["A51"].value


def _basis_rows(ws) -> dict:
    return {
        ws.cell(row, 1).value: row
        for row in range(40, ws.max_row + 1)
        if isinstance(ws.cell(row, 1).value, str)
    }


def test_an_empty_non_spam_sample_shows_no_share_where_the_document_substitutes_zero(tmp_path):
    """0/0 is undefined; analysis serializes 0.0 and the sheet must not repeat it."""
    contracts = _sample_contracts(sample_count=2)
    rows = contracts[0]["type_shares"]["without_spam"]["competitors"]
    empty = [index for index, item in enumerate(rows) if not any(
        (entry or {}).get("count") for entry in item["categories"].values())]
    assert empty, "the fixture must leave one competitor without non-spam donors"
    # The producing code stores a substituted zero, not a missing value.
    assert rows[empty[0]]["categories"]["crowd"]["share"] == 0.0
    ws = _saved_offer(tmp_path, contracts)
    marks = _basis_rows(ws)
    counts = marks["Доноров по типам, шт."]
    shares = marks["Доля типа в выборке без спама"]
    column = 3 + empty[0]  # client column is 2, competitors follow in source order
    assert ws.cell(counts + 1, 1).value == "Крауд"
    assert ws.cell(counts + 1, column).value == 0
    assert ws.cell(shares + 1, column).value == "доля не определена"
    filled = [index for index, item in enumerate(rows) if index not in empty]
    assert ws.cell(shares + 1, 3 + filled[0]).value == 1.0
    note = ws.cell(ws.max_row, 1).value
    assert "доля не определена и измеренным нулём не считается" in note
    assert "в среднее такой сайт входит как ноль" in note
