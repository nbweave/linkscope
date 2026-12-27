# -*- coding: utf-8 -*-
"""Layout and formula tests for module 7 (workbook assembler)."""

from __future__ import annotations

import json
from pathlib import Path

import openpyxl
from openpyxl.worksheet.worksheet import Worksheet
import pytest
from openpyxl.utils import get_column_letter

from linkscope.modules.report import (
    ANALYSIS_METRIC_ROWS,
    FORECAST_TEMPLATE_DISCLAIMER,
    MAX_COMPETITORS,
    MAX_SHEET_NAME,
    MIN_COMPETITORS,
    OFFER_METRIC_ROWS,
    SHEET_ANALYSIS,
    SHEET_CONCLUSIONS,
    SHEET_FORECAST,
    SHEET_FORECAST_LINKS,
    SHEET_NAMES,
    SHEET_OFFER,
    SHEET_PLAN,
    SHEET_STRATEGY,
    SHEET_TYPE_SHARES_SHOWCASE,
    SHEET_TYPE_SHARES_TARIFF,
    SHEET_WARNINGS,
    TARIFF_HEADER_ROWS,
    TARIFF_IDS,
    TARIFF_LABELS,
    ReportError,
    build_workbook,
    build_workbook_with_diagnostics,
    offer_layout,
)
from linkscope.modules.texts import BASE_POTENTIAL_LABEL, REQUIRED_IDENTIFIERS, collect_named_values, digit_runs
from linkscope.reporting.delivery import _potential_only_text

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "manual_example"
EXPECTED_PATH = FIXTURES / "expected.json"


def _mv(value: float | int | None) -> dict:
    if value is None:
        return {"available": False, "value": None, "absence_reason": "NOT_AVAILABLE"}
    return {"available": True, "value": value}


def _dofollow(dofollow: float = 0.572, nofollow: float = 0.428) -> dict:
    return {"available": True, "dofollow": dofollow, "nofollow": nofollow}


def _metrics(
    backlinks: int,
    rd: int,
    traffic: int,
    *,
    ur: float = 10,
    dr: float = 40,
    keywords: int = 100,
    links_growth: int = 20,
    rd_growth: int = 10,
) -> dict:
    return {
        "backlinks": _mv(backlinks),
        "referring_domains": _mv(rd),
        "referring_domains_non_spam": _mv(max(rd - 5, 0)),
        "url_rating": _mv(ur),
        "domain_rating": _mv(dr),
        "url_traffic": _mv(traffic),
        "keywords": _mv(keywords),
        "dofollow_nofollow": _dofollow(),
        "links_growth_year": _mv(links_growth),
        "referring_domains_growth_year": _mv(rd_growth),
        "referring_domains_non_spam_growth_year": _mv(max(rd_growth - 2, 0)),
        "dynamics_f": _mv(rd_growth / rd if rd else None),
        "dynamics_f_non_spam": _mv((rd_growth - 2) / rd if rd else None),
    }


def _quantities(crowd: int, articles: int, submits: int, catalogs: int = 0) -> dict:
    return {
        "crowd": crowd,
        "articles": articles,
        "submits": submits,
        "regional_directory": catalogs,
        "homepage": 0,
        "pbn": 0,
    }


PRICES = {
    "crowd": 6,
    "articles": 270,
    "submits": 2.5,
    "regional_directory": 6,
    "homepage": None,
    "pbn": None,
}


def _tariff_block(qty: dict, total: float) -> dict:
    return {
        "quantities": qty,
        "unit_prices": dict(PRICES),
        "total": total,
        "in_budget_range": True,
        "line_totals": {
            key: int(qty[key]) * float(PRICES[key] or 0) for key in qty
        },
    }


def _plan_rows(qty: dict, url: str = "https://client.com/") -> list[dict]:
    rows = []
    for key, amount in qty.items():
        if not amount:
            continue
        rows.append(
            {
                "link_type": key,
                "url": url,
                "anchor": url,
                "quantity": int(amount),
                "response_code": 200,
                "indexable": True,
                "has_redirect": False,
                "checked_at": "2026-08-17T00:00:00Z",
            }
        )
    return rows


def _strategy() -> dict:
    months = []
    for index in range(1, 7):
        months.append(
            {
                "month_index": index,
                "name": f"Месяц {index}",
                "comment": f"Комментарий месяца {index}.",
                "pages": [
                    {
                        "url": f"https://client.com/p{i}",
                        "queries": [
                            {"keyword": f"запрос {i}", "position": 4 + i, "volume": 100 * i}
                        ],
                    }
                    for i in range(1, 5)
                ],
            }
        )
    return {
        "intro": "Стратегия построена на запросах в зоне 4-20.",
        "months": months,
        "final_comment": "Страницы повторяются. Детализация ежемесячная.",
    }


def _share_cell(count: int, share: float) -> dict:
    return {"count": count, "share": share}


def _category_shares() -> dict:
    return {
        "crowd": _share_cell(10, 0.25),
        "articles": _share_cell(20, 0.50),
        "submits": _share_cell(6, 0.15),
        "pbn": _share_cell(0, 0.0),
        "web3": _share_cell(0, 0.0),
        "regional_directory": _share_cell(4, 0.10),
        "other": _share_cell(0, 0.0),
    }


def _subject_shares(domain: str, spam: dict | None = None) -> dict:
    subject = {"domain": domain, "categories": _category_shares()}
    if spam is not None:
        subject["spam"] = spam
    return subject


def _dr(domain: str) -> dict:
    return {
        "domain": domain,
        "buckets": [
            {"dr_min": 0, "dr_max": 30, "count": 5, "share": 0.5},
            {"dr_min": 30, "dr_max": 100, "count": 5, "share": 0.5},
        ],
    }


