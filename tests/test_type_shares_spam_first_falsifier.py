"""Falsifier for the spam-first type share table, the showcase sheet's canonical view.

Written from the contract only, before the implementation existed. Every test
states a number or a refusal the contract fixes; none is a smoke test.
"""

from __future__ import annotations

from copy import deepcopy

import openpyxl
import pytest
from openpyxl import Workbook

from linkscope.analysis.constants import SCHEMA_CATEGORIES
from linkscope.analysis.type_shares import _type_shares
from linkscope.reporting.contracts import TYPE_SHARE_KEYS
from linkscope.reporting.type_shares import (
    SPAM_FIRST_ROWS,
    UNDEFINED_SHARE,
    SpamFirstRefused,
    render_type_shares_spam_first_block,
    spam_first_partition,
)

EXPECTED_ROWS = (
    "spam", "crowd", "articles", "submits", "pbn", "web3", "regional_directory", "other",
)
EXPECTED_LABELS = [
    "Спам", "Крауд", "Статьи", "Сабмиты", "PBN", "WEB 3.0", "Региональные каталоги", "Прочее",
]


def _cats(**counts):
    """Category block; recorded shares are readable but the code must not trust them."""
    total = sum(counts.values())
    return {
        key: {"count": counts.get(key, 0), "share": (counts.get(key, 0) / total) if total else 0.0}
        for key in SCHEMA_CATEGORIES
    }


def _subject(domain, *, full, spam, clean):
    """One subject in both bases: full = with_spam counts, clean = without_spam counts."""
    with_spam = {
        "domain": domain, "categories": _cats(**full), "spam": {"count": spam, "share": 0.0},
    }
    without_spam = {"domain": domain, "categories": _cats(**clean)}
    return with_spam, without_spam


def _doc(client, competitors, *, average=None):
    """client / competitors are (domain, full, spam, clean) tuples."""
    c_w, c_wo = _subject(client[0], full=client[1], spam=client[2], clean=client[3])
    pairs = [_subject(d, full=f, spam=s, clean=c) for d, f, s, c in competitors]
    without = {"client": c_wo, "competitors": [p[1] for p in pairs]}
    if average is not None:
        without["competitor_average"] = average
    return {
        "type_shares": {
            "with_spam": {
                "client": c_w, "competitors": [p[0] for p in pairs], "competitor_average": {},
            },
            "without_spam": without,
        }
    }


def _a():
    return ("a.com", {"other": 100}, 97, {"other": 3})


def _b():
    return (
        "b.com",
        {"crowd": 1, "submits": 3, "regional_directory": 1, "other": 95},
        81,
        {"crowd": 1, "submits": 2, "regional_directory": 1, "other": 15},
    )


def _base():
    return _doc(_a(), [_b(), ("c.com", {"crowd": 4, "other": 6}, 2, {"crowd": 4, "other": 4})])


# ---------------------------------------------------------------- constants


def test_row_constant_is_spam_first_then_schema_order():
    assert tuple(SPAM_FIRST_ROWS) == EXPECTED_ROWS
    assert tuple(SPAM_FIRST_ROWS[1:]) == tuple(k for k, _ in TYPE_SHARE_KEYS)
    assert "homepage" not in SPAM_FIRST_ROWS


def test_refusal_is_a_value_error():
    assert issubclass(SpamFirstRefused, ValueError)


# ---------------------------------------------------------------- partition: numbers


def test_subject_a_same_sample_numbers():
    row = spam_first_partition(_doc(_a(), [_b()]))["client"]
    assert row["domain"] == "a.com"
    assert row["sample"] == 100
    assert row["counts"] == {
        "spam": 97, "crowd": 0, "articles": 0, "submits": 0, "pbn": 0, "web3": 0,
        "regional_directory": 0, "other": 3,
    }
    assert row["shares"]["spam"] == pytest.approx(0.97)
    assert row["shares"]["other"] == pytest.approx(0.03)
    assert row["shares"]["crowd"] == 0.0
    assert row["nonspam"] == 3
    assert row["nonspam_other"]["count"] == 3
    assert row["nonspam_other"]["share"] == pytest.approx(1.0)


