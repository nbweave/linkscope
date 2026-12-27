"""Pre-implementation falsifier for the spam-segment showcase sheet.

Contract: docs/agent-runs/SPAM-SEGMENT-REPORTING-20261005/contract.md. The
showcase sheet must hold ONE exclusive table: Спам, then the seven types of the
non-spam donors, summing exactly to the sample. Not executed against an
implementation when authored.

Item 10 (an outdir from other code is refused by --rebuild-saved) is not
written: no existing helper makes it cheap.
"""

from __future__ import annotations

import math
import re
from copy import deepcopy

import openpyxl
import pytest

from linkscope.reporting import workbook as workbook_module
from linkscope.reporting.contracts import SHEET_NAMES, SHEET_TYPE_SHARES_SHOWCASE, TYPE_SHARE_KEYS
from linkscope.reporting.type_shares import render_type_shares
from linkscope.reporting.workbook import build_workbook_with_diagnostics
from tests.test_report import make_contracts

TYPE_LABELS = [label for _key, label in TYPE_SHARE_KEYS]
ROW_LABELS = ["Спам", *TYPE_LABELS]
SAMPLE_LABEL = "Размер выборки, доноров"
NONSPAM_LABEL = "Доноров без спама"
OTHER_NS_LABEL = "Прочее среди доноров без спама"
WHOLE_SITE_LABEL = "Доменов-доноров у сайта всего по Ahrefs"
EMPTY_TEXT = "Нет данных о классифицированной выборке доноров"
UNDEFINED = "доля не определена"
DIAGNOSTICS = (
    {"code": "TARIFF_MIX_DEVIATES", "message": "mix"},
    {"code": "FORECAST_SCENARIO_ORDER_BROKEN", "subject": "basic", "message": "order"},
)


# ---------------------------------------------------------------- fixtures


def _cell(count, sample):
    return {"count": count, "share": (count / sample) if sample else 0.0}


def _with_spam_counts(index):
    return {
        "crowd": 10 + index, "articles": 20, "submits": 6, "pbn": 2, "web3": 1,
        "regional_directory": 4, "other": 5 + index,
    }


def _subject(domain, counts, spam=None):
    sample = sum(counts.values())
    out = {"domain": domain, "categories": {k: _cell(v, sample) for k, v in counts.items()}}
    if spam is not None:
        out["spam"] = _cell(spam, sample)
    return out


def _average(subjects, with_spam):
    """Mean over competitors, the analysis rule (never pooled, never the client)."""
    n = len(subjects)
    keys = [k for k, _ in TYPE_SHARE_KEYS] + (["spam"] if with_spam else [])
    out = {}
    for key in keys:
        src = [s["spam"] if key == "spam" else s["categories"][key] for s in subjects]
        out[key] = {
            "count": sum(c["count"] for c in src) / n,
            "share": sum(c["share"] for c in src) / n,
        }
    return out


def _set_type_shares(analysis, spam_by_domain, without_by_domain):
    domains = [analysis["client"]["domain"], *(c["domain"] for c in analysis["competitors"])]
    with_spam, without = [], []
    for index, domain in enumerate(domains):
        counts = _with_spam_counts(index)
        with_spam.append(_subject(domain, counts, spam_by_domain[domain]))
        without.append(_subject(domain, without_by_domain[domain]))
    for basis, rows, flag in (("with_spam", with_spam, True), ("without_spam", without, False)):
        analysis["type_shares"][basis] = {
            "client": rows[0],
            "competitors": rows[1:],
            "competitor_average": _average(rows[1:], flag),
        }


def consistent_analysis(*, zero_nonspam_competitor=False):
    analysis, tariffs, forecast, plan = make_contracts(3)
    domains = [analysis["client"]["domain"], *(c["domain"] for c in analysis["competitors"])]
    spam, without = {}, {}
    for index, domain in enumerate(domains):
        counts = _with_spam_counts(index)
        s = 8 + index
        counts_ns = dict(counts)
        counts_ns["crowd"] -= 3
        counts_ns["articles"] -= s - 3
        if zero_nonspam_competitor and index == 1:
            s = sum(counts.values())
            counts_ns = dict.fromkeys(counts, 0)
        spam[domain] = s
        without[domain] = counts_ns
    _set_type_shares(analysis, spam, without)
    return analysis, tariffs, forecast, plan


