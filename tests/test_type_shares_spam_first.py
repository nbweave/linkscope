"""The spam-first view: a projection of the two published type-share bases, rendered by default as the one primary
exclusive table of the showcase sheet (SPAM-SEGMENT-REPORTING-20261005). The independent falsifier is test_type_shares_spam_first_falsifier.py."""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any

import pytest
from openpyxl import Workbook

from linkscope.analysis.constants import SCHEMA_CATEGORIES
from linkscope.analysis.type_shares import _count_donors, _subject_type_counts, _type_shares
from linkscope.reporting.type_shares import (
    SPAM_FIRST_ROWS,
    UNDEFINED_SHARE,
    SpamFirstRefused,
    render_type_shares_showcase,
    render_type_shares_spam_first_block,
    spam_first_partition,
)


def _subject(domain: str, counts: dict[str, int], spam: int | None = None) -> dict[str, Any]:
    total = sum(counts.get(key, 0) for key in SCHEMA_CATEGORIES)
    out: dict[str, Any] = {"domain": domain, "categories": {
        key: {"count": counts.get(key, 0), "share": counts.get(key, 0) / total if total else 0.0}
        for key in SCHEMA_CATEGORIES}}
    if spam is not None:
        out["spam"] = {"count": spam, "share": spam / total if total else 0.0}
    return out


def _analysis(subjects: list[tuple[str, dict[str, int], int, dict[str, int]]]) -> dict[str, Any]:
    """subjects: (domain, with_spam counts, spam count, without_spam counts); the first is the client."""
    shown = [_subject(d, w, s) for d, w, s, _ in subjects]
    tariff = [_subject(d, n) for d, _, _, n in subjects]
    average = {key: {"count": sum(t["categories"][key]["count"] for t in tariff[1:]) / max(len(tariff) - 1, 1),
                     "share": sum(t["categories"][key]["share"] for t in tariff[1:]) / max(len(tariff) - 1, 1)}
               for key in SCHEMA_CATEGORIES}
    return {"type_shares": {
        "with_spam": {"client": shown[0], "competitors": shown[1:], "competitor_average": {}},
        "without_spam": {"client": tariff[0], "competitors": tariff[1:], "competitor_average": average}}}


RTE = ("peer-consult-a.example", {"other": 100}, 97, {"other": 3})
VASH = ("client-permits.example", {"crowd": 1, "submits": 3, "regional_directory": 1, "other": 95}, 81,
        {"crowd": 1, "submits": 2, "regional_directory": 1, "other": 15})


def test_the_fresh_raw_numbers_partition_exactly() -> None:
    partition = spam_first_partition(_analysis([RTE, VASH]))
    assert partition is not None
    client, (competitor,) = partition["client"], partition["competitors"]
    assert (client["counts"]["spam"], client["counts"]["other"], client["nonspam"]) == (97, 3, 3)
    assert client["shares"]["other"] == 0.03 and client["nonspam_other"] == {"count": 3, "share": 1.0}
    assert (competitor["counts"]["spam"], competitor["counts"]["other"], competitor["counts"]["submits"]) == (81, 15, 2)
    assert competitor["nonspam_other"] == {"count": 15, "share": 15 / 19}
    for row in (client, competitor):
        assert sum(row["counts"][key] for key in SPAM_FIRST_ROWS) == row["sample"] == 100