def test_subject_b_same_sample_numbers():
    row = spam_first_partition(_doc(_a(), [_b()]))["competitors"][0]
    assert row["domain"] == "b.com"
    assert row["sample"] == 100
    assert row["counts"]["spam"] == 81
    assert row["counts"]["other"] == 15
    assert row["counts"]["submits"] == 2
    assert row["counts"]["crowd"] == 1
    assert row["counts"]["regional_directory"] == 1
    assert row["shares"]["submits"] == pytest.approx(0.02)
    assert row["nonspam"] == 19
    assert row["nonspam_other"]["count"] == 15
    assert row["nonspam_other"]["share"] == pytest.approx(15 / 19)


def test_partition_keys_are_exactly_the_contract_keys():
    out = spam_first_partition(_base())
    assert set(out) == {"client", "competitors", "competitor_average"}
    for row in (out["client"], *out["competitors"]):
        assert set(row) == {"domain", "sample", "counts", "shares", "nonspam", "nonspam_other"}
        assert set(row["counts"]) == set(EXPECTED_ROWS)
        assert set(row["shares"]) == set(EXPECTED_ROWS)
        assert set(row["nonspam_other"]) == {"count", "share"}


def test_identity_counts_sum_to_sample_for_every_subject():
    out = spam_first_partition(_base())
    for row in (out["client"], *out["competitors"]):
        assert sum(row["counts"][k] for k in SPAM_FIRST_ROWS) == row["sample"]
        assert row["counts"]["spam"] + row["nonspam"] == row["sample"]
        assert row["nonspam"] == sum(row["counts"][k] for k in SPAM_FIRST_ROWS if k != "spam")
        assert sum(row["shares"].values()) == pytest.approx(1.0)


def test_competitor_order_follows_with_spam_not_without_spam():
    doc = _base()
    doc["type_shares"]["without_spam"]["competitors"].reverse()
    out = spam_first_partition(doc)
    assert [r["domain"] for r in out["competitors"]] == ["b.com", "c.com"]
    # numbers are matched by domain, not by position
    assert out["competitors"][0]["counts"]["other"] == 15
    assert out["competitors"][1]["counts"]["other"] == 4


def test_counts_come_from_the_counts_not_the_recorded_shares():
    doc = _base()
    for basis in ("with_spam", "without_spam"):
        block = doc["type_shares"][basis]
        for subject in (block["client"], *block["competitors"]):
            for entry in subject["categories"].values():
                entry["share"] = 0.5
    out = spam_first_partition(doc)
    assert out["client"]["shares"]["spam"] == pytest.approx(0.97)
    assert out["client"]["nonspam_other"]["share"] == pytest.approx(1.0)


# ---------------------------------------------------------------- partition: none / empty / zero


@pytest.mark.parametrize("doc", [{}, {"type_shares": None}, {"type_shares": []}, {"type_shares": "x"}])
def test_missing_or_non_mapping_type_shares_gives_none(doc):
    assert spam_first_partition(doc) is None


@pytest.mark.parametrize("missing", ["with_spam", "without_spam"])
def test_missing_basis_gives_none(missing):
    doc = _base()
    del doc["type_shares"][missing]
    assert spam_first_partition(doc) is None


@pytest.mark.parametrize("basis", ["with_spam", "without_spam"])
@pytest.mark.parametrize("bad", [None, [], "x", 3])
def test_non_mapping_basis_gives_none(basis, bad):
    doc = _base()
    doc["type_shares"][basis] = bad
    assert spam_first_partition(doc) is None


def test_empty_sample_has_none_shares_and_measured_zero_counts_without_refusal():
    row = spam_first_partition(_doc(_a(), [("e.com", {}, 0, {})]))["competitors"][0]
    assert row["sample"] == 0
    assert row["counts"] == {k: 0 for k in EXPECTED_ROWS}
    assert row["shares"] == {k: None for k in EXPECTED_ROWS}
    assert row["nonspam"] == 0
    assert row["nonspam_other"]["count"] == 0
    assert row["nonspam_other"]["share"] is None


