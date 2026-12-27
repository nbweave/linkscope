# -*- coding: utf-8 -*-
"""Values-only / DR-chart / atomic-replacement regressions for SA-08.

Expected display numbers come from upstream analysis/tariffs JSON fields only.
Renderer formula helpers are never consulted.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import openpyxl
import pytest
from openpyxl.utils import get_column_letter
from openpyxl.workbook.workbook import Workbook as OpenpyxlWorkbook

from linkscope.modules.report import (
    ANALYSIS_METRIC_ROWS,
    LINK_TYPES,
    OFFER_METRIC_ROWS,
    SHEET_ANALYSIS,
    SHEET_NAMES,
    SHEET_OFFER,
    SHEET_PLAN,
    TARIFF_HEADER_ROWS,
    TARIFF_IDS,
    TARIFF_LABELS,
    ReportError,
    build_workbook,
)
from linkscope.analysis.metrics import competitor_median
from linkscope.reporting.comparison import _MEDIAN_BENCHMARK_METRICS
from linkscope.reporting.contracts import DR_TABLE_HEADERS
from tests.test_report import _plan_rows, make_contracts
from linkscope.reporting.workbook import _validate_saved_workbook

# Historical pre-fix inventory (kind-count growth: only offer_dynamics grows).
PRE_FIX_FORMULA_COUNTS = {3: 90, 4: 91, 5: 92, 6: 93}
PRE_FIX_CHART_COUNTS = {3: 0, 4: 0, 5: 0, 6: 0}

DR_SAMPLE_TITLE = "Распределение доноров по DR в собранной выборке"
AHREFS_LABEL = "Domain Rating by Ahrefs"
AHREFS_URL = "https://ahrefs.com/"

OFFER_FIRST_METRIC_ROW = 3
OFFER_DYNAMICS_ROW = 12


def _metric_value(raw: dict[str, Any]) -> Any:
    if not raw.get("available", True):
        return None
    return raw.get("value")


def _as_decimal(value: Any) -> Decimal:
    return Decimal(str(value))


def _resolve_unit_price(block: dict[str, Any], key: str, price_list: dict[str, Any]) -> Any:
    unit_prices = block.get("unit_prices") or {}
    if key in unit_prices and unit_prices[key] is not None:
        return unit_prices[key]
    list_prices = (price_list or {}).get("unit_prices") or {}
    if key in list_prices and list_prices[key] is not None:
        return list_prices[key]
    return None


def expected_line_total(
    block: dict[str, Any],
    key: str,
    price_list: dict[str, Any],
) -> Decimal | None:
    """Schema path: explicit line_totals[key], else qty * resolved unit price."""
    line_totals = block.get("line_totals")
    if isinstance(line_totals, dict) and key in line_totals:
        return _as_decimal(line_totals[key])
    quantities = block.get("quantities") or {}
    if key not in quantities:
        return None
    qty = _as_decimal(quantities[key])
    price = _resolve_unit_price(block, key, price_list)
    if price is None:
        # Positive qty without a resolvable price is unavailable, not zero.
        return None
    return qty * _as_decimal(price)


def offer_average_col(n: int) -> int:
    return 3 + n


def offer_price_col(n: int) -> int:
    return offer_average_col(n) + 4


def analysis_average_col(n: int) -> int:
    return 3 + n


def analysis_gap_col(n: int) -> int:
    return 4 + n


def _iter_formula_cells(wb: openpyxl.Workbook) -> list[tuple[str, str, Any, str]]:
    found: list[tuple[str, str, Any, str]] = []
    for sheet_name in wb.sheetnames:
        ws = wb[sheet_name]
        for row in ws.iter_rows():
            for cell in row:
                value = cell.value
                if cell.data_type == "f" or (isinstance(value, str) and value.startswith("=")):
                    found.append((sheet_name, cell.coordinate, value, cell.number_format))
    return found


def _chart_title_text(chart: Any) -> str:
    title = getattr(chart, "title", None)
    if title is None:
        return ""
    if isinstance(title, str):
        return title
    tx = getattr(title, "tx", None)
    if tx is not None:
        rich = getattr(tx, "rich", None)
        if rich is not None:
            parts: list[str] = []
            for paragraph in getattr(rich, "p", []) or []:
                for el in getattr(paragraph, "r", []) or []:
                    if getattr(el, "t", None) is not None:
                        parts.append(str(el.t))
            if parts:
                return "".join(parts)
    if getattr(title, "text", None) is not None:
        return str(title.text)
    return str(title)


def _cell_equals(actual: Any, expected: Any, *, money: bool = False) -> bool:
    if expected is None:
        return actual is None
    if actual is None:
        return False
    if money:
        return _as_decimal(actual) == _as_decimal(expected)
    if isinstance(expected, (int, float, Decimal)) and isinstance(actual, (int, float, Decimal)):
        # Tariff money stays exact Decimal(str). Non-money MetricValue floats can
        # shift by 1 ULP when openpyxl writes OOXML; that is serialization, not a
        # new average or ratio.
        return actual == pytest.approx(float(expected))
    return actual == expected


def _plan_tariff_blocks(ws) -> dict[str, int]:
    """Locate plan tariff title rows by visible TARIFF_LABELS text."""
    found: dict[str, int] = {}
    labels = {label: tid for tid, label in TARIFF_LABELS.items()}
    for row in range(1, ws.max_row + 1):
        value = ws.cell(row, 1).value
        if value in labels:
            found[labels[value]] = row
    return found


def expected_display_bindings(n: int, analysis: dict[str, Any], tariffs: dict[str, Any]):
    """Complete pre-fix formula replacement map: one upstream field per kind slot."""
    bindings: list[dict[str, Any]] = []
    avg_col = offer_average_col(n)
    price_col = offer_price_col(n)
    price_list = tariffs.get("price_list") or {}

    for index, (_label, key, has_avg) in enumerate(OFFER_METRIC_ROWS):
        if not has_avg:
            continue
        row = OFFER_FIRST_METRIC_ROW + index
        bindings.append(
            {
                "sheet": SHEET_OFFER,
                "row": row,
                "col": avg_col,
                "kind": "offer_average",
                "expected": _metric_value(analysis["averages"][key]),
                "money": False,
            }
        )

    subjects = [analysis["client"], *analysis["competitors"]]
    assert len(subjects) == n + 1
    for offset, subject in enumerate(subjects):
        bindings.append(
            {
                "sheet": SHEET_OFFER,
                "row": OFFER_DYNAMICS_ROW,
                "col": 2 + offset,
                "kind": "offer_dynamics",
                "expected": _metric_value(subject["metrics"]["dynamics_f"]),
                "money": False,
            }
        )

    a_avg = analysis_average_col(n)
    a_gap = analysis_gap_col(n)
    for index, (_label, key, has_avg) in enumerate(ANALYSIS_METRIC_ROWS):
        row = 2 + index
        if not has_avg:
            continue
        # On a median-governed row the primary pair holds the median of the same
        # competitor observations and the signed mean moves to the reference pair.
        governed = key in _MEDIAN_BENCHMARK_METRICS
        mean_col, mean_gap_col = (a_avg + 2, a_gap + 2) if governed else (a_avg, a_gap)
        if governed:
            observations = [
                _metric_value(subject["metrics"][key])
                for subject in analysis["competitors"]
            ]
            median = competitor_median(
                [float(value) for value in observations if value is not None]
            )
            client_value = _metric_value(analysis["client"]["metrics"][key])
            bindings.append(
                {
                    "sheet": SHEET_ANALYSIS,
                    "row": row,
                    "col": a_avg,
                    "kind": "analysis_median",
                    "expected": median,
                    "money": False,
                }
            )
            bindings.append(
                {
                    "sheet": SHEET_ANALYSIS,
                    "row": row,
                    "col": a_gap,
                    "kind": "analysis_median_gap",
                    "expected": None
                    if median is None or client_value is None
                    else median - float(client_value),
                    "money": False,
                }
            )
        bindings.append(
            {
                "sheet": SHEET_ANALYSIS,
                "row": row,
                "col": mean_col,
                "kind": "analysis_average",
                "expected": _metric_value(analysis["averages"][key]),
                "money": False,
            }
        )
        bindings.append(
            {
                "sheet": SHEET_ANALYSIS,
                "row": row,
                "col": mean_gap_col,
                "kind": "analysis_gap",
                "expected": _metric_value(analysis["gaps"][key]),
                "money": False,
            }
        )

    for tariff_id in TARIFF_IDS:
        header_row = TARIFF_HEADER_ROWS[tariff_id]
        block = tariffs["tariffs"][tariff_id]
        for link_index, (key, _ru) in enumerate(LINK_TYPES):
            row = header_row + 1 + link_index
            bindings.append(
                {
                    "sheet": SHEET_OFFER,
                    "row": row,
                    "col": price_col,
                    "kind": "tariff_line",
                    "expected": expected_line_total(block, key, price_list),
                    "money": True,
                }
            )
        total_row = header_row + 1 + len(LINK_TYPES)
        bindings.append(
            {
                "sheet": SHEET_OFFER,
                "row": total_row,
                "col": price_col,
                "kind": "tariff_grand_total",
                "expected": _as_decimal(block["total"]),
                "money": True,
            }
        )

    return bindings


def _extend_with_plan_bindings(
    bindings: list[dict[str, Any]],
    ws_plan,
    tariffs: dict[str, Any],
) -> list[dict[str, Any]]:
    """Plan tariff lines/totals: discover title rows from labels, not formula text."""
    price_list = tariffs.get("price_list") or {}
    blocks = _plan_tariff_blocks(ws_plan)
    assert set(blocks) == set(TARIFF_IDS)
    out = list(bindings)
    for tariff_id, title_row in blocks.items():
        block = tariffs["tariffs"][tariff_id]
        for link_index, (key, ru_name) in enumerate(LINK_TYPES):
            row = title_row + 1 + link_index
            assert ws_plan.cell(row, 1).value == ru_name
            out.append(
                {
                    "sheet": SHEET_PLAN,
                    "row": row,
                    "col": 3,
                    "kind": "tariff_line",
                    "expected": expected_line_total(block, key, price_list),
                    "money": True,
                }
            )
        total_row = title_row + 1 + len(LINK_TYPES)
        out.append(
            {
                "sheet": SHEET_PLAN,
                "row": total_row,
                "col": 3,
                "kind": "tariff_grand_total",
                "expected": _as_decimal(block["total"]),
                "money": True,
            }
        )
    return out


def _write_report(tmp_path: Path, n: int, **kwargs):
    analysis, tariffs, forecast, plan = make_contracts(n, **kwargs)
    path = tmp_path / f"values-only-n{n}.xlsx"
    build_workbook(analysis, tariffs, forecast, plan, path)
    return path, analysis, tariffs, forecast, plan


def _unavailable_mv() -> dict[str, Any]:
    return {"available": False, "value": None, "absence_reason": "NOT_AVAILABLE"}


@pytest.mark.parametrize("n", [3, 4, 5, 6])
def test_pre_fix_formula_inventory(tmp_path: Path, n: int) -> None:
    """Historical inventory size still classifies every former formula slot.

    Pre-fix workbooks had 90+(N-3) formulas and zero charts. After values-only
    replacement the live file must not still contain that inventory; the
    coordinate map remains complete against the historical count.
    """
    assert PRE_FIX_FORMULA_COUNTS[n] == 90 + (n - 3)
    assert PRE_FIX_CHART_COUNTS[n] == 0
    path, analysis, tariffs, _forecast, _plan = _write_report(tmp_path, n)
    wb = openpyxl.load_workbook(path)
    bindings = expected_display_bindings(n, analysis, tariffs)
    bindings = _extend_with_plan_bindings(bindings, wb[SHEET_PLAN], tariffs)
    kind_counts: dict[str, int] = {}
    for item in bindings:
        kind_counts[item["kind"]] = kind_counts.get(item["kind"], 0) + 1
    # The median pair is new client-facing evidence, never a pre-fix formula slot,
    # so it is counted separately from the historical inventory.
    historical = {
        kind: count
        for kind, count in kind_counts.items()
        if kind not in ("analysis_median", "analysis_median_gap")
    }
    assert sum(historical.values()) == PRE_FIX_FORMULA_COUNTS[n]
    assert kind_counts["analysis_median"] == len(_MEDIAN_BENCHMARK_METRICS)
    assert kind_counts["analysis_median_gap"] == len(_MEDIAN_BENCHMARK_METRICS)
    assert _iter_formula_cells(wb) == []
    assert len(wb[SHEET_ANALYSIS]._charts) >= 1
    wb.close()


@pytest.mark.parametrize("n", [3, 4, 5, 6])
def test_zero_formulas_all_sheets(tmp_path: Path, n: int) -> None:
    path, *_ = _write_report(tmp_path, n)
    saved = openpyxl.load_workbook(path)
    assert _iter_formula_cells(saved) == []
    for sheet_name in saved.sheetnames:
        ws = saved[sheet_name]
        for row in ws.iter_rows():
            for cell in row:
                value = cell.value
                assert cell.data_type != "f"
                assert not (isinstance(value, str) and value.startswith("="))
    saved.close()
    reopened = openpyxl.load_workbook(path)
    assert _iter_formula_cells(reopened) == []
    reopened.close()


@pytest.mark.parametrize("n", [3, 4, 5, 6])
def test_data_only_contract_values(tmp_path: Path, n: int) -> None:
    path, analysis, tariffs, _forecast, _plan = _write_report(tmp_path, n)
    wb_formulas = openpyxl.load_workbook(path)
    # Post-fix: zero formulas. Pre-fix this documents the replacement surface.
    formula_cells = _iter_formula_cells(wb_formulas)
    bindings = expected_display_bindings(n, analysis, tariffs)
    bindings = _extend_with_plan_bindings(bindings, wb_formulas[SHEET_PLAN], tariffs)
    wb_formulas.close()

    kind_counts: dict[str, int] = {}
    for item in bindings:
        kind_counts[item["kind"]] = kind_counts.get(item["kind"], 0) + 1
    assert kind_counts["offer_average"] == 6
    assert kind_counts["offer_dynamics"] == n + 1
    assert kind_counts["analysis_average"] == 12
    assert kind_counts["analysis_gap"] == 12
    assert kind_counts["tariff_line"] == 48
    assert kind_counts["tariff_grand_total"] == 8
    # The median pair is new client-facing evidence, never a pre-fix formula slot.
    assert kind_counts["analysis_median"] == len(_MEDIAN_BENCHMARK_METRICS)
    assert kind_counts["analysis_median_gap"] == len(_MEDIAN_BENCHMARK_METRICS)
    historical = sum(
        count
        for kind, count in kind_counts.items()
        if kind not in ("analysis_median", "analysis_median_gap")
    )
    assert historical == PRE_FIX_FORMULA_COUNTS[n]
    # Every pre-fix formula coordinate is covered exactly once by the map.
    if formula_cells:
        formula_coords = {(sheet, coord) for sheet, coord, _value, _fmt in formula_cells}
        mapped_coords = {
            (item["sheet"], get_column_letter(item["col"]) + str(item["row"]))
            for item in bindings
        }
        assert formula_coords == mapped_coords

    data_only = openpyxl.load_workbook(path, data_only=True)
    for item in bindings:
        actual = data_only[item["sheet"]].cell(item["row"], item["col"]).value
        assert _cell_equals(actual, item["expected"], money=item["money"]), (
            item["kind"],
            item["sheet"],
            item["row"],
            item["col"],
            actual,
            item["expected"],
        )
    data_only.close()


@pytest.mark.parametrize("n", [3, 4, 5, 6])
def test_unavailable_is_explicit_without_fabricated_values(tmp_path: Path, n: int) -> None:
    analysis, tariffs, forecast, plan = make_contracts(n)
    analysis["averages"]["backlinks"] = _unavailable_mv()
    analysis["gaps"]["backlinks"] = _unavailable_mv()
    analysis["client"]["metrics"]["dynamics_f"] = _unavailable_mv()
    analysis["competitors"][0]["metrics"]["dynamics_f"] = _unavailable_mv()
    path = tmp_path / f"unavailable-n{n}.xlsx"
    build_workbook(analysis, tariffs, forecast, plan, path)

    avg_col = offer_average_col(n)
    a_avg = analysis_average_col(n)
    a_gap = analysis_gap_col(n)
    data_only = openpyxl.load_workbook(path, data_only=True)
    offer = data_only[SHEET_OFFER]
    analysis_ws = data_only[SHEET_ANALYSIS]
    for cell in (
        offer.cell(OFFER_FIRST_METRIC_ROW, avg_col),
        offer.cell(OFFER_DYNAMICS_ROW, 2),
        offer.cell(OFFER_DYNAMICS_ROW, 3),
        analysis_ws.cell(2, a_avg + 2),
        analysis_ws.cell(2, a_gap + 2),
    ):
        assert cell.value == "н/д"
        assert cell.value != 0
    observations = [float(peer["metrics"]["backlinks"]["value"]) for peer in analysis["competitors"]]
    median = competitor_median(observations)
    assert analysis_ws.cell(2, a_avg).value == median
    assert analysis_ws.cell(2, a_gap).value == median - analysis["client"]["metrics"]["backlinks"]["value"]
    data_only.close()

    # Values-only reopen must not materialize fabricated zeros either.
    normal = openpyxl.load_workbook(path)
    for cell in (
        normal[SHEET_OFFER].cell(OFFER_FIRST_METRIC_ROW, avg_col),
        normal[SHEET_OFFER].cell(OFFER_DYNAMICS_ROW, 2),
        normal[SHEET_ANALYSIS].cell(2, a_avg + 2),
        normal[SHEET_ANALYSIS].cell(2, a_gap + 2),
    ):
        value = cell.value
        if isinstance(value, str) and value.startswith("="):
            pytest.fail(f"unavailable cell still formula-backed: {cell.coordinate}={value!r}")
        assert value == "н/д"
        assert value != 0
    assert normal[SHEET_ANALYSIS].cell(2, a_avg).value == median
    assert normal[SHEET_ANALYSIS].cell(2, a_gap).value == median - analysis["client"]["metrics"]["backlinks"]["value"]
    normal.close()


@pytest.mark.parametrize("n", [3, 4, 5, 6])
def test_dr_chart_round_trip(tmp_path: Path, n: int) -> None:
    path, analysis, _tariffs, _forecast, _plan = _write_report(tmp_path, n)
    wb = openpyxl.load_workbook(path)
    analysis_ws = wb[SHEET_ANALYSIS]
    charts = list(analysis_ws._charts)
    assert len(charts) >= 1
    chart = charts[0]
    title_text = _chart_title_text(chart)
    assert DR_SAMPLE_TITLE in title_text
    assert len(chart.series) == n + 1
    assert chart.visible_cells_only is False
    helper_cols = range(16, 16 + n + 2)
    assert all(analysis_ws.column_dimensions[get_column_letter(col)].hidden for col in helper_cols)
    for index, series in enumerate(chart.series):
        col = get_column_letter(17 + index)
        assert series.tx.strRef.f.endswith(f"!{col}17")
        assert series.val.numRef.f.endswith(f"!${col}$18:${col}$19")
        assert series.cat.numRef.f.endswith("!$P$18:$P$19")

    # Visible table keeps counts; shares stay the literal upstream bucket shares.
    subjects = [analysis["dr_distribution"]["client"], *analysis["dr_distribution"]["competitors"]]
    # Locate first subject header row under the DR section.
    header_rows: list[int] = []
    for row in range(1, analysis_ws.max_row + 1):
        if analysis_ws.cell(row, 1).value in {subject["domain"] for subject in subjects}:
            if analysis_ws.cell(row, 2).value == DR_TABLE_HEADERS[0]:
                header_rows.append(row)
    assert len(header_rows) == n + 1
    for subject, header_row in zip(subjects, header_rows, strict=True):
        for bucket_index, bucket in enumerate(subject["buckets"]):
            row = header_row + 1 + bucket_index
            assert analysis_ws.cell(row, 4).value == bucket["count"]
            assert _as_decimal(analysis_ws.cell(row, 5).value) == _as_decimal(bucket["share"])

    attribution = [
        cell
        for row in analysis_ws.iter_rows()
        for cell in row
        if cell.value == AHREFS_LABEL
    ]
    assert len(attribution) == 1
    assert attribution[0].hyperlink is not None
    assert attribution[0].hyperlink.target == AHREFS_URL

    offer = wb[SHEET_OFFER]
    assert offer["A13"].value == AHREFS_LABEL
    assert offer["A13"].hyperlink is not None
    assert offer["A13"].hyperlink.target == AHREFS_URL
    wb.close()


@pytest.mark.parametrize("n", [3, 4, 5, 6])
def test_incompatible_buckets_fail_closed(tmp_path: Path, n: int) -> None:
    analysis, tariffs, forecast, plan = make_contracts(n)
    analysis["dr_distribution"]["competitors"][0]["buckets"] = [
        {"dr_min": 0, "dr_max": 20, "count": 5, "share": 0.5},
        {"dr_min": 20, "dr_max": 100, "count": 5, "share": 0.5},
    ]
    path = tmp_path / f"bad-buckets-n{n}.xlsx"
    preexisting = b"PREEXISTING-BUCKETS-" + bytes([n])
    path.write_bytes(preexisting)
    with pytest.raises(ReportError):
        build_workbook(analysis, tariffs, forecast, plan, path)
    assert path.read_bytes() == preexisting


def test_dr_subject_order_mismatch_fails_closed(tmp_path: Path) -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    analysis["dr_distribution"]["competitors"][0]["domain"] = "wrong.example"
    path = tmp_path / "wrong-dr-subject.xlsx"
    with pytest.raises(ReportError, match="порядком субъектов"):
        build_workbook(analysis, tariffs, forecast, plan, path)
    assert not path.exists()


@pytest.mark.parametrize("n", [3, 4, 5, 6])
def test_line_totals_contradict_total_fail_closed(tmp_path: Path, n: int) -> None:
    analysis, tariffs, forecast, plan = make_contracts(n)
    tariffs["tariffs"]["starter"]["line_totals"]["crowd"] = 99999
    path = tmp_path / f"bad-total-n{n}.xlsx"
    preexisting = b"PREEXISTING-TOTAL-" + bytes([n])
    path.write_bytes(preexisting)
    with pytest.raises(ReportError):
        build_workbook(analysis, tariffs, forecast, plan, path)
    assert path.read_bytes() == preexisting


@pytest.mark.parametrize("n", [3, 4, 5, 6])
def test_missing_price_positive_qty_blank_or_fail_closed(tmp_path: Path, n: int) -> None:
    analysis, tariffs, forecast, plan = make_contracts(n)
    for block in tariffs["tariffs"].values():
        block["unit_prices"]["crowd"] = None
        line_totals = dict(block.get("line_totals") or {})
        line_totals.pop("crowd", None)
        block["line_totals"] = line_totals
    tariffs["price_list"]["unit_prices"]["crowd"] = None

    path = tmp_path / f"missing-price-n{n}.xlsx"
    preexisting = b"PREEXISTING-PRICE-" + bytes([n])
    path.write_bytes(preexisting)

    # Required total still includes the crowd contribution from make_contracts,
    # so missing crowd line must fail closed (no silent zero, no candidate file).
    with pytest.raises(ReportError):
        build_workbook(analysis, tariffs, forecast, plan, path)
    assert path.read_bytes() == preexisting


def test_all_positive_lines_without_prices_fail_closed(tmp_path: Path) -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    block = tariffs["tariffs"]["starter"]
    block["line_totals"] = {}
    quantities = {key: 1 for key, _label in LINK_TYPES}
    block["quantities"] = quantities
    plan["first_month"]["starter"]["rows"] = _plan_rows(quantities)
    for key, _label in LINK_TYPES:
        block["unit_prices"][key] = None
        tariffs["price_list"]["unit_prices"][key] = None
    path = tmp_path / "all-prices-missing.xlsx"
    with pytest.raises(ReportError, match="неполные суммы строк"):
        build_workbook(analysis, tariffs, forecast, plan, path)
    assert not path.exists()


def test_postcondition_rejects_literal_value_loss(tmp_path: Path) -> None:
    path, *_ = _write_report(tmp_path, 3)
    expected = openpyxl.load_workbook(path)
    broken = openpyxl.load_workbook(path)
    broken[SHEET_OFFER].cell(OFFER_FIRST_METRIC_ROW, offer_average_col(3)).value = None
    broken_path = tmp_path / "broken-values.xlsx"
    broken.save(broken_path)
    broken.close()
    with pytest.raises(ReportError, match="литеральные значения"):
        _validate_saved_workbook(broken_path, expected)
    expected.close()


def test_postcondition_failure_preserves_destination(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Injected save failure must preserve destination bytes.

    Current unfixed path saves directly via Workbook.save with no temp staging.
    After atomic temp+validate+replace, only the temp file may be removed.
    """
    analysis, tariffs, forecast, plan = make_contracts(3)
    path = tmp_path / "dest.xlsx"
    preexisting = b"UNIQUE-DESTINATION-BYTES-SA08"
    path.write_bytes(preexisting)

    def _boom(self, filename):  # noqa: ANN001
        raise OSError("injected workbook save failure")

    monkeypatch.setattr(OpenpyxlWorkbook, "save", _boom)
    with pytest.raises(OSError, match="injected workbook save failure"):
        build_workbook(analysis, tariffs, forecast, plan, path)
    assert path.read_bytes() == preexisting
    # No replacement candidate should remain beside the destination.
    leftovers = [p for p in tmp_path.iterdir() if p != path]
    assert leftovers == []