Q_MIN = _quantities(20, 0, 116, 15)  # 120 + 0 + 290 + 90 = 500
Q_BASIC = _quantities(25, 2, 100, 10)  # 150 + 540 + 250 + 60 = 1000
Q_MAX = _quantities(30, 3, 120, 35)  # 180 + 810 + 300 + 210 = 1500
Q_REAL = _quantities(40, 4, 200, 30)  # 240 + 1080 + 500 + 180 = 2000


def make_contracts(n: int = 3, *, forecast_mode: str = "full", currency: str = "USD"):
    """Minimum section 3.2 contracts for N competitors."""
    client_domain = "client.com"
    comp_domains = [f"c{i}.com" for i in range(1, n + 1)]
    client = {"domain": client_domain, "metrics": _metrics(100, 50, 200, rd_growth=10)}
    competitors = []
    for i, domain in enumerate(comp_domains, start=1):
        competitors.append(
            {
                "domain": domain,
                "metrics": _metrics(
                    100 * i,
                    40 + 10 * i,
                    300 * i,
                    ur=8 + i,
                    dr=30 + i,
                    keywords=80 + i,
                    links_growth=10 * i,
                    rd_growth=5 * i,
                ),
            }
        )
    analysis = {
        "schema_version": "1.0.0",
        "run_id": "test",
        "produced_at": "2026-08-17T00:00:00Z",
        "competitor_count": n,
        "client": client,
        "competitors": competitors,
        "averages": {
            "backlinks": _mv(sum(100 * i for i in range(1, n + 1)) / n),
            "referring_domains": _mv(sum(40 + 10 * i for i in range(1, n + 1)) / n),
            "referring_domains_non_spam": _mv(1),
            "url_rating": _mv(10),
            "domain_rating": _mv(35),
            "url_traffic": _mv(sum(300 * i for i in range(1, n + 1)) / n),
            "keywords": _mv(80),
            "links_growth_year": _mv(10),
            "referring_domains_growth_year": _mv(10),
            "referring_domains_non_spam_growth_year": _mv(8),
            "dynamics_f": _mv(0.2),
            "dynamics_f_non_spam": _mv(0.1),
        },
        "gaps": {
            "backlinks": _mv(50),
            "referring_domains": _mv(20),
            "referring_domains_non_spam": _mv(10),
            "url_rating": _mv(2),
            "domain_rating": _mv(-5),
            "url_traffic": _mv(400),
            "keywords": _mv(10),
            "links_growth_year": _mv(5),
            "referring_domains_growth_year": _mv(5),
            "referring_domains_non_spam_growth_year": _mv(3),
            "dynamics_f": _mv(0.05),
            "dynamics_f_non_spam": _mv(0.02),
        },
        "type_shares": {
            "with_spam": {
                "client": _subject_shares(client_domain, _share_cell(0, 0.0)),
                "competitors": [_subject_shares(d, _share_cell(0, 0.0)) for d in comp_domains],
                "competitor_average": _category_shares(),
            },
            "without_spam": {
                "client": _subject_shares(client_domain),
                "competitors": [_subject_shares(d) for d in comp_domains],
                "competitor_average": _category_shares(),
            },
        },
        "dr_distribution": {
            "client": _dr(client_domain),
            "competitors": [_dr(d) for d in comp_domains],
        },
        "forecast_inputs": {
            "age_difference_years": _mv(2),
            "assortment_ratio": _mv(0.4),
            "link_mass_ratio": _mv(0.5),
            "average_competitor_organic_traffic": _mv(800),
            "client_organic_traffic": _mv(200),
        },
    }
    price_geo = "tier2" if currency == "EUR" else "tier1"
    settings = {
        "geography": {"price_geo": price_geo, "country_code": "DE" if currency == "EUR" else "US"},
        "currency": currency,
        "vertical": "standard",
        "horizon_months": 12,
        "monotonicity": True,
    }
    tariffs = {
        "schema_version": "1.0.0",
        "run_id": "test",
        "produced_at": "2026-08-17T00:00:00Z",
        "settings": settings,
        "volume": {"D": 10, "k": 0.6, "L": 16.67, "N": 12, "G": 20},
        "price_list": {
            "currency": currency,
            "price_geo": price_geo,
            "vertical": "standard",
            "unit_prices": dict(PRICES),
        },
        "tariffs": {
            "starter": _tariff_block(Q_MIN, 500),
            "standard": _tariff_block(Q_BASIC, 1000),
            "growth": _tariff_block(Q_MAX, 1500),
            "scale": _tariff_block(Q_REAL, 2000),
        },
    }
    monthly = [200 + 10 * i for i in range(13)]
    scenario_full = {sid: {"monthly_organic_traffic": list(monthly)} for sid in (
        "very_pessimistic", "pessimistic", "realistic", "optimistic"
    )}
    scenario_pot = {
        sid: {"achievable_organic_traffic": 900.0}
        for sid in ("very_pessimistic", "pessimistic", "realistic", "optimistic")
    }
    if forecast_mode == "potential_only":
        forecast = {
            "schema_version": "1.0.0",
            "run_id": "test",
            "produced_at": "2026-08-17T00:00:00Z",
            "forecast_mode": "potential_only",
            "potential_ratio": 4.5,
            "withheld_reason": "достижимый трафик превышает текущий более чем втрое",
            "current_organic_traffic": 200,
            "achievable_organic_traffic": 900,
            "baseline": scenario_pot,
            "by_tariff": {tid: dict(scenario_pot) for tid in TARIFF_IDS},
        }
    else:
        forecast = {
            "schema_version": "1.0.0",
            "run_id": "test",
            "produced_at": "2026-08-17T00:00:00Z",
            "forecast_mode": "full",
            "potential_ratio": 1.4,
            "current_organic_traffic": 200,
            "baseline": scenario_full,
            "by_tariff": {tid: {k: {"monthly_organic_traffic": list(monthly)} for k in scenario_full} for tid in TARIFF_IDS},
        }
    plan = {
        "schema_version": "1.0.0",
        "run_id": "test",
        "produced_at": "2026-08-17T00:00:00Z",
        "settings": {"geography": settings["geography"], "currency": currency},
        "first_month": {
            "starter": {"rows": _plan_rows(Q_MIN)},
            "standard": {"rows": _plan_rows(Q_BASIC)},
            "growth": {"rows": _plan_rows(Q_MAX)},
            "scale": {"rows": _plan_rows(Q_REAL)},
        },
        "strategy": _strategy(),
    }
    return analysis, tariffs, forecast, plan