def test_measured_zero_is_a_zero_share_not_none():
    row = spam_first_partition(_doc(_a(), [_b()]))["client"]
    assert row["shares"]["crowd"] == 0.0
    assert row["shares"]["crowd"] is not None
    assert row["counts"]["crowd"] == 0


def test_all_spam_subject_has_defined_shares_but_undefined_nonspam_other():
    row = spam_first_partition(_doc(_a(), [("s.com", {"other": 5}, 5, {})]))["competitors"][0]
    assert row["sample"] == 5
    assert row["shares"]["spam"] == pytest.approx(1.0)
    assert row["nonspam"] == 0
    assert row["nonspam_other"] == {"count": 0, "share": None}


def test_spam_donors_sit_under_their_primary_category_in_the_full_basis():
    # 4 donors; 1 is spam whose primary category is crowd, so with_spam crowd is 3.
    doc = _doc(("a.com", {"crowd": 3, "other": 1}, 1, {"crowd": 2, "other": 1}), [])
    row = spam_first_partition(doc)["client"]
    assert row["sample"] == 4
    assert row["counts"]["spam"] == 1
    assert row["counts"]["crowd"] == 2
    assert row["nonspam"] == 3


# ---------------------------------------------------------------- partition: average


def test_no_competitors_gives_no_average():
    out = spam_first_partition(_doc(_a(), []))
    assert out["competitors"] == []
    assert out["competitor_average"] is None


def test_average_is_mean_of_subject_shares_not_pooled_counts():
    big = ("big.com", {"other": 1000}, 100, {"other": 900})
    small = ("small.com", {"other": 10}, 9, {"other": 1})
    avg = spam_first_partition(_doc(_a(), [big, small]))["competitor_average"]
    assert avg["subjects"] == 2
    assert avg["sampled"] == 2
    assert avg["counts"]["spam"] == pytest.approx((100 + 9) / 2)
    assert avg["counts"]["other"] == pytest.approx((900 + 1) / 2)
    assert avg["shares"]["spam"] == pytest.approx((0.1 + 0.9) / 2)
    assert avg["shares"]["other"] == pytest.approx((0.9 + 0.1) / 2)
    # pooled would be 109 / 1010
    assert avg["shares"]["spam"] != pytest.approx(109 / 1010)


def test_average_excludes_the_client():
    avg = spam_first_partition(_doc(_a(), [_b()]))["competitor_average"]
    assert avg["subjects"] == 1
    assert avg["counts"]["spam"] == pytest.approx(81)
    assert avg["shares"]["spam"] == pytest.approx(0.81)
    assert avg["counts"]["other"] == pytest.approx(15)


def test_empty_competitor_adds_zero_to_share_mean_and_is_counted_in_subjects_only():
    empty = ("e.com", {}, 0, {})
    avg = spam_first_partition(_doc(_a(), [_b(), empty]))["competitor_average"]
    assert avg["subjects"] == 2
    assert avg["sampled"] == 1
    assert avg["shares"]["spam"] == pytest.approx(0.81 / 2)
    assert avg["shares"]["other"] == pytest.approx(0.15 / 2)
    assert avg["counts"]["spam"] == pytest.approx(81 / 2)
    assert avg["counts"]["other"] == pytest.approx(15 / 2)


def test_all_empty_competitors_average_is_zero_with_sampled_zero():
    doc = _doc(_a(), [("e.com", {}, 0, {}), ("f.com", {}, 0, {})])
    avg = spam_first_partition(doc)["competitor_average"]
    assert avg["subjects"] == 2
    assert avg["sampled"] == 0
    assert all(avg["shares"][k] == 0.0 for k in EXPECTED_ROWS)
    assert all(avg["counts"][k] == 0 for k in EXPECTED_ROWS)