@pytest.mark.parametrize("n", [3, 4, 5, 6])
def test_public_contract_and_layout(tmp_path: Path, n: int) -> None:
    path, _analysis, _tariffs, _forecast, _plan = _write_report(tmp_path, n)
    assert callable(build_workbook)
    wb = openpyxl.load_workbook(path)
    assert list(SHEET_NAMES) == list(wb.sheetnames) or set(SHEET_NAMES) <= set(wb.sheetnames)
    # Nine sheets: the non-spam basis moved under the tariffs on the offer sheet.
    assert len(SHEET_NAMES) == 9

    avg_col = offer_average_col(n)
    assert avg_col == 3 + n
    offer = wb[SHEET_OFFER]
    assert offer.cell(2, avg_col).value == "Среднее"

    # Number formats on former formula cells stay in the current format set.
    money_fmt = "#,##0"
    pct_fmt = "0.00%"
    assert offer.cell(OFFER_FIRST_METRIC_ROW, avg_col).number_format in {money_fmt, "#,##0.00"}
    assert offer.cell(OFFER_DYNAMICS_ROW, 2).number_format == pct_fmt
    assert offer.cell(TARIFF_HEADER_ROWS["starter"] + 1, offer_price_col(n)).number_format == money_fmt
    assert offer.cell(TARIFF_HEADER_ROWS["starter"] + 1 + len(LINK_TYPES), offer_price_col(n)).number_format == (
        money_fmt
    )

    analysis_ws = wb[SHEET_ANALYSIS]
    assert analysis_ws.cell(2, analysis_average_col(n)).number_format in {money_fmt, "#,##0.00"}
    assert analysis_ws.cell(2, analysis_gap_col(n)).number_format in {money_fmt, "#,##0.00"}

    plan = wb[SHEET_PLAN]
    blocks = _plan_tariff_blocks(plan)
    first = blocks["starter"]
    assert plan.cell(first + 1, 3).number_format == money_fmt
    wb.close()


@pytest.mark.parametrize("n", [3, 4, 5, 6])
def test_successful_build_writes_valid_xlsx(tmp_path: Path, n: int) -> None:
    """Positive control: successful build yields a re-openable xlsx.

    Architect must still verify implementer temp-file cleanup on postcondition failure;
    this module cannot patch private save helpers without mirroring production.
    """
    path, *_ = _write_report(tmp_path, n)
    assert path.is_file()
    assert path.read_bytes()[:2] == b"PK"
    wb = openpyxl.load_workbook(path)
    assert SHEET_OFFER in wb.sheetnames
    wb.close()