def _build(tmp_path: Path, n: int = 3, **kwargs):
    analysis, tariffs, forecast, plan = make_contracts(n, **kwargs)
    path = tmp_path / f"report-n{n}.xlsx"
    build_workbook(analysis, tariffs, forecast, plan, path)
    wb = openpyxl.load_workbook(path)
    return wb, analysis, path


def test_offer_layout_n3_is_frozen_template_map() -> None:
    layout = offer_layout(3)
    assert layout.client_col == 2
    assert layout.first_competitor_col == 3
    assert layout.last_competitor_col == 5
    assert layout.average_col == 6
    assert layout.gap_col == 7
    assert layout.tariff_start_col == 8
    assert layout.tariff_price_col == 10
    assert layout.client_script_compatible is True
    assert layout.average_formula(3) == "=AVERAGE(C3:E3)"
    assert layout.dynamics_formula(2) == "=B11/B4"


@pytest.mark.parametrize(
    "n, last_comp, avg, gap, tariff",
    [
        (4, 6, 7, 8, 9),
        (5, 7, 8, 9, 10),
        (6, 8, 9, 10, 11),
    ],
)
def test_offer_layout_n_gt3_moves_average_and_tariffs(
    n: int, last_comp: int, avg: int, gap: int, tariff: int
) -> None:
    layout = offer_layout(n)
    assert layout.last_competitor_col == last_comp
    assert layout.average_col == avg
    assert layout.gap_col == gap
    assert layout.tariff_start_col == tariff
    assert layout.client_script_compatible is False
    first = get_column_letter(3)
    last = get_column_letter(last_comp)
    assert layout.average_formula(3) == f"=AVERAGE({first}3:{last}3)"


def test_n_outside_range_rejected() -> None:
    with pytest.raises(ReportError):
        offer_layout(2)
    with pytest.raises(ReportError):
        offer_layout(7)


def test_n3_banner_header_and_metric_order(tmp_path: Path) -> None:
    wb, analysis, _ = _build(tmp_path, 3)
    ws = wb[SHEET_OFFER]
    assert ws["A1"].value == "Первичный анализ ссылочной массы конкурентов"
    assert ws["H1"].value == "Индивидуальные тарифы под ваш проект"
    assert ws["A2"].value == "Сайт"
    assert ws["B2"].value == "client.com"
    assert ws["C2"].value == "c1.com"
    assert ws["D2"].value == "c2.com"
    assert ws["E2"].value == "c3.com"
    assert ws["F2"].value == "Среднее"
    assert ws["G2"].value is None
    for i, (label, _key, _avg) in enumerate(OFFER_METRIC_ROWS):
        assert ws.cell(3 + i, 1).value == label
    assert ws["A12"].value == "Доля годового прироста в текущем числе доноров"
    assert ws["B3"].value == 100
    assert ws["C3"].value == 100
    assert ws["D3"].value == 200
    assert ws["E3"].value == 300


def test_n3_average_formulas_f3_f8_competitors_only(tmp_path: Path) -> None:
    wb, analysis, _ = _build(tmp_path, 3)
    ws = wb[SHEET_OFFER]
    for i, (_label, key, has_avg) in enumerate(OFFER_METRIC_ROWS):
        if not has_avg:
            continue
        row = 3 + i
        cell = ws.cell(row, 6)
        assert cell.value == analysis["averages"][key]["value"]
        assert cell.number_format == "#,##0"
    assert ws["F9"].value is None
    assert ws["F10"].value is None
    assert ws["F11"].value is None
    assert ws["F12"].value is None


def test_n3_tariffs_stay_at_hj(tmp_path: Path) -> None:
    wb, _analysis, _ = _build(tmp_path, 3)
    _, tariffs, _, _ = make_contracts(3)
    ws = wb[SHEET_OFFER]
    assert ws["H2"].value == "Starter"
    assert ws["I2"].value == "Ссылки"
    assert ws["J2"].value == "Цена в $"
    assert ws["H11"].value == "Standard"
    assert ws["H20"].value == "Growth"
    assert ws["H29"].value == "Scale"
    assert ws["H3"].value == "Крауд-маркетинг"
    assert ws["I3"].value == 20
    minimum = tariffs["tariffs"]["starter"]
    assert ws["J3"].value == minimum["line_totals"]["crowd"]
    assert ws["J4"].value == minimum["line_totals"]["articles"]
    assert ws["J5"].value == minimum["line_totals"]["submits"]
    assert ws["J9"].value == minimum["total"]
    assert ws["J18"].value == tariffs["tariffs"]["standard"]["total"]
    assert ws["J27"].value == tariffs["tariffs"]["growth"]["total"]
    assert ws["J36"].value == tariffs["tariffs"]["scale"]["total"]
    assert TARIFF_HEADER_ROWS["starter"] == 2
    assert TARIFF_HEADER_ROWS["scale"] == 29


