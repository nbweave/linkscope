"""Population estimates conserve known clean totals and preserve observations."""

from __future__ import annotations

import copy
import importlib
import math
from fractions import Fraction

import pytest
from openpyxl import Workbook

from linkscope.reporting.contracts import TYPE_SHARE_KEYS
from linkscope.reporting.type_shares import render_type_shares_showcase
from tests.test_report import make_contracts

KEYS = tuple(key for key, _label in TYPE_SHARE_KEYS)
EXAMPLES = (
    (798, (7, 14, 6, 0, 0, 1, 2), (186, 372, 160, 0, 0, 27, 53)),
    (609, (0, 6, 0, 22, 0, 1, 1), (0, 122, 0, 447, 0, 20, 20)),
    (942, (1, 23, 7, 17, 0, 3, 7), (16, 373, 114, 276, 0, 49, 114)),
    (57, (0, 9, 16, 27, 0, 4, 1), (0, 9, 16, 27, 0, 4, 1)),
)


def _project(counts, population):
    module = importlib.import_module("linkscope.reporting.population_projection")
    return module.project_nonspam_counts(counts, population, KEYS)


@pytest.mark.parametrize("population,counts,expected", EXAMPLES)
def test_known_populations_use_clean_sample_coefficients_and_conserve_exact_totals(population, counts, expected):
    source = dict(zip(KEYS, counts))
    source.update(spam=1000, homepage=1000)
    before = copy.deepcopy(source)
    result = _project(source, float(population))
    assert result.coefficient == Fraction(population, sum(counts))
    assert tuple(result.counts[key] for key in KEYS) == expected
    assert sum(result.counts.values()) == result.total == population
    assert set(result.counts) == set(KEYS)
    assert sum(result.shares.values()) == pytest.approx(1)
    assert source == before


def test_exact_remainders_have_stable_category_ties_and_ignore_mapping_order():
    counts = dict.fromkeys(KEYS, 1)
    result = _project(counts, 10)
    assert tuple(result.counts.values()) == (2, 2, 2, 1, 1, 1, 1)
    assert _project(dict(reversed(list(counts.items()))), 10) == result
    # Exact integer division still conserves totals beyond float precision.
    huge = _project(counts, 2**60 + 3)
    assert sum(huge.counts.values()) == 2**60 + 3


@pytest.mark.parametrize("population", [None, -1, 1.5, math.nan, math.inf, -math.inf, True, "798"])
def test_unknown_or_invalid_populations_do_not_produce_an_estimate(population):
    result = _project(dict.fromkeys(KEYS, 1), population)
    assert result.counts is None and result.total is None and result.coefficient is None


def test_empty_clean_sample_and_inconsistent_population_do_not_fabricate_composition():
    empty = dict.fromkeys(KEYS, 0)
    positive = _project(empty, 100)
    assert positive.population == 100 and positive.total is None
    assert positive.counts is None and positive.shares is None and positive.coefficient is None
    zero = _project(empty, 0)
    assert zero.population == zero.total == 0
    assert zero.counts is None and zero.shares is None and zero.coefficient is None
    inconsistent = _project(dict.fromkeys(KEYS, 1), 6)
    assert inconsistent.total is None and inconsistent.counts is None


@pytest.mark.parametrize("bad_count", [None, -1, 1.5, math.nan, math.inf, True])
def test_unmeasured_or_invalid_sample_counts_do_not_produce_an_estimate(bad_count):
    counts = dict.fromkeys(KEYS, 1)
    counts["other"] = bad_count
    assert _project(counts, 100).counts is None