def test_average_nonspam_other_is_taken_exactly_as_recorded():
    recorded = {"other": {"count": 7.25, "share": 0.3125}}
    out = spam_first_partition(_doc(_a(), [_b()], average=recorded))
    assert out["competitor_average"]["nonspam_other"] == {"count": 7.25, "share": 0.3125}


def test_average_nonspam_other_is_none_when_not_recorded():
    out = spam_first_partition(_doc(_a(), [_b()]))
    assert out["competitor_average"]["nonspam_other"] is None
    partial = {"crowd": {"count": 1, "share": 1.0}}
    out = spam_first_partition(_doc(_a(), [_b()], average=partial))
    assert out["competitor_average"]["nonspam_other"] is None


# ---------------------------------------------------------------- partition: refusals


def test_refuses_a_different_client_domain():
    doc = _base()
    doc["type_shares"]["without_spam"]["client"]["domain"] = "other-client.com"
    with pytest.raises(SpamFirstRefused):
        spam_first_partition(doc)


def test_refuses_a_different_competitor_domain():
    doc = _base()
    doc["type_shares"]["without_spam"]["competitors"][1]["domain"] = "z.com"
    with pytest.raises(SpamFirstRefused):
        spam_first_partition(doc)


@pytest.mark.parametrize("basis", ["with_spam", "without_spam"])
def test_refuses_a_competitor_present_in_only_one_basis(basis):
    doc = _base()
    doc["type_shares"][basis]["competitors"].pop()
    with pytest.raises(SpamFirstRefused):
        spam_first_partition(doc)


@pytest.mark.parametrize("basis", ["with_spam", "without_spam"])
def test_refuses_a_repeated_competitor_domain_within_a_basis(basis):
    doc = _base()
    comps = doc["type_shares"][basis]["competitors"]
    comps[1]["domain"] = comps[0]["domain"]
    with pytest.raises(SpamFirstRefused):
        spam_first_partition(doc)


def test_refuses_a_competitor_repeating_the_client_domain_in_both_bases():
    doc = _base()
    for basis in ("with_spam", "without_spam"):
        doc["type_shares"][basis]["competitors"][0]["domain"] = "a.com"
    with pytest.raises(SpamFirstRefused):
        spam_first_partition(doc)


def test_refuses_a_repeated_domain_even_when_both_bases_repeat_it():
    doc = _base()
    for basis in ("with_spam", "without_spam"):
        doc["type_shares"][basis]["competitors"][1]["domain"] = "b.com"
    with pytest.raises(SpamFirstRefused):
        spam_first_partition(doc)


@pytest.mark.parametrize("basis", ["with_spam", "without_spam"])
@pytest.mark.parametrize("category", SCHEMA_CATEGORIES)
@pytest.mark.parametrize("who", ["client", "competitor"])
def test_refuses_any_missing_category_entry(basis, category, who):
    doc = _base()
    block = doc["type_shares"][basis]
    subject = block["client"] if who == "client" else block["competitors"][0]
    del subject["categories"][category]
    with pytest.raises(SpamFirstRefused):
        spam_first_partition(doc)


@pytest.mark.parametrize("bad", [3.0, True, False, -1, "3", None, 2.5])
@pytest.mark.parametrize("basis", ["with_spam", "without_spam"])
def test_refuses_a_count_that_is_not_a_non_negative_int(basis, bad):
    doc = _base()
    doc["type_shares"][basis]["competitors"][0]["categories"]["crowd"]["count"] = bad
    with pytest.raises(SpamFirstRefused):
        spam_first_partition(doc)


def test_refuses_a_category_entry_without_a_count_key():
    doc = _base()
    doc["type_shares"]["with_spam"]["client"]["categories"]["crowd"] = {"share": 0.0}
    with pytest.raises(SpamFirstRefused):
        spam_first_partition(doc)


@pytest.mark.parametrize("who", ["client", "competitor"])
def test_refuses_a_missing_spam_entry(who):
    doc = _base()
    block = doc["type_shares"]["with_spam"]
    subject = block["client"] if who == "client" else block["competitors"][0]
    del subject["spam"]
    with pytest.raises(SpamFirstRefused):
        spam_first_partition(doc)