def test_n3_dynamics_formulas(tmp_path: Path) -> None:
    wb, analysis, _ = _build(tmp_path, 3)
    ws = wb[SHEET_OFFER]
    assert ws["B12"].value == pytest.approx(analysis["client"]["metrics"]["dynamics_f"]["value"])
    assert ws["C12"].value == pytest.approx(analysis["competitors"][0]["metrics"]["dynamics_f"]["value"])
    assert ws["D12"].value == pytest.approx(analysis["competitors"][1]["metrics"]["dynamics_f"]["value"])
    assert ws["E12"].value == pytest.approx(analysis["competitors"][2]["metrics"]["dynamics_f"]["value"])
    assert ws["B12"].number_format == "0.00%"


def test_n3_client_script_anchors(tmp_path: Path) -> None:
    """The client script reads these cells from the offer sheet."""
    wb, analysis, _ = _build(tmp_path, 3)
    ws = wb[SHEET_OFFER]
    client = analysis["client"]
    comps = analysis["competitors"]
    assert ws["B2"].value == client["domain"]
    assert ws["C2"].value == comps[0]["domain"]
    assert ws["D2"].value == comps[1]["domain"]
    assert ws["E2"].value == comps[2]["domain"]
    assert ws["B4"].value == 50
    assert ws["C4"].value == 50
    assert ws["D4"].value == 60
    assert ws["E4"].value == 70
    assert ws["B7"].value == 200
    assert ws["C7"].value == 300
    assert ws["D7"].value == 600
    assert ws["E7"].value == 900


@pytest.mark.parametrize("n", [4, 5, 6])
def test_n_gt3_writes_all_competitors_and_moves_tariffs(tmp_path: Path, n: int) -> None:
    wb, analysis, _ = _build(tmp_path, n)
    ws = wb[SHEET_OFFER]
    layout = offer_layout(n)
    assert ws.cell(2, 2).value == "client.com"
    for i, comp in enumerate(analysis["competitors"]):
        col = 3 + i
        assert ws.cell(2, col).value == comp["domain"]
        assert ws.cell(3, col).value == 100 * (i + 1)
    assert ws.cell(2, layout.average_col).value == "Среднее"
    assert ws.cell(3, layout.average_col).value == analysis["averages"]["backlinks"]["value"]
    assert ws.cell(2, layout.gap_col).value is None
    t0 = layout.tariff_start_col
    assert ws.cell(2, t0).value == "Starter"
    assert ws.cell(2, t0 + 1).value == "Ссылки"
    _, tariffs, _, _ = make_contracts(n)
    assert ws.cell(3, t0 + 2).value == tariffs["tariffs"]["starter"]["line_totals"]["crowd"]
    assert ws.cell(9, t0 + 2).value == tariffs["tariffs"]["starter"]["total"]
    assert ws["H2"].value != "Starter" or n == 3
    if n >= 4:
        assert ws["H2"].value != "Starter"
    last_comp_col = 2 + n
    last_comp = analysis["competitors"][n - 1]
    assert ws.cell(12, last_comp_col).value == pytest.approx(
        last_comp["metrics"]["dynamics_f"]["value"]
    )
    assert ws.cell(12, last_comp_col).number_format == "0.00%"


def test_n4_f_is_competitor_not_average(tmp_path: Path) -> None:
    wb, analysis, _ = _build(tmp_path, 4)
    ws = wb[SHEET_OFFER]
    assert ws["F2"].value == "c4.com"
    assert ws["G2"].value == "Среднее"
    assert ws["H2"].value is None
    assert ws["I2"].value == "Starter"
    assert ws["F3"].value == 400
    assert ws["G3"].value == analysis["averages"]["backlinks"]["value"]


def test_n_gt3_not_client_script_compatible() -> None:
    for n in (4, 5, 6):
        assert offer_layout(n).client_script_compatible is False


@pytest.mark.parametrize("n", [3, 4, 5, 6])
def test_n_never_means_always_three(tmp_path: Path, n: int) -> None:
    wb, analysis, _ = _build(tmp_path, n)
    ws = wb[SHEET_OFFER]
    assert analysis["competitor_count"] == n
    assert len(analysis["competitors"]) == n
    written = [ws.cell(2, col).value for col in range(3, 3 + n)]
    assert written == [c["domain"] for c in analysis["competitors"]]
    layout = offer_layout(n)
    assert ws.cell(2, layout.average_col).value == "Среднее"
    assert len(list(layout.competitor_cols)) == n


def test_plan_four_stacked_blocks_and_formulas(tmp_path: Path) -> None:
    wb, _analysis, _ = _build(tmp_path, 3)
    _, tariffs, _, _ = make_contracts(3)
    ws = wb[SHEET_PLAN]
    assert ws.title == SHEET_PLAN
    assert len(ws.title) <= MAX_SHEET_NAME
    names = []
    for row in range(1, ws.max_row + 1):
        value = ws.cell(row, 1).value
        if value in TARIFF_LABELS.values():
            names.append(value)
            assert ws.cell(row, 2).value == "Ссылки"
    assert names == [TARIFF_LABELS[tid] for tid in TARIFF_IDS]
    assert ws["C2"].value == tariffs["tariffs"]["starter"]["line_totals"]["crowd"]
    totals = [
        ws.cell(row, 3).value
        for row in range(1, ws.max_row + 1)
        if isinstance(ws.cell(row, 1).value, str)
        and str(ws.cell(row, 1).value).startswith("Итого бюджет")
    ]
    assert totals == [tariffs["tariffs"][tid]["total"] for tid in TARIFF_IDS]
    for row in ws.iter_rows():
        for item in row:
            assert item.data_type != "f"
            assert not (isinstance(item.value, str) and item.value.startswith("="))