def _build(tmp_path, contracts, name="report.xlsx"):
    analysis, tariffs, forecast, plan = contracts
    path = tmp_path / name
    build_workbook_with_diagnostics(
        analysis, tariffs, forecast, plan, path, diagnostics=DIAGNOSTICS
    )
    return openpyxl.load_workbook(path)


def _showcase(tmp_path, contracts):
    return _build(tmp_path, contracts)[SHEET_TYPE_SHARES_SHOWCASE]


def _numbers(ws):
    return [
        (c.coordinate, c.value)
        for row in ws.iter_rows()
        for c in row
        if isinstance(c.value, (int, float)) and not isinstance(c.value, bool)
    ]


def _texts(ws):
    return [c.value for row in ws.iter_rows() for c in row if isinstance(c.value, str)]


def _col_a(ws):
    return [(r, ws.cell(r, 1).value) for r in range(1, ws.max_row + 1)]


def _header_row(ws):
    rows = [r for r, v in _col_a(ws) if v == "Тип"]
    assert len(rows) == 1, f"expected exactly one 'Тип' header, found {rows}"
    return rows[0]


def _row_of(ws, label, after=0):
    for r, v in _col_a(ws):
        if r > after and v == label:
            return r
    raise AssertionError(f"row {label!r} not found")


def _subject_columns(ws, header):
    """Count columns of subjects (client first), and the average count column."""
    subjects, average = [], None
    for c in range(2, ws.max_column + 1):
        title = str(ws.cell(header, c).value or "")
        if "Среднее" in title and "шт" in title:
            average = c
        elif "Доноры в выборке" in title:
            subjects.append(c)
    return subjects, average


def _analysis_subjects(analysis, basis):
    bag = analysis["type_shares"][basis]
    return [bag["client"], *bag["competitors"]]


# ------------------------------------------------------------ 1 conservation


def test_conservation_rows_sum_to_sample_and_match_analysis(tmp_path):
    analysis, *_rest = contracts = consistent_analysis()
    ws = _showcase(tmp_path, contracts)
    header = _header_row(ws)
    rows = []
    last = header
    for label in ROW_LABELS:
        last = _row_of(ws, label, after=last)
        rows.append(last)
    assert rows == sorted(rows)
    sample_row = _row_of(ws, SAMPLE_LABEL, after=rows[-1])
    columns, _avg = _subject_columns(ws, header)
    with_spam = _analysis_subjects(analysis, "with_spam")
    without = _analysis_subjects(analysis, "without_spam")
    assert len(columns) == len(with_spam) == 4
    for col, ws_subject, ns_subject in zip(columns, with_spam, without):
        values = [ws.cell(r, col).value for r in rows]
        assert all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values)
        sample = sum(v["count"] for v in ws_subject["categories"].values())
        assert sum(values) == sample
        assert ws.cell(sample_row, col).value == sample
        assert values[0] == ws_subject["spam"]["count"]
        for value, (key, _label) in zip(values[1:], TYPE_SHARE_KEYS):
            assert value == ns_subject["categories"][key]["count"]
        for r, value in zip(rows, values):
            share = ws.cell(r, col + 1).value
            assert math.isclose(share, value / sample, abs_tol=1e-9)


def test_conservation_competitor_average_is_mean_over_competitors(tmp_path):
    analysis, *_rest = contracts = consistent_analysis()
    ws = _showcase(tmp_path, contracts)
    header = _header_row(ws)
    _columns, avg = _subject_columns(ws, header)
    assert avg is not None
    competitors = _analysis_subjects(analysis, "with_spam")[1:]
    rows, last = [], header
    for label in ROW_LABELS:
        last = _row_of(ws, label, after=last)
        rows.append(last)
    expected_spam = sum(c["spam"]["count"] for c in competitors) / len(competitors)
    assert math.isclose(ws.cell(rows[0], avg).value, expected_spam, abs_tol=1e-9)
    total = sum(ws.cell(r, avg).value for r in rows)
    mean_sample = sum(
        sum(v["count"] for v in c["categories"].values()) for c in competitors
    ) / len(competitors)
    assert math.isclose(total, mean_sample, abs_tol=1e-9)


