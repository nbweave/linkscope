"""Composition percentages are readable without changing calculation inputs."""

from __future__ import annotations

from copy import deepcopy
from itertools import permutations
from math import nextafter

import openpyxl
import pytest

from linkscope.reporting.contracts import LINK_TYPES, TARIFF_IDS, TYPE_SHARE_KEYS
from linkscope.reporting.tariff_options import _composition_rows
from tests.offline_ahrefs import block_sockets


ORDINARY_PERCENT = "#,##0.00%"


def _inputs(key, values):
    full, clean, used = values
    categories = {name: {"count": 1, "share": 0.1} for name, _label in TYPE_SHARE_KEYS}
    analysis = {"competitors": [{"domain": "rival.example"}], "type_shares": {}}
    for basis, value in (("with_spam", full), ("without_spam", clean)):
        analysis["type_shares"][basis] = {
            "competitors": [{"domain": "rival.example", "categories": deepcopy(categories)}],
            "competitor_average": {key: {"share": value}},
        }
    tariffs = {
        "type_proportions": {key: used},
        "tariffs": {
            tariff_id: {"quantities": {name: 7 for name, _label in LINK_TYPES}}
            for tariff_id in TARIFF_IDS
        },
    }
    return analysis, tariffs


def _saved_cells(tmp_path, key, values):
    inputs = _inputs(key, values)
    before = deepcopy(inputs)
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    row = 3 + next(index for index, (name, _label) in enumerate(LINK_TYPES) if name == key)
    with block_sockets():
        _composition_rows(sheet, *inputs, start_row=0, last_column=8)
        cells = tuple(sheet.cell(row, column) for column in range(2, 5))
        for cell, value in zip(cells, values):
            if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 1:
                assert cell.value == value
        assert inputs == before
        path = tmp_path / "composition.xlsx"
        workbook.save(path)
        reopened = openpyxl.load_workbook(path)
    return tuple(reopened.active.cell(row, column) for column in range(2, 5))


@pytest.mark.parametrize("key", [key for key, _label in LINK_TYPES])
@pytest.mark.parametrize(
    "values",
    [
        (0.37, 0.500040330711837, 0.5000403307118371),
        (0.31, 0.25, 0.25000000000000006),
        (0.17, 0.1234567890123456, 0.1234567890123457),
        (0.09, 0.0001000040330711837, nextafter(0.0001000040330711837, 1)),
        (0.83, 0.9998000040330711, 0.9998000040330712),
    ],
)
def test_ordinary_shares_ignore_float_residue_for_every_type(tmp_path, key, values):
    cells = _saved_cells(tmp_path, key, values)
    assert [cell.number_format for cell in cells] == [ORDINARY_PERCENT] * 3


@pytest.mark.parametrize("values", list(permutations((0.37, 0.500040330711837, 0.5000403307118371))))
def test_percent_precision_is_independent_of_share_column_order(tmp_path, values):
    cells = _saved_cells(tmp_path, LINK_TYPES[0][0], values)
    assert [cell.number_format for cell in cells] == [ORDINARY_PERCENT] * 3


@pytest.mark.parametrize(
    "share, expected_format",
    [
        (1e-12, '"<0.01%"'),
        (1e-8, '"<0.01%"'),
        (0.00004, '"<0.01%"'),
        (0.01, ORDINARY_PERCENT),
        (0.123456789, ORDINARY_PERCENT),
        (0.5, ORDINARY_PERCENT),
        (0.99, ORDINARY_PERCENT),
    ],
)
def test_adjacent_float_shares_have_bounded_per_cell_display(tmp_path, share, expected_format):
    values = (share, nextafter(share, 1), share)
    cells = _saved_cells(tmp_path, LINK_TYPES[0][0], values)
    assert [cell.number_format for cell in cells] == [expected_format] * 3


def test_repeated_percentage_rendering_is_stable(tmp_path):
    values = (1e-8, 0.5000403307118371, 0.9999999999999999)
    first = _saved_cells(tmp_path, LINK_TYPES[0][0], values)
    second = _saved_cells(tmp_path, LINK_TYPES[0][0], values)
    assert [(cell.value, cell.number_format) for cell in first] == [
        (cell.value, cell.number_format) for cell in second
    ]


def test_saved_numeric_values_and_meaningful_differences_are_preserved(tmp_path):
    values = (0.37, 0.500040330711837, 0.5000403307118371)
    cells = _saved_cells(tmp_path, LINK_TYPES[0][0], values)
    assert tuple(cell.value for cell in cells) == values
    assert all(cell.data_type == "n" for cell in cells)
    distinct = (0.1234, 0.1235, 0.8765)
    cells = _saved_cells(tmp_path, LINK_TYPES[0][0], distinct)
    assert tuple(cell.value for cell in cells) == distinct
    assert [cell.number_format for cell in cells] == [ORDINARY_PERCENT] * 3


@pytest.mark.parametrize(
    "value, expected_format",
    [
        (0, ORDINARY_PERCENT),
        (-0.0, ORDINARY_PERCENT),
        (1, ORDINARY_PERCENT),
        (1e-8, '"<0.01%"'),
        (5e-324, '"<0.01%"'),
        (0.00004999999999999, '"<0.01%"'),
        (0.00005, ORDINARY_PERCENT),
        (0.00005000000000001, ORDINARY_PERCENT),
        (0.9999499999999999, ORDINARY_PERCENT),
        (0.99995, '">99.99%"'),
        (0.9999500000000001, '">99.99%"'),
        (0.9999999999999999, '">99.99%"'),
    ],
)
def test_rounding_boundaries_remain_honest_without_long_decimals(tmp_path, value, expected_format):
    cells = _saved_cells(tmp_path, LINK_TYPES[0][0], (value, value, value))
    assert [cell.number_format for cell in cells] == [expected_format] * 3
    assert tuple(cell.value for cell in cells) == (value, value, value)
    assert all(cell.data_type == "n" for cell in cells)


@pytest.mark.parametrize("invalid", [None, True, -1e-8, 1.00000001, float("inf"), float("nan")])
def test_unknown_and_invalid_shares_are_not_measured_zero(tmp_path, invalid):
    cells = _saved_cells(tmp_path, LINK_TYPES[0][0], (invalid, invalid, invalid))
    assert [cell.value for cell in cells] == ["нет среднего", "нет среднего", "нет данных"]
    assert [cell.number_format for cell in cells] == ["General"] * 3