def test_plan_column_order_is_tz_9_1(tmp_path: Path) -> None:
    wb, _analysis, _ = _build(tmp_path, 3)
    ws = wb[SHEET_PLAN]
    header_row = None
    for row in range(1, 20):
        if ws.cell(row, 1).value == "Тип ссылки":
            header_row = row
            break
    assert header_row is not None
    assert [ws.cell(header_row, c).value for c in range(1, 5)] == [
        "Тип ссылки",
        "Адрес страницы",
        "Анкор",
        "Количество",
    ]
    assert ws.cell(header_row + 1, 2).value == "https://client.com/"
    assert ws.cell(header_row + 1, 4).value == 20


def test_plan_qty_mismatch_raises(tmp_path: Path) -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    plan["first_month"]["standard"]["rows"][0]["quantity"] += 1
    with pytest.raises(ReportError, match="План"):
        build_workbook(analysis, tariffs, forecast, plan, tmp_path / "bad.xlsx")


def test_strategy_name_and_six_months(tmp_path: Path) -> None:
    wb, _analysis, _ = _build(tmp_path, 3)
    ws = wb[SHEET_STRATEGY]
    assert len(ws.title) <= MAX_SHEET_NAME
    assert ws.title == "Стратегия на 6 месяцев"
    months = [ws.cell(r, 1).value for r in range(5, ws.max_row + 1) if ws.cell(r, 1).value]
    assert months[:6] == [f"Месяц {i}" for i in range(1, 7)]
    assert "позиция" in (ws["C5"].value or "")


def test_strategy_url_fallback_query_is_labelled_as_formulated(tmp_path: Path) -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    page = plan["strategy"]["months"][0]["pages"][0]
    page["url"] = "https://client.com/catalog/steel-pipes"
    page["queries"] = [{"keyword": "steel pipes"}]
    path = tmp_path / "formulated-query.xlsx"
    build_workbook(analysis, tariffs, forecast, plan, path)
    ws = openpyxl.load_workbook(path)[SHEET_STRATEGY]
    text = ws["C5"].value or ""
    assert text == "формулировка по адресу страницы: steel pipes"
    assert "позиция" not in text


def test_strategy_real_keyword_without_metrics_is_not_url_derived(tmp_path: Path) -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    page = plan["strategy"]["months"][0]["pages"][0]
    page["url"] = "https://client.com/catalog/steel-pipes"
    page["queries"] = [{"keyword": "купить трубы"}]
    path = tmp_path / "real-keyword.xlsx"
    build_workbook(analysis, tariffs, forecast, plan, path)
    ws = openpyxl.load_workbook(path)[SHEET_STRATEGY]
    text = ws["C5"].value or ""
    assert text == "купить трубы (нет измеренной позиции и частотности)"
    assert "формулировка по адресу" not in text


def test_forecast_full_writes_monthly_numbers(tmp_path: Path) -> None:
    wb, _analysis, _ = _build(tmp_path, 3, forecast_mode="full")
    ws = wb[SHEET_FORECAST]
    text = " ".join(
        str(ws.cell(r, c).value)
        for r in range(1, min(ws.max_row, 20) + 1)
        for c in range(1, 6)
        if ws.cell(r, c).value is not None
    )
    assert "Исходный прогноз" in text
    assert ws["A3"].value == "0 (текущее)"
    assert ws["B3"].value == 200
    assert "только потенциал" not in text.lower()
    links = wb[SHEET_FORECAST_LINKS]
    found = []
    for row in range(1, links.max_row + 1):
        value = links.cell(row, 1).value
        if isinstance(value, str) and value.startswith("Прогноз с учётом тарифа"):
            found.append(value)
    assert len(found) == 4


# The disclaimer no longer promises that the forecast is "usually close to
# reality" under conditions the agency cannot verify, and no longer conditions
# the number on unrelated site work.
_AGENCY_FORECAST_DISCLAIMER = (
    "Это расчёт числа переходов из поисковых систем в месяц на основе исходных данных. "
    "Фактический трафик может отличаться; сценарии не являются обещанием результата. "
    "При выборе бюджета учитывайте ограничения данных и различия между сценариями."
)


def _sheet_text(ws) -> str:
    return " ".join(
        str(ws.cell(row, col).value)
        for row in range(1, ws.max_row + 1)
        for col in range(1, 6)
        if ws.cell(row, col).value is not None
    )


@pytest.mark.parametrize("forecast_mode", ["full", "potential_only"])
def test_forecast_sheets_keep_template_disclaimer(
    tmp_path: Path, forecast_mode: str
) -> None:
    wb, _analysis, _path = _build(tmp_path, 3, forecast_mode=forecast_mode)
    assert FORECAST_TEMPLATE_DISCLAIMER == _AGENCY_FORECAST_DISCLAIMER
    assert "гарант" not in FORECAST_TEMPLATE_DISCLAIMER.lower()
    assert "обычно близок" not in FORECAST_TEMPLATE_DISCLAIMER
    for forbidden in ("«", "»", "—", "–"):
        assert forbidden not in FORECAST_TEMPLATE_DISCLAIMER
    assert digit_runs(FORECAST_TEMPLATE_DISCLAIMER) == []
    for name in (SHEET_FORECAST, SHEET_FORECAST_LINKS):
        blob = _sheet_text(wb[name])
        assert _AGENCY_FORECAST_DISCLAIMER in blob