@pytest.mark.parametrize(
    "bad_entry",
    [
        {"count": True, "share": 0.0},
        {"count": -1, "share": 0.0},
        {"count": 1.5, "share": 0.0},
        {"count": "1", "share": 0.0},
        {"count": None, "share": 0.0},
        {"share": 0.1},
        {},
        None,
        3,
    ],
)
def test_refuses_an_invalid_spam_entry(bad_entry):
    doc = _base()
    doc["type_shares"]["with_spam"]["client"]["spam"] = bad_entry
    with pytest.raises(SpamFirstRefused):
        spam_first_partition(doc)


def test_refuses_when_spam_plus_nonspam_does_not_equal_sample():
    doc = _base()
    doc["type_shares"]["with_spam"]["client"]["spam"]["count"] = 96
    with pytest.raises(SpamFirstRefused):
        spam_first_partition(doc)
    doc = _base()
    doc["type_shares"]["without_spam"]["competitors"][0]["categories"]["other"]["count"] = 16
    with pytest.raises(SpamFirstRefused):
        spam_first_partition(doc)


def test_refuses_spam_larger_than_sample_even_when_nonspam_is_zero():
    with pytest.raises(SpamFirstRefused):
        spam_first_partition(_doc(_a(), [("s.com", {"other": 5}, 6, {})]))


def test_one_broken_competitor_refuses_the_whole_partition():
    doc = _base()
    doc["type_shares"]["without_spam"]["competitors"][1]["categories"]["crowd"]["count"] = 5
    with pytest.raises(SpamFirstRefused):
        spam_first_partition(doc)


def test_does_not_rebalance_a_mismatch_into_other():
    doc = _base()
    doc["type_shares"]["with_spam"]["competitors"][0]["categories"]["other"]["count"] = 90
    with pytest.raises(SpamFirstRefused):
        spam_first_partition(doc)


# ---------------------------------------------------------------- partition: purity


def test_partition_never_mutates_its_input():
    doc = _base()
    before = deepcopy(doc)
    spam_first_partition(doc)
    assert doc == before


def test_refused_partition_never_mutates_its_input():
    doc = _base()
    doc["type_shares"]["with_spam"]["client"]["spam"]["count"] = 1
    before = deepcopy(doc)
    with pytest.raises(SpamFirstRefused):
        spam_first_partition(doc)
    assert doc == before


def test_partition_result_does_not_alias_the_input():
    doc = _base()
    out = spam_first_partition(doc)
    out["client"]["counts"]["spam"] = -5
    out["competitors"][0]["counts"]["other"] = -5
    assert doc["type_shares"]["with_spam"]["client"]["spam"]["count"] == 97
    other = doc["type_shares"]["without_spam"]["competitors"][0]["categories"]["other"]
    assert other["count"] == 15


def test_partition_is_deterministic():
    doc = _base()
    assert spam_first_partition(doc) == spam_first_partition(doc)


def test_partition_on_a_document_built_by_the_analysis_code():
    donors = []
    types = {}
    spec = {
        "client.com": [("crowd", False), ("crowd", True), ("other", True), ("articles", False)],
        "c1.com": [("other", True), ("other", True), ("submits", False)],
        "c2.com": [],
    }
    for domain, rows in spec.items():
        types[domain] = {}
        for index, (category, spam) in enumerate(rows):
            donors.append({
                "subject_domain": domain, "donor_domain": f"d{index}.{domain}",
                "primary_category": category, "is_spam": spam,
            })
            if not spam:
                types[domain][category] = types[domain].get(category, 0) + 1
    schema, _fixture = _type_shares("client.com", ["c1.com", "c2.com"], types, donors, empty=False)
    before = deepcopy(schema)
    out = spam_first_partition({"type_shares": schema})
    assert schema == before
    client = out["client"]
    assert client["sample"] == 4
    assert client["counts"]["spam"] == 2
    assert client["counts"]["crowd"] == 1
    assert client["counts"]["articles"] == 1
    assert client["counts"]["other"] == 0
    assert client["nonspam"] == 2
    assert client["nonspam_other"]["count"] == 0
    assert client["nonspam_other"]["share"] == 0.0
    first = out["competitors"][0]
    assert first["sample"] == 3
    assert first["counts"]["spam"] == 2
    assert first["counts"]["submits"] == 1
    for row in (client, *out["competitors"]):
        assert sum(row["counts"].values()) == row["sample"]
    assert out["competitor_average"]["subjects"] == 2