# ------------------------------------------------------- 2 exactly one table


def test_exactly_one_table_and_no_overlay_row(tmp_path):
    ws = _showcase(tmp_path, consistent_analysis())
    _header_row(ws)
    labels = [v for _r, v in _col_a(ws) if isinstance(v, str)]
    for label in TYPE_LABELS:
        assert labels.count(label) == 1, label
    assert labels.count("Спам") == 1
    assert not any("Спам (отдельная отметка)" in text for text in _texts(ws))


# ------------------------------------------------------ 3 heading and note


def test_heading_is_production_text(tmp_path):
    ws = _showcase(tmp_path, consistent_analysis())
    heading = str(ws["A1"].value or "")
    assert heading.strip()
    blob = "\n".join(_texts(ws)).lower()
    assert "экспериментальн" not in blob
    assert "предпросмотр" not in blob


def test_sheet_uses_only_straight_quotes_and_hyphens(tmp_path):
    ws = _showcase(tmp_path, consistent_analysis())
    blob = "\n".join(_texts(ws))
    for ch in "«»“”„–—":
        assert ch not in blob, repr(ch)


@pytest.mark.parametrize(
    "stem",
    ["один раз", "не тип", "распознавани", "без спама", "главн", "предупрежден", "выборк"],
)
def test_note_covers_required_stems(tmp_path, stem):
    ws = _showcase(tmp_path, consistent_analysis())
    note = max(_texts(ws), key=len)
    assert stem in note.lower()


# ------------------------------------------- 4 non-spam rows and undefined


def test_nonspam_rows_count_and_other_share(tmp_path):
    analysis, *_rest = contracts = consistent_analysis()
    ws = _showcase(tmp_path, contracts)
    header = _header_row(ws)
    columns, _avg = _subject_columns(ws, header)
    ns_row = _row_of(ws, NONSPAM_LABEL, after=header)
    other_row = _row_of(ws, OTHER_NS_LABEL, after=header)
    for col, subject in zip(columns, _analysis_subjects(analysis, "without_spam")):
        cats = subject["categories"]
        ns = sum(v["count"] for v in cats.values())
        assert ws.cell(ns_row, col).value == ns
        assert ws.cell(other_row, col).value == cats["other"]["count"]
        assert math.isclose(
            ws.cell(other_row, col + 1).value, cats["other"]["count"] / ns, abs_tol=1e-9
        )


def test_zero_nonspam_donors_share_is_text_not_zero(tmp_path):
    analysis, *_rest = contracts = consistent_analysis(zero_nonspam_competitor=True)
    ws = _showcase(tmp_path, contracts)
    header = _header_row(ws)
    columns, _avg = _subject_columns(ws, header)
    ns_row = _row_of(ws, NONSPAM_LABEL, after=header)
    other_row = _row_of(ws, OTHER_NS_LABEL, after=header)
    col = columns[1]
    assert ws.cell(ns_row, col).value == 0
    assert ws.cell(other_row, col).value == 0
    assert ws.cell(other_row, col + 1).value == UNDEFINED
    # The other subjects keep a measured share.
    assert isinstance(ws.cell(other_row, columns[0] + 1).value, float)


# ------------------------------------------------------- 5 whole-site row


def test_whole_site_row_is_kept(tmp_path):
    analysis, *_rest = contracts = consistent_analysis()
    ws = _showcase(tmp_path, contracts)
    row = _row_of(ws, WHOLE_SITE_LABEL)
    header = _header_row(ws)
    columns, _avg = _subject_columns(ws, header)
    expected = analysis["client"]["metrics"]["referring_domains"]["value"]
    assert ws.cell(row, columns[0]).value == expected