def test_forecast_potential_only_is_text_block(tmp_path: Path) -> None:
    wb, _analysis, _ = _build(tmp_path, 3, forecast_mode="potential_only")
    for name in (SHEET_FORECAST, SHEET_FORECAST_LINKS):
        ws = wb[name]
        joined = " ".join(
            str(ws.cell(r, c).value)
            for r in range(1, ws.max_row + 1)
            for c in range(1, 6)
            if ws.cell(r, c).value is not None
        )
        assert "не выводятся" in joined
        assert "доли сценариев" in joined
        assert "вероятн" not in joined
        assert "4,5" in joined
        assert f"{BASE_POTENTIAL_LABEL}: 4,5." in joined
        # potential_ratio is the month-0 ratio while the mode is gated on the
        # maximum over months and tariffs, so the sheet must not claim that this
        # number is the one that crossed the configured threshold.
        assert "настроенный порог" not in joined
        months = [
            ws.cell(r, 1).value
            for r in range(1, ws.max_row + 1)
            if ws.cell(r, 1).value == "0 (текущее)"
        ]
        assert months == []


def test_potential_only_text_defined_ratio_uses_russian_comma() -> None:
    forecast = {
        "potential_ratio": 4.5,
        "withheld_reason": "порог превышен",
        "current_organic_traffic": 200,
        "achievable_organic_traffic": 900,
    }
    text = _potential_only_text(forecast)
    assert "4,5" in text
    assert "втрое" not in text.lower()
    assert "настроенный порог" not in text


@pytest.mark.parametrize(
    "raw_ratio",
    ["nope", [1, 2], {"x": 1}, True, False, float("nan"), float("inf"), None],
)
def test_potential_only_text_malformed_ratio_is_unavailable_not_a_crash(
    raw_ratio: object,
) -> None:
    forecast = {
        "potential_ratio": raw_ratio,
        "withheld_reason": "причина",
        "current_organic_traffic": 200,
        "achievable_organic_traffic": 900,
    }
    text = _potential_only_text(forecast)
    assert "недоступно" in text
    assert "бесконечно" not in text
    assert "нулевого текущего трафика" not in text
    assert "Текущий трафик: 200 переходов из поиска в месяц." in text


def test_potential_only_text_zero_current_traffic_names_the_zero_baseline() -> None:
    forecast = {
        "potential_ratio": None,
        "withheld_reason": "причина",
        "current_organic_traffic": 0,
        "achievable_organic_traffic": 900,
    }
    text = _potential_only_text(forecast)
    assert "Относительный рост от нулевого текущего трафика не рассчитывается." in text
    # "бесконечно" asserted a magnitude a zero baseline cannot support.
    assert "бесконечно" not in text
    # The zero baseline is still stated as the measured figure it is.
    assert "Текущий трафик: 0 переходов из поиска в месяц." in text


@pytest.mark.parametrize("raw_ratio", [-3.5, -1.0, 0.0, 0.5, 1.0])
def test_potential_only_text_non_exceeding_ratio_claims_no_growth_multiple(
    raw_ratio: float,
) -> None:
    """A ratio at or below one must never be phrased as an excess over current traffic."""
    forecast = {
        "potential_ratio": raw_ratio,
        "withheld_reason": "причина",
        "current_organic_traffic": 200,
        "achievable_organic_traffic": 900,
    }
    text = _potential_only_text(forecast)
    assert "превышает" not in text.lower()
    assert "втрое" not in text.lower()
    assert "гарант" not in text.lower()
    assert f"{BASE_POTENTIAL_LABEL}:" in text


def test_potential_only_text_ratio_just_above_one_still_states_the_excess() -> None:
    forecast = {
        "potential_ratio": 1.5,
        "withheld_reason": "причина",
        "current_organic_traffic": 200,
        "achievable_organic_traffic": 900,
    }
    text = _potential_only_text(forecast)
    assert f"{BASE_POTENTIAL_LABEL}: 1,5." in text


def test_save_reload_openpyxl(tmp_path: Path) -> None:
    wb1, analysis, path = _build(tmp_path, 3)
    wb1.close()
    wb2 = openpyxl.load_workbook(path)
    assert SHEET_OFFER in wb2.sheetnames
    assert wb2[SHEET_OFFER]["F3"].value == analysis["averages"]["backlinks"]["value"]
    assert wb2[SHEET_OFFER]["B2"].value == "client.com"
    wb2.close()
    wb3 = openpyxl.load_workbook(path)
    assert wb3[SHEET_PLAN]["A1"].value == "Starter"


def test_warnings_sheet_has_explicit_empty_state(tmp_path: Path) -> None:
    wb, _analysis, _path = _build(tmp_path, 3)
    ws = wb[SHEET_WARNINGS]
    assert ws["A1"].value == "Предупреждения и ограничения"
    assert ws["A3"].value == "Код"
    assert ws["B3"].value == "Объект"
    assert ws["C3"].value == "Описание"
    assert ws["A4"].value == "Предупреждений нет"


def test_warnings_sheet_lists_complete_diagnostics(tmp_path: Path) -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    path = tmp_path / "warnings.xlsx"
    diagnostics = (
        {
            "code": "FORECAST_SCENARIO_ORDER_BROKEN",
            "subject": "standard",
            "message": "pessimistic >= realistic; first month: 12",
        },
        {
            "code": "TARIFF_MIX_DEVIATES",
            "message": "состав тарифа отклонился от целевых долей",
        },
    )
    build_workbook_with_diagnostics(
        analysis,
        tariffs,
        forecast,
        plan,
        path,
        diagnostics=diagnostics,
    )
    ws = openpyxl.load_workbook(path)[SHEET_WARNINGS]
    # Every diagnostic is listed, and the client sheet carries Russian
    # presentation text only. The English engineering message stays
    # in run.json and in the stage documents; here the code's canonical Russian
    # text is shown and the tariff identifier uses its client-facing label.
    assert [ws.cell(4, column).value for column in range(1, 4)] == [
        "FORECAST_SCENARIO_ORDER_BROKEN",
        "Standard",
        "Порядок прогнозных сценариев нарушен. Проверьте сценарии.",
    ]
    assert [ws.cell(5, column).value for column in range(1, 4)] == [
        "TARIFF_MIX_DEVIATES",
        None,
        "Состав тарифа отклонился от целевых долей. Проверьте распределение ссылок по типам.",
    ]