# ---------------------------------------------------------------- renderer helpers


def _sheet(prefill_rows=0):
    ws = Workbook().active
    for row in range(1, prefill_rows + 1):
        for col in range(1, 12):
            ws.cell(row, col).value = f"SENT-{row}-{col}"
    return ws


def _rows_by_label(ws, first, last):
    """Column A label -> row, between first and last (exclusive of last)."""
    out = {}
    for row in range(first, last):
        value = ws.cell(row, 1).value
        if isinstance(value, str):
            out.setdefault(value, row)
    return out


def _all_text(ws, first, last):
    return [
        str(ws.cell(r, c).value)
        for r in range(first, last)
        for c in range(1, ws.max_column + 1)
        if ws.cell(r, c).value is not None
    ]


def _render(doc, start=6, prefill=True):
    ws = _sheet(start - 1 if prefill else 0)
    end = render_type_shares_spam_first_block(ws, doc, start_row=start)
    return ws, end


# ---------------------------------------------------------------- renderer


def test_block_respects_start_row_and_leaves_cells_above_untouched():
    ws, end = _render(_base(), start=6)
    for row in range(1, 6):
        for col in range(1, 12):
            assert ws.cell(row, col).value == f"SENT-{row}-{col}"
    assert isinstance(end, int)
    assert end > 6
    assert any(ws.cell(6, c).value is not None for c in range(1, 12))


def test_return_value_is_the_first_free_row_after_the_block():
    ws, end = _render(_base(), start=4)
    # ws.cell() creates cells and grows max_row, so read it before probing.
    assert ws.max_row == end - 1
    assert all(ws.cell(end, c).value is None for c in range(1, 12))
    assert any(ws.cell(end - 1, c).value is not None for c in range(1, 12))


def test_block_moves_with_start_row():
    ws1, end1 = _render(_base(), start=3)
    ws2, end2 = _render(_base(), start=20)
    assert end2 - 20 == end1 - 3
    for offset in range(end1 - 3):
        for col in range(1, 10):
            assert ws1.cell(3 + offset, col).value == ws2.cell(20 + offset, col).value


def test_heading_is_at_start_row_in_column_a():
    ws, _end = _render(_base(), start=7)
    assert "Доли типов: спам отдельным сегментом" in str(ws.cell(7, 1).value)


def test_labels_and_order():
    ws, end = _render(_base(), start=5)
    labels = _rows_by_label(ws, 5, end)
    for label in EXPECTED_LABELS:
        assert label in labels
    rows = [labels[label] for label in EXPECTED_LABELS]
    assert rows == list(range(rows[0], rows[0] + 8))
    assert rows[0] > 5
    for extra in ("Размер выборки, доноров", "Прочее среди доноров без спама", "Доноров без спама"):
        assert extra in labels
        assert labels[extra] > labels["Прочее"]


def test_homepage_is_not_a_partition_row():
    ws, end = _render(_base(), start=5)
    labels = _rows_by_label(ws, 5, end)
    assert not any(label.strip() == "Главные страницы" for label in labels)