def _documents():
    documents = make_contracts(3)
    analysis = documents[0]
    subjects = [analysis["client"], *analysis["competitors"]]
    for subject, (population, counts, _expected) in zip(subjects, EXAMPLES):
        subject["metrics"]["referring_domains_non_spam"] = {"available": True, "value": float(population)}
        for basis_key in ("with_spam", "without_spam"):
            basis = analysis["type_shares"][basis_key]
            row = next(item for item in [basis["client"], *basis["competitors"]] if item["domain"] == subject["domain"])
            row["categories"] = {
                key: {"count": count + (20 if key == "other" and basis_key == "with_spam" else 0),
                      "share": count / sum(counts)}
                for key, count in zip(KEYS, counts)
            }
            if basis_key == "with_spam":
                row["spam"] = {"count": 20, "share": 20 / (sum(counts) + 20)}
                row["homepage"] = {"count": 99, "share": 1}
    return documents


def _labels(ws):
    return {ws.cell(row, 1).value: row for row in range(1, ws.max_row + 1)}


def test_showcase_prominently_distinguishes_population_estimates_and_original_sample():
    documents = _documents()
    before = copy.deepcopy(documents)
    ws = render_type_shares_showcase(Workbook(), documents[0])
    rows = _labels(ws)
    assert "Оценка состава всех доноров сайта без спама по выборке" in rows
    for index, (population, counts, expected) in enumerate(EXAMPLES):
        column = 2 + 2 * index
        assert ws.cell(rows["Коэффициент пересчёта: всего / выборка без спама"], column).value == pytest.approx(population / sum(counts))
        assert ws.cell(rows["Итого оценка доноров без спама"], column).value == population
        actual = [ws.cell(rows[f"Оценка: {label}"], column).value for _key, label in TYPE_SHARE_KEYS]
        assert tuple(actual) == expected and sum(actual) == population
        assert ws.cell(rows["Спам"], column).value == 20
        assert ws.cell(rows["Размер выборки, доноров"], column).value == sum(counts) + 20
        assert ws.cell(rows["Доноров без спама"], column).value == sum(counts)
        assert ws.cell(rows["Прочее"], column).value == counts[-1]
    assert documents == before
    text = " ".join(str(c.value) for row in ws.iter_rows() for c in row if isinstance(c.value, str))
    assert "оценка по выборке" in text.lower()
    assert "полная измеренная классификация" in text.lower()


@pytest.mark.parametrize("metric", [
    {"available": False, "value": 798}, {"value": 798},
    {"available": True, "value": 798, "basis": "sample"},
    {"available": True, "value": 1.5}, {"available": True, "value": 10},
])
def test_unavailable_projection_is_blank_and_ordinary_donors_never_supply_population(metric):
    analysis = _documents()[0]
    analysis["client"]["metrics"]["referring_domains_non_spam"] = metric
    analysis["client"]["metrics"]["referring_domains"] = {"available": True, "value": 99999}
    ws = render_type_shares_showcase(Workbook(), analysis)
    rows = _labels(ws)
    assert ws.cell(rows["Итого оценка доноров без спама"], 2).value is None
    for _key, label in TYPE_SHARE_KEYS:
        assert ws.cell(rows[f"Оценка: {label}"], 2).value is None
    assert ws.cell(rows["Итого оценка доноров без спама"], 4).value == 609


@pytest.mark.parametrize("population", [0, 100])
def test_all_spam_has_no_clean_composition_even_with_known_population(population):
    analysis = _documents()[0]
    analysis["client"]["metrics"]["referring_domains_non_spam"] = {"available": True, "value": population}
    for basis_key in ("with_spam", "without_spam"):
        subject = analysis["type_shares"][basis_key]["client"]
        subject["categories"] = {key: {"count": 20 if key == "other" and basis_key == "with_spam" else 0,
                                      "share": 0} for key in KEYS}
    ws = render_type_shares_showcase(Workbook(), analysis)
    rows = _labels(ws)
    assert ws.cell(rows["Итого оценка доноров без спама"], 2).value == (0 if population == 0 else None)
    assert ws.cell(rows["Коэффициент пересчёта: всего / выборка без спама"], 2).value is None
    for _key, label in TYPE_SHARE_KEYS:
        assert ws.cell(rows[f"Оценка: {label}"], 2).value is None
        assert ws.cell(rows[f"Оценка: {label}"], 3).value == "доля не определена"