@pytest.mark.parametrize("n", [3, 4, 5, 6])
def test_sheet_names_within_excel_limit(tmp_path: Path, n: int) -> None:
    wb, _analysis, _ = _build(tmp_path, n)
    assert set(SHEET_NAMES) <= set(wb.sheetnames)
    for name in wb.sheetnames:
        assert len(name) <= MAX_SHEET_NAME


def test_currency_and_geo_from_settings_eur(tmp_path: Path) -> None:
    wb, _analysis, _ = _build(tmp_path, 3, currency="EUR")
    ws = wb[SHEET_OFFER]
    assert ws["J2"].value == "Цена в €"
    assert "Tier 2" in (ws["H38"].value or "")
    assert "€" in (ws["H38"].value or "")


def test_analysis_sheet_has_thirteen_metrics(tmp_path: Path) -> None:
    wb, analysis, _ = _build(tmp_path, 4)
    ws = wb[SHEET_ANALYSIS]
    labels = [ws.cell(2 + i, 1).value for i in range(13)]
    assert labels == [row[0] for row in ANALYSIS_METRIC_ROWS]
    assert ws["B1"].value == "client.com"
    assert ws["C1"].value == "c1.com"
    assert ws["F1"].value == "c4.com"
    # The primary summary pair carries the comparison the sheet stands behind;
    # the signed mean of a median-governed row moves into the reference pair.
    assert ws["G1"].value == "Ориентир по конкурентам"
    assert ws["H1"].value == "Разрыв к ориентиру"
    assert ws["I1"].value == "Среднее арифметическое (справочно)"
    assert ws["J1"].value == "Разрыв к среднему (справочно)"
    assert ws["G2"].value == 250  # median of the four peer observations
    assert ws["H2"].value == 150  # median minus the client's 100 links
    assert ws["I2"].value == analysis["averages"]["backlinks"]["value"]
    assert ws["J2"].value == analysis["gaps"]["backlinks"]["value"] == 50
    assert ws["B2"].value == 100
    # Backlinks are counted in whole links: the cell keeps the computed mean and
    # gap, the reader sees whole units.
    assert ws["G2"].number_format == "#,##0"
    assert ws["H2"].number_format == "#,##0"


def test_conclusions_have_four_blocks_and_no_guarantee(tmp_path: Path) -> None:
    wb, analysis, _ = _build(tmp_path, 3)
    ws = wb[SHEET_CONCLUSIONS]
    titles = [ws.cell(r, 1).value for r in range(1, 12)]
    assert "Резюме анализа" in titles
    assert "Варианты бюджета" in titles
    assert "Сравнение с конкурентами" in titles
    assert "Ограничения прогноза" in titles
    blob = " ".join(str(ws.cell(r, 2).value or "") for r in range(1, 12))
    low = blob.lower()
    assert "гарант" not in low
    # Tariff totals belong to the tariff tables; the budget block points there.
    assert "2000" not in blob
    assert "таблицах" in blob
    assert "client.com" in blob
    assert "на основании расчётов прогнозируем" in low
    _, tariffs, forecast, plan = make_contracts(3)
    named = collect_named_values(analysis, tariffs, forecast, plan)
    assert set(REQUIRED_IDENTIFIERS) <= set(named)
    assert named["budget_scale"] == "2000"
    assert named["domain"] == "client.com"
    assert named["budget_scale"] not in blob
    assert named["domain"] in blob


def test_analysis_keeps_metrics_and_dr_without_type_shares(tmp_path: Path) -> None:
    wb, _analysis, _ = _build(tmp_path, 3)
    ws = wb[SHEET_ANALYSIS]
    labels = [ws.cell(row, 1).value for row in range(1, 40)]
    assert labels[:14][1:] == [row[0] for row in ANALYSIS_METRIC_ROWS]
    assert "Распределение доноров по DR в собранной выборке" in labels
    assert "Доли типов (со спамом, витрина)" not in labels
    assert "Доли типов (без спама, сборка тарифа)" not in labels
    assert SHEET_TYPE_SHARES_SHOWCASE not in labels
    assert SHEET_TYPE_SHARES_TARIFF not in labels


def test_dr_attribution_is_visible_and_linked(tmp_path: Path) -> None:
    wb, _analysis, _ = _build(tmp_path, 3)
    offer = wb[SHEET_OFFER]
    analysis = wb[SHEET_ANALYSIS]

    assert offer["A13"].value == "Domain Rating by Ahrefs"
    assert offer["A13"].hyperlink.target == "https://ahrefs.com/"

    attribution_cells = [
        cell
        for row in analysis.iter_rows()
        for cell in row
        if cell.value == "Domain Rating by Ahrefs"
    ]
    assert len(attribution_cells) == 1
    assert attribution_cells[0].hyperlink.target == "https://ahrefs.com/"
    assert len(analysis._charts) == 1
    chart = analysis._charts[0]
    assert chart.type == "col"
    assert chart.grouping == "clustered"
    assert len(chart.series) == 4


def _offer_row(ws: Worksheet, label: str) -> int | None:
    for row in range(40, ws.max_row + 1):
        if ws.cell(row, 1).value == label:
            return row
    return None