def test_numbers_sit_in_the_contract_columns():
    doc = _base()
    ws, end = _render(doc, start=5)
    out = spam_first_partition(doc)
    labels = _rows_by_label(ws, 5, end)
    subjects = [out["client"], *out["competitors"]]
    for key, label in zip(EXPECTED_ROWS, EXPECTED_LABELS):
        row = labels[label]
        for i, subject in enumerate(subjects):
            assert ws.cell(row, 2 + 2 * i).value == subject["counts"][key]
            assert ws.cell(row, 3 + 2 * i).value == pytest.approx(subject["shares"][key])
    # concrete anchors from the contract numbers
    assert ws.cell(labels["Спам"], 2).value == 97
    assert ws.cell(labels["Спам"], 3).value == pytest.approx(0.97)
    assert ws.cell(labels["Прочее"], 2).value == 3
    assert ws.cell(labels["Прочее"], 4).value == 15
    assert ws.cell(labels["Спам"], 4).value == 81
    assert ws.cell(labels["Сабмиты"], 4).value == 2


def test_sample_nonspam_other_and_nonspam_rows():
    doc = _base()
    ws, end = _render(doc, start=5)
    labels = _rows_by_label(ws, 5, end)
    out = spam_first_partition(doc)
    subjects = [out["client"], *out["competitors"]]
    row = labels["Прочее среди доноров без спама"]
    for i, subject in enumerate(subjects):
        assert ws.cell(labels["Размер выборки, доноров"], 2 + 2 * i).value == subject["sample"]
        assert ws.cell(labels["Доноров без спама"], 2 + 2 * i).value == subject["nonspam"]
        assert ws.cell(row, 2 + 2 * i).value == subject["nonspam_other"]["count"]
        assert ws.cell(row, 3 + 2 * i).value == pytest.approx(subject["nonspam_other"]["share"])
    assert ws.cell(row, 5).value == pytest.approx(15 / 19)
    assert ws.cell(labels["Доноров без спама"], 2).value == 3


def test_competitor_average_columns_follow_the_last_subject():
    doc = _base()
    ws, end = _render(doc, start=5)
    labels = _rows_by_label(ws, 5, end)
    avg = spam_first_partition(doc)["competitor_average"]
    count_col, share_col = 2 + 2 * 3, 3 + 2 * 3
    for key, label in zip(EXPECTED_ROWS, EXPECTED_LABELS):
        assert ws.cell(labels[label], count_col).value == pytest.approx(avg["counts"][key])
        assert ws.cell(labels[label], share_col).value == pytest.approx(avg["shares"][key])
    assert ws.cell(labels["Спам"], count_col).value == pytest.approx((81 + 2) / 2)
    assert ws.cell(labels["Спам"], share_col).value == pytest.approx((0.81 + 0.2) / 2)


def test_average_nonspam_other_cells_use_the_recorded_values():
    doc = _doc(_a(), [_b()], average={"other": {"count": 7.25, "share": 0.3125}})
    ws, end = _render(doc, start=5)
    row = _rows_by_label(ws, 5, end)["Прочее среди доноров без спама"]
    assert ws.cell(row, 6).value == pytest.approx(7.25)
    assert ws.cell(row, 7).value == pytest.approx(0.3125)


def test_no_average_columns_when_there_are_no_competitors():
    ws, end = _render(_doc(_a(), []), start=5)
    labels = _rows_by_label(ws, 5, end)
    for label in EXPECTED_LABELS:
        assert ws.cell(labels[label], 2).value is not None
        assert ws.cell(labels[label], 4).value is None
        assert ws.cell(labels[label], 5).value is None


def test_empty_sample_shows_undefined_share_text_never_zero():
    doc = _doc(_a(), [("e.com", {}, 0, {})])
    ws, end = _render(doc, start=5)
    labels = _rows_by_label(ws, 5, end)
    for label in EXPECTED_LABELS:
        row = labels[label]
        assert ws.cell(row, 4).value == 0
        assert ws.cell(row, 5).value == UNDEFINED_SHARE
    assert ws.cell(labels["Размер выборки, доноров"], 4).value == 0
    assert ws.cell(labels["Прочее среди доноров без спама"], 5).value == UNDEFINED_SHARE
    # the defined client keeps numbers
    assert ws.cell(labels["Спам"], 3).value == pytest.approx(0.97)