# --------------------------------------------- 6 empty or missing type_shares


def _drop(analysis):
    del analysis["type_shares"]


def _empty(analysis):
    analysis["type_shares"] = {}


def _empty_with_spam(analysis):
    analysis["type_shares"]["with_spam"] = {}


@pytest.mark.parametrize("mutate", [_drop, _empty, _empty_with_spam])
def test_empty_or_missing_type_shares_shows_message_without_numbers(tmp_path, mutate):
    contracts = consistent_analysis()
    mutate(contracts[0])
    ws = _showcase(tmp_path, contracts)
    assert any(EMPTY_TEXT in text for text in _texts(ws))
    assert _numbers(ws) == []


# ---------------------------------------------------- 7 inconsistent bases


def _spam_plus_one(analysis):
    analysis["type_shares"]["with_spam"]["competitors"][0]["spam"]["count"] += 1


def _nonspam_plus_one(analysis):
    analysis["type_shares"]["without_spam"]["client"]["categories"]["crowd"]["count"] += 1


def _sample_differs(analysis):
    analysis["type_shares"]["with_spam"]["client"]["categories"]["articles"]["count"] += 5


def _subject_sets_differ(analysis):
    analysis["type_shares"]["without_spam"]["competitors"].pop()


def _subject_renamed(analysis):
    analysis["type_shares"]["without_spam"]["competitors"][0]["domain"] = "other-site.com"


INCONSISTENT = [
    _spam_plus_one, _nonspam_plus_one, _sample_differs, _subject_sets_differ, _subject_renamed,
]


@pytest.mark.parametrize("mutate", INCONSISTENT)
def test_inconsistent_bases_refuse_without_numbers_and_keep_workbook(tmp_path, mutate):
    contracts = consistent_analysis()
    mutate(contracts[0])
    wb = _build(tmp_path, contracts)
    assert wb.sheetnames == list(SHEET_NAMES)
    ws = wb[SHEET_TYPE_SHARES_SHOWCASE]
    assert _numbers(ws) == []
    refusal = [
        t.lower() for t in _texts(ws)
        if re.search(r"согласован|непротиворечив", t.lower())
        and re.search(r"не\s+(может|могут|удал|получ)|нельзя|невозможно|не\s+построен", t.lower())
    ]
    assert refusal, _texts(ws)


# ------------------------------------------------ 8 other sheets unchanged


def _old_overlay(wb, analysis):
    return render_type_shares(
        wb,
        analysis,
        basis_key="with_spam",
        sheet_name=SHEET_TYPE_SHARES_SHOWCASE,
        heading="Доли типов со спамом, витрина анализа",
    )


def _values(wb, skip):
    return {
        ws.title: [[c.value for c in row] for row in ws.iter_rows()]
        for ws in wb.worksheets
        if ws.title != skip
    }


@pytest.mark.parametrize("mutate", [None, _spam_plus_one, _drop])
def test_other_sheets_equal_those_built_with_the_old_overlay(tmp_path, monkeypatch, mutate):
    contracts = consistent_analysis()
    if mutate:
        mutate(contracts[0])
    normal = _build(tmp_path, deepcopy(contracts), "normal.xlsx")
    monkeypatch.setattr(workbook_module, "_render_type_shares_showcase", _old_overlay)
    old = _build(tmp_path, deepcopy(contracts), "old.xlsx")
    assert normal.sheetnames == old.sheetnames == list(SHEET_NAMES)
    assert _values(normal, SHEET_TYPE_SHARES_SHOWCASE) == _values(old, SHEET_TYPE_SHARES_SHOWCASE)


def test_overlay_monkeypatch_really_replaces_the_showcase(tmp_path, monkeypatch):
    contracts = consistent_analysis()
    monkeypatch.setattr(workbook_module, "_render_type_shares_showcase", _old_overlay)
    ws = _showcase(tmp_path, contracts)
    assert any("Спам (отдельная отметка)" in t for t in _texts(ws))


# ----------------------------------------- 9 sheet names, order, no formulas