def test_the_partition_is_the_analysis_own_views_on_donors_and_on_aggregates() -> None:
    donors = ([{"subject_domain": "c.example", "donor_domain": f"d{i}.example", "is_spam": i < 4,
                "primary_category": "articles" if i % 3 == 0 else "other"} for i in range(10)]
              + [{"subject_domain": "k.example", "donor_domain": f"e{i}.example", "is_spam": i % 2 == 0,
                  "primary_category": "crowd"} for i in range(6)])
    rows = {d: _count_donors(d, donors, include_spam=False) for d in ("c.example", "k.example")}
    schema, _ = _type_shares("c.example", ["k.example"], rows, donors, empty=False)
    partition = spam_first_partition({"type_shares": schema})
    assert partition["client"]["counts"]["spam"] == 4 and partition["client"]["sample"] == 10
    assert partition["competitors"][0]["counts"] == {**dict.fromkeys(SPAM_FIRST_ROWS, 0), "spam": 3, "crowd": 3}
    # aggregate inputs: no donor rows, so the showcase keeps the spam mass in other; the identity still holds
    aggregate = {d: _subject_type_counts(SimpleNamespace(domain=d), [], {"crowd": 2, "spam": 3, "other": 5,
                                                                          "homepage": 1})
                 for d in ("c.example", "k.example")}
    schema, _ = _type_shares("c.example", ["k.example"], aggregate, [], empty=False)
    row = spam_first_partition({"type_shares": schema})["client"]
    assert (row["sample"], row["counts"]["spam"], row["nonspam"]) == (11, 3, 8)


@pytest.mark.parametrize("break_it", [
    lambda a: a["type_shares"]["without_spam"]["client"].update(domain="other.example"),
    lambda a: a["type_shares"]["without_spam"]["competitors"].pop(),
    lambda a: a["type_shares"]["with_spam"]["competitors"].append(copy.deepcopy(a["type_shares"]["with_spam"]["client"])),
    lambda a: a["type_shares"]["with_spam"]["client"]["categories"].pop("pbn"),
    lambda a: a["type_shares"]["without_spam"]["client"]["categories"]["other"].update(count=True),
    lambda a: a["type_shares"]["without_spam"]["client"]["categories"]["other"].update(count=3.0),
    lambda a: a["type_shares"]["without_spam"]["client"]["categories"]["other"].update(count=-1),
    lambda a: a["type_shares"]["with_spam"]["client"].pop("spam"),
    lambda a: a["type_shares"]["with_spam"]["client"]["spam"].update(count=96),
])
def test_every_inconsistency_refuses_and_nothing_is_rebalanced(break_it: Any) -> None:
    analysis = _analysis([RTE, VASH])
    break_it(analysis)
    with pytest.raises(SpamFirstRefused):
        spam_first_partition(analysis)


def test_missing_bases_are_no_data_and_an_empty_sample_is_undefined_not_zero() -> None:
    assert spam_first_partition({}) is None
    assert spam_first_partition({"type_shares": {"with_spam": {}}}) is None
    empty = ("empty.example", {}, 0, {})
    partition = spam_first_partition(_analysis([empty, VASH]))
    assert partition["client"]["sample"] == 0 and set(partition["client"]["shares"].values()) == {None}
    assert partition["client"]["counts"] == dict.fromkeys(SPAM_FIRST_ROWS, 0)  # measured zeros, from the analysis
    assert partition["client"]["nonspam_other"] == {"count": 0, "share": None}


def test_the_average_is_the_mean_of_competitor_shares_never_pooled_and_never_the_client() -> None:
    small = ("small.example", {"crowd": 1, "other": 1}, 1, {"crowd": 1})
    empty = ("empty.example", {}, 0, {})
    analysis = _analysis([RTE, VASH, small, empty])
    before = copy.deepcopy(analysis)
    average = spam_first_partition(analysis)["competitor_average"]
    assert analysis == before
    assert (average["subjects"], average["sampled"]) == (3, 2)
    # mean of 15/100, 0/2 and an undefined share as 0.0; pooled counts would give 15/102
    assert average["shares"]["other"] == pytest.approx((0.15 + 0.0 + 0.0) / 3)
    assert average["shares"]["crowd"] == pytest.approx((0.01 + 0.5 + 0.0) / 3)
    assert average["counts"]["spam"] == pytest.approx((81 + 1 + 0) / 3)
    assert average["nonspam_other"] == analysis["type_shares"]["without_spam"]["competitor_average"]["other"]