def test_type_share_sheets_read_matching_basis(tmp_path: Path) -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    # 60 sampled donors, 52 of them without spam: the 8 others are the spam segment
    analysis["type_shares"]["with_spam"]["client"]["categories"]["crowd"] = {
        "count": 30,
        "share": 0.30,
    }
    analysis["type_shares"]["with_spam"]["client"]["spam"] = {"count": 8, "share": 0.1333}
    analysis["type_shares"]["without_spam"]["client"]["categories"]["crowd"] = {
        "count": 22,
        "share": 0.22,
    }
    path = tmp_path / "shares.xlsx"
    build_workbook(analysis, tariffs, forecast, plan, path)
    wb = openpyxl.load_workbook(path)
    assert SHEET_TYPE_SHARES_SHOWCASE in wb.sheetnames
    # The non-spam basis has no sheet of its own; it sits under the tariffs.
    assert SHEET_TYPE_SHARES_TARIFF not in wb.sheetnames
    assert len(SHEET_TYPE_SHARES_SHOWCASE) <= MAX_SHEET_NAME
    showcase = wb[SHEET_TYPE_SHARES_SHOWCASE]
    assert showcase["A1"].value == "Доли типов: спам отдельным сегментом, витрина анализа"
    assert showcase["A3"].value == "Спам"
    assert showcase["B3"].value == 8
    assert showcase["A4"].value == "Крауд"
    assert showcase["B4"].value == 22
    assert showcase["C4"].value == pytest.approx(22 / 60)
    offer = wb[SHEET_OFFER]
    heading = _offer_row(offer, "Основа состава тарифов: выборка доноров без спама")
    counts = _offer_row(offer, "Доноров по типам, шт.")
    shares = _offer_row(offer, "Доля типа в выборке без спама")
    assert heading is not None and counts is not None and shares is not None
    assert offer.cell(counts, 1).row > heading
    # The same client column holds the non-spam count and share of the same type.
    assert offer.cell(counts + 1, 1).value == "Крауд"
    assert offer.cell(counts + 1, 2).value == 22
    assert offer.cell(shares + 1, 1).value == "Крауд"
    assert offer.cell(shares + 1, 2).value == 0.22
    # the share over the whole sample is not the tariff basis share over the non-spam donors
    assert showcase["C4"].value != offer.cell(shares + 1, 2).value
    order = list(wb.sheetnames)
    assert order.index(SHEET_ANALYSIS) < order.index(SHEET_TYPE_SHARES_SHOWCASE)
    assert order.index(SHEET_TYPE_SHARES_SHOWCASE) < order.index(SHEET_FORECAST)


def test_dofollow_formatted_and_has_no_average(tmp_path: Path) -> None:
    wb, _analysis, _ = _build(tmp_path, 3)
    ws = wb[SHEET_OFFER]
    assert ws["A9"].value == "Доли обычных и помеченных ссылок"
    assert ws["B9"].value == "57,2%/42,8%"
    assert ws["F9"].value is None


def test_expected_json_n3_formula_map() -> None:
    """N=3 formula map from expected.json (template.* roles)."""
    payload = json.loads(EXPECTED_PATH.read_text(encoding="utf-8"))
    by_ref = {
        item["ref"]: item
        for item in payload["cells"]
        if item.get("sheet") == "Предложение по ссылкам"
        and str(item.get("role", "")).startswith("template.")
    }
    layout = offer_layout(3)
    for row in range(3, 9):
        ref = f"F{row}"
        assert by_ref[ref]["formula"] == layout.average_formula(row)
        assert by_ref[ref]["is_formula"] is True
    assert by_ref["J9"]["formula"] == "=SUM(J3:J8)"
    assert by_ref["J3"]["formula"] == "=I3*6"
    assert by_ref["J5"]["formula"] == "=I5*2.5"


def test_competitor_count_mismatch_raises(tmp_path: Path) -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    analysis["competitor_count"] = 5
    with pytest.raises(ReportError, match="competitor_count"):
        build_workbook(analysis, tariffs, forecast, plan, tmp_path / "x.xlsx")


def test_min_max_constants_match_customer_range() -> None:
    assert MIN_COMPETITORS == 3
    assert MAX_COMPETITORS == 6
    assert all(len(name) <= MAX_SHEET_NAME for name in SHEET_NAMES)


def test_incompatible_dr_buckets_leave_existing_destination(tmp_path: Path) -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    analysis["dr_distribution"]["competitors"][0]["buckets"] = [
        {"dr_min": 0, "dr_max": 10, "count": 1, "share": 1.0},
    ]
    dest = tmp_path / "kept.xlsx"
    dest.write_bytes(b"prior-bytes")
    with pytest.raises(ReportError):
        build_workbook(analysis, tariffs, forecast, plan, dest)
    assert dest.read_bytes() == b"prior-bytes"


def test_validation_failure_unlinks_temp_and_keeps_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    dest = tmp_path / "report.xlsx"
    dest.write_bytes(b"prior-bytes")

    def boom(_path: Path, _expected: object) -> None:
        raise ReportError("injected postcondition failure")

    monkeypatch.setattr("linkscope.reporting.workbook._validate_saved_workbook", boom)
    with pytest.raises(ReportError, match="injected postcondition failure"):
        build_workbook(analysis, tariffs, forecast, plan, dest)
    assert dest.read_bytes() == b"prior-bytes"
    leftover = [path for path in tmp_path.iterdir() if path.suffix == ".xlsx"]
    assert leftover == [dest]


def test_missing_dr_distribution_blocks_workbook(tmp_path: Path) -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    analysis.pop("dr_distribution")
    path = tmp_path / "no-dr.xlsx"
    path.write_bytes(b"prior")
    with pytest.raises(ReportError, match="dr_distribution"):
        build_workbook(analysis, tariffs, forecast, plan, path)
    assert path.read_bytes() == b"prior"