def test_sheet_names_order_and_no_formulas_on_showcase(tmp_path):
    wb = _build(tmp_path, consistent_analysis())
    assert wb.sheetnames == list(SHEET_NAMES)
    ws = wb[SHEET_TYPE_SHARES_SHOWCASE]
    assert not [c.coordinate for row in ws.iter_rows() for c in row if c.data_type == "f"]
    assert not [
        c.coordinate
        for row in ws.iter_rows()
        for c in row
        if isinstance(c.value, str) and c.value.startswith("=")
    ]


def test_input_analysis_is_not_mutated(tmp_path):
    contracts = consistent_analysis()
    before = deepcopy(contracts[0])
    _build(tmp_path, contracts)
    assert contracts[0] == before


# ------------------------------- 10 competitor average over empty samples


def _set_competitors(contracts, specs):
    """Rebuild both bases from (spam, counts_without_spam) pairs, one per competitor.

    The client keeps its consistent numbers. Every pair is a valid partition:
    spam plus the non-spam types is the sample (zero for an empty sample).
    """
    analysis = contracts[0]
    bag = analysis["type_shares"]
    domains = [c["domain"] for c in analysis["competitors"]][: len(specs)]
    with_spam, without = [bag["with_spam"]["client"]], [bag["without_spam"]["client"]]
    for domain, (spam, counts_ns) in zip(domains, specs):
        full = dict(counts_ns)
        full["other"] += spam  # spam donors keep their primary type in the full basis
        with_spam.append(_subject(domain, full, spam))
        without.append(_subject(domain, counts_ns))
    for basis, rows, flag in (("with_spam", with_spam, True), ("without_spam", without, False)):
        bag[basis] = {
            "client": rows[0], "competitors": rows[1:], "competitor_average": _average(rows[1:], flag),
        }
    return contracts


def _counts(**given):
    return {key: given.get(key, 0) for key, _label in TYPE_SHARE_KEYS}


MEASURED = (81, _counts(crowd=4, articles=5, submits=1, pbn=1, regional_directory=2, other=6))
EMPTY = (0, _counts())
NONSPAM_EMPTY = (10, _counts())


def _average_share_cell(ws, label):
    header = _header_row(ws)
    _columns, avg = _subject_columns(ws, header)
    return ws.cell(_row_of(ws, label, after=header), avg + 1).value


def test_mixed_empty_competitor_keeps_zero_inclusive_average_and_discloses_it(tmp_path):
    contracts = _set_competitors(consistent_analysis(), [MEASURED, EMPTY])
    ws = _showcase(tmp_path, contracts)
    header = _header_row(ws)
    columns, _avg = _subject_columns(ws, header)
    empty_col = columns[2]
    for label in [*ROW_LABELS, OTHER_NS_LABEL]:
        assert ws.cell(_row_of(ws, label, after=header), empty_col + 1).value == UNDEFINED, label
    assert ws.cell(_row_of(ws, SAMPLE_LABEL, after=header), empty_col).value == 0
    spam_share = _average_share_cell(ws, "Спам")
    assert isinstance(spam_share, float) and math.isclose(spam_share, 0.405, abs_tol=1e-9)
    note = max(_texts(ws), key=len).lower()
    for stem in ("нулевым вкладом", "у всех конкурентов", "без спама"):
        assert stem in note, stem


def test_all_empty_competitors_average_shares_are_undefined(tmp_path):
    ws = _showcase(tmp_path, _set_competitors(consistent_analysis(), [EMPTY, EMPTY]))
    for label in ROW_LABELS:
        assert _average_share_cell(ws, label) == UNDEFINED, label


def test_no_nonspam_donors_at_any_competitor_makes_nonspam_other_average_undefined(tmp_path):
    ws = _showcase(tmp_path, _set_competitors(consistent_analysis(), [NONSPAM_EMPTY, NONSPAM_EMPTY]))
    assert _average_share_cell(ws, OTHER_NS_LABEL) == UNDEFINED
    spam_share = _average_share_cell(ws, "Спам")
    assert math.isclose(spam_share, 1.0, abs_tol=1e-9)