def test_the_block_stacks_below_the_showcase_without_touching_it_and_says_what_it_is() -> None:
    analysis = _analysis([RTE, VASH])
    wb = Workbook()
    wb.remove(wb.active)
    ws = render_type_shares_showcase(wb, analysis)
    showcase = {c.coordinate: c.value for row in ws.iter_rows() for c in row if c.value is not None}
    start = ws.max_row + 2
    end = render_type_shares_spam_first_block(ws, analysis, start_row=start)
    after = {c.coordinate: c.value for row in ws.iter_rows(max_row=start - 1) for c in row if c.value is not None}
    assert after == showcase
    labels = [ws.cell(r, 1).value for r in range(start + 2, start + 2 + len(SPAM_FIRST_ROWS))]
    assert labels == ["Спам", "Крауд", "Статьи", "Сабмиты", "PBN", "WEB 3.0", "Региональные каталоги", "Прочее"]
    assert (ws.cell(start + 2, 2).value, ws.cell(start + 9, 2).value, ws.cell(start + 9, 3).value) == (97, 3, 0.03)
    assert ws.cell(start + 10, 1).value == "Размер выборки, доноров"
    assert ws.cell(start + 11, 1).value == "Доноров без спама"
    assert ws.cell(start + 12, 1).value == "Прочее среди доноров без спама" and ws.cell(start + 12, 5).value == 15 / 19
    note = ws.cell(end - 1, 1).value
    assert all(stem in note.lower() for stem in ("один раз", "не тип", "распознавани", "без спама", "главн", "предупрежден",
                                         "выборк"))
    assert "экспериментальный" not in note.lower() and "предпросмотр" not in note.lower()
    assert not any(isinstance(c.value, str) and c.value.startswith("=") for row in ws.iter_rows() for c in row)
    assert not any(ch in note for ch in "«»—–")


def test_the_block_shows_undefined_shares_as_such_and_refuses_before_writing() -> None:
    wb = Workbook()
    ws = wb.active
    end = render_type_shares_spam_first_block(ws, _analysis([("empty.example", {}, 0, {}), VASH]), start_row=5)
    assert ws.cell(7, 3).value == UNDEFINED_SHARE and ws.cell(7, 2).value == 0 and end > 7
    broken = _analysis([RTE, VASH])
    broken["type_shares"]["with_spam"]["client"]["spam"]["count"] = 1
    fresh = Workbook().active
    with pytest.raises(SpamFirstRefused):
        render_type_shares_spam_first_block(fresh, broken, start_row=3)
    assert fresh.max_row == 1 and fresh.cell(1, 1).value is None
    nothing = Workbook().active
    assert render_type_shares_spam_first_block(nothing, {}, start_row=2) == 4
    assert "Нет данных" in nothing.cell(3, 1).value


def test_the_workbook_reaches_the_table_only_through_the_showcase_facade() -> None:
    import ast
    from pathlib import Path

    import linkscope.reporting.workbook as workbook

    tree = ast.parse(Path(workbook.__file__).read_text(encoding="utf-8"))
    called = {node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", None)
              for node in ast.walk(tree) if isinstance(node, ast.Call)}
    assert not called & {"render_type_shares_spam_first_block", "spam_first_partition"}


# ---- the final review of f298abd ----------------------------------------------------------------------------------


def test_a_non_spam_count_above_its_sample_type_refuses() -> None:
    # the totals agree (2 + 3 = 5), yet 3 non-spam "other" donors would appear that the overlay never had
    analysis = _analysis([("c.example", {"crowd": 5}, 2, {"other": 3}), VASH])
    with pytest.raises(SpamFirstRefused, match="exceed"):
        spam_first_partition(analysis)