def test_all_spam_subject_nonspam_other_share_is_undefined_not_zero():
    doc = _doc(_a(), [("s.com", {"other": 5}, 5, {})])
    ws, end = _render(doc, start=5)
    row = _rows_by_label(ws, 5, end)["Прочее среди доноров без спама"]
    assert ws.cell(row, 4).value == 0
    assert ws.cell(row, 5).value == UNDEFINED_SHARE


@pytest.mark.parametrize(
    "doc",
    [_base(), _doc(_a(), []), _doc(_a(), [("e.com", {}, 0, {})]), {}],
)
def test_no_cell_is_a_formula(doc):
    ws, end = _render(doc, start=3)
    for row in range(3, end):
        for col in range(1, ws.max_column + 1):
            cell = ws.cell(row, col)
            assert cell.data_type != "f"
            assert not (isinstance(cell.value, str) and cell.value.startswith("="))


def test_note_mentions_homepage_and_recognition():
    ws, end = _render(_base(), start=5)
    notes = [t for t in _all_text(ws, 5, end) if "лавные страницы" in t]
    assert notes
    assert any("распознавани" in n.lower() for n in notes)  # the note says the display changes no recognition


@pytest.mark.parametrize(
    "doc", [{}, {"type_shares": None}, {"type_shares": {"with_spam": _base()["type_shares"]["with_spam"]}}]
)
def test_no_data_writes_heading_and_note_with_net_dannykh(doc):
    ws, end = _render(doc, start=4)
    assert "Доли типов: спам отдельным сегментом" in str(ws.cell(4, 1).value)
    assert end >= 6
    assert ws.max_row == end - 1
    assert "нет данных" in " ".join(_all_text(ws, 4, end)).lower()
    for row in range(1, 4):
        assert ws.cell(row, 1).value == f"SENT-{row}-1"
    assert "Спам" not in _rows_by_label(ws, 4, end)


def test_renderer_propagates_refusal_and_writes_nothing_above():
    doc = _base()
    doc["type_shares"]["with_spam"]["client"]["spam"]["count"] = 1
    ws = _sheet(4)
    with pytest.raises(SpamFirstRefused):
        render_type_shares_spam_first_block(ws, doc, start_row=5)
    for row in range(1, 5):
        assert ws.cell(row, 1).value == f"SENT-{row}-1"


def test_renderer_never_mutates_the_analysis():
    doc = _base()
    before = deepcopy(doc)
    _render(doc, start=3)
    assert doc == before


def test_two_blocks_can_be_stacked_with_the_returned_row():
    ws = Workbook().active
    end1 = render_type_shares_spam_first_block(ws, _base(), start_row=1)
    end2 = render_type_shares_spam_first_block(ws, _base(), start_row=end1 + 1)
    assert end2 - (end1 + 1) == end1 - 1
    assert "Доли типов: спам отдельным сегментом" in str(ws.cell(end1 + 1, 1).value)
    for offset in range(end1 - 1):
        assert ws.cell(1 + offset, 2).value == ws.cell(end1 + 1 + offset, 2).value


# ---------------------------------------------------------------- ordinary path unchanged


def test_build_workbook_carries_the_spam_segment_on_the_showcase_sheet_only(tmp_path):
    # the contract of SPAM-SEGMENT-REPORTING-20261005 makes the table the showcase sheet itself, not a preview
    from linkscope.modules.report import build_workbook
    from linkscope.reporting.contracts import SHEET_TYPE_SHARES_SHOWCASE
    from tests.test_report import make_contracts

    path = tmp_path / "report.xlsx"
    build_workbook(*make_contracts(), path)
    wb = openpyxl.load_workbook(path)
    for sheet in wb.worksheets:
        texts = [str(item.value or "") for row in sheet.iter_rows() for item in row]
        carries = any("Доли типов: спам отдельным сегментом" in text for text in texts)
        assert carries == (sheet.title == SHEET_TYPE_SHARES_SHOWCASE)
        assert not any("Экспериментальный" in text or "предпросмотр" in text for text in texts)