def test_the_non_spam_other_is_the_warning_basis_and_the_warning_still_fires() -> None:
    from linkscope.analysis.diagnostics import _other_share_diagnostics
    from linkscope.analysis.type_shares import _other_share_of

    donors = ([{"subject_domain": "c.example", "donor_domain": f"d{i}.example", "is_spam": i < 97,
                "primary_category": "other"} for i in range(100)]
              + [{"subject_domain": "k.example", "donor_domain": f"e{i}.example", "is_spam": i < 81,
                  "primary_category": "submits" if i in (5, 90, 91) else "other"} for i in range(100)])
    rows = {d: _count_donors(d, donors, include_spam=False) for d in ("c.example", "k.example")}
    schema, _ = _type_shares("c.example", ["k.example"], rows, donors, empty=False)
    partition = spam_first_partition({"type_shares": schema})
    for row in (partition["client"], *partition["competitors"]):
        assert row["nonspam_other"]["share"] == _other_share_of(rows[row["domain"]])
    assert partition["client"]["nonspam_other"]["share"] == 1.0
    assert partition["competitors"][0]["nonspam_other"]["share"] == pytest.approx(17 / 19)
    warned = _other_share_diagnostics([SimpleNamespace(domain=d) for d in rows], rows)
    assert sorted(w["subjects"][0] for w in warned) == ["c.example", "k.example"]


def test_average_cells_are_undefined_when_no_competitor_has_the_sample_for_them() -> None:
    all_spam = ("spam.example", {"other": 4}, 4, {})
    empty = ("empty.example", {}, 0, {})
    analysis = _analysis([RTE, empty])
    ws = Workbook().active
    render_type_shares_spam_first_block(ws, analysis, start_row=1)
    assert ws.cell(3, 7).value == UNDEFINED_SHARE  # spam row, average share: no sampled competitor
    analysis = _analysis([RTE, all_spam])
    analysis["type_shares"]["without_spam"]["competitor_average"]["other"] = {"count": 0.0, "share": 0.0}
    ws = Workbook().active
    render_type_shares_spam_first_block(ws, analysis, start_row=1)
    labels = {ws.cell(r, 1).value: r for r in range(1, ws.max_row + 1)}
    assert ws.cell(labels["Прочее среди доноров без спама"], 7).value == UNDEFINED_SHARE  # no non-spam donor at all
    assert ws.cell(labels["Спам"], 7).value == 1.0  # the sampled competitor's spam share stays measured


def test_the_showcase_has_no_overlay_row_and_its_rows_sum_to_the_sample() -> None:
    # contract section 3: the overlay table is gone; "Прочее" is the non-spam count, spam is its own row
    analysis = _analysis([RTE, VASH])
    wb = Workbook()
    wb.remove(wb.active)
    ws = render_type_shares_showcase(wb, analysis)
    rows = {ws.cell(r, 1).value: r for r in range(1, ws.max_row + 1)}
    assert "Спам (отдельная отметка)" not in rows
    partition = spam_first_partition(analysis)
    for index, subject in enumerate([partition["client"], *partition["competitors"]]):
        column = 2 + 2 * index
        assert sum(ws.cell(rows[label], column).value for label in
                   ("Спам", "Крауд", "Статьи", "Сабмиты", "PBN", "WEB 3.0", "Региональные каталоги", "Прочее")
                   ) == ws.cell(rows["Размер выборки, доноров"], column).value == subject["sample"]
    other = partition["competitors"][0]["counts"]["other"]
    assert (ws.cell(rows["Прочее"], 2).value, ws.cell(rows["Прочее"], 4).value) == (3, other)


def test_a_sample_without_its_tariff_basis_is_a_refusal_not_no_data() -> None:
    for broken in ({}, None, "wrong"):
        analysis = _analysis([RTE, VASH])
        if broken is None:
            del analysis["type_shares"]["without_spam"]
        else:
            analysis["type_shares"]["without_spam"] = broken
        wb = Workbook()
        ws = render_type_shares_showcase(wb, analysis)
        text = " ".join(str(c.value) for row in ws.iter_rows() for c in row if c.value is not None)
        assert "согласован" in text and "не согласованы" in text
        assert "Нет данных" not in text
        assert not any(isinstance(c.value, (int, float)) for row in ws.iter_rows() for c in row)
