# -*- coding: utf-8 -*-
"""Client-copy defects reported on 2026-09-22: lead, amounts, counts, prose, growth.

One test per defect, on the shipped rendering paths: the deterministic blocks,
the offline narrative provider and the saved workbook.
"""

from __future__ import annotations

import re
import statistics
from pathlib import Path

import openpyxl
import pytest

from linkscope.analysis.metrics import competitor_median
from linkscope.modules.texts import (
    GAP_SIGN_SENTENCE,
    render_conclusion_blocks,
    render_offer_lead,
    whole_count_display,
)
from linkscope.narrative.constants import CODE_OWNED_GAP_SIGN
from linkscope.narrative.evidence import build_evidence_packet, facts_by_id
from linkscope.narrative.protocol import _apply_code_owned_clauses
from linkscope.narrative.providers import FakeNarrativeProvider
from linkscope.narrative.validate import validate_narrative_response
from linkscope.reporting.comparison import GROWTH_MEDIAN_NOTE
from linkscope.reporting.contracts import (
    ANALYSIS_METRIC_ROWS,
    SHEET_ANALYSIS,
    SHEET_CONCLUSIONS,
    SHEET_OFFER,
)
from linkscope.reporting.workbook import OFFER_NEXT_STEP, build_workbook_with_diagnostics
from tests.test_report import make_contracts

OLD_GAP_SIGN_SENTENCE = (
    "Положительная разница означает отставание по показателю, "
    "отрицательная - превышение среднего."
)
OLD_ANOMALOUS_CLAUSE = "Конкурентов с заметно отличающимися показателями"

CONCLUSION_ROWS = (3, 5, 7, 9, 11)


def _contracts(n: int = 3):
    return make_contracts(n)


def _workbook(tmp_path: Path, documents, *, narrative: bool) -> openpyxl.Workbook:
    blocks = None
    if narrative:
        packet = build_evidence_packet(*documents, run_id="defects")
        identity = _identity(packet)
        response = FakeNarrativeProvider().generate(packet, identity)
        validated = validate_narrative_response(response, packet, identity=identity)
        blocks = _apply_code_owned_clauses(dict(validated["blocks"]), packet)
    path = tmp_path / f"report-{'narrative' if narrative else 'fallback'}.xlsx"
    build_workbook_with_diagnostics(
        *documents, path, diagnostics=[], narrative_blocks=blocks
    )
    return openpyxl.load_workbook(path)


def _identity(packet) -> dict:
    from linkscope.narrative.constants import PROMPT_VERSION, RESPONSE_SCHEMA_VERSION
    from linkscope.narrative.io import canonical_json_bytes, sha256_bytes

    return {
        "run_id": packet["run_id"],
        "evidence_sha256": sha256_bytes(canonical_json_bytes(packet)),
        "prompt_sha256": "a" * 64,
        "schema_sha256": "b" * 64,
        "prompt_version": PROMPT_VERSION,
        "schema_version": RESPONSE_SCHEMA_VERSION,
        "provider": "fake",
        "model": "fake-v1",
        "started_unix": 1000.0,
        "deadline_unix": 1300.0,
        "duration_seconds": 300,
    }


def _conclusion_texts(wb: openpyxl.Workbook) -> list[str]:
    sheet = wb[SHEET_CONCLUSIONS]
    return [str(sheet.cell(row, 2).value or "") for row in CONCLUSION_ROWS]


def _metric_row(key: str) -> int:
    return 2 + next(
        index for index, (_l, name, _a) in enumerate(ANALYSIS_METRIC_ROWS) if name == key
    )


# --- D1: the offer lead is not the conclusions resume --------------------------


@pytest.mark.parametrize("narrative", [False, True])
def test_offer_lead_and_resume_do_not_duplicate_each_other(tmp_path, narrative):
    documents = _contracts()
    wb = _workbook(tmp_path, documents, narrative=narrative)
    lead = str(wb[SHEET_OFFER]["A17"].value)
    resume = str(wb[SHEET_CONCLUSIONS]["B3"].value)
    assert lead != resume
    assert lead not in resume and resume not in lead
    # The lead owns the donor headline, the resume owns the search traffic side.
    assert "доменов-доноров" in lead
    assert "доменов-доноров" not in resume
    assert "Переходов из поиска" in resume
    assert "Переходов из поиска" not in lead


@pytest.mark.parametrize("narrative", [False, True])
def test_the_offer_next_step_points_only_at_what_each_sheet_holds(tmp_path, narrative):
    """A18 used to send readers to the conclusions sheet for calculations it lacks."""
    wb = _workbook(tmp_path, _contracts(), narrative=narrative)
    text = str(wb[SHEET_OFFER]["A18"].value)
    assert text == OFFER_NEXT_STEP
    assert "расчёт" not in text.lower()
    assert re.findall(r'на листе "([^"]+)"', text) == [SHEET_CONCLUSIONS, SHEET_ANALYSIS]
    headings = [str(wb[SHEET_CONCLUSIONS].cell(row, 1).value or "") for row in CONCLUSION_ROWS]
    # Recommendations exist only with a narrative, so the sentence names the
    # conclusions sheet only for what it always holds.
    assert "Ограничения прогноза" in headings
    assert 'Выводы и ограничения прогноза - на листе' in text
    assert wb[SHEET_ANALYSIS]["A1"].value == "Показатель"


def test_offer_lead_separates_all_donors_from_the_non_spam_population():
    analysis, tariffs, forecast, plan = _contracts()
    analysis["client"]["metrics"]["referring_domains"] = {"available": True, "value": 332}
    analysis["client"]["metrics"]["referring_domains_non_spam"] = {
        "available": True,
        "value": 10,
    }
    lead = render_offer_lead(analysis, tariffs, forecast, plan, {})
    assert "доменов-доноров - 332" in lead
    assert "без спама по данным источника - 10" in lead
    assert "сильной стороной не является" not in lead
    assert "полной совокупности" in lead
    assert "выборке" in lead


# --- D2: no tariff amount in any conclusion block ------------------------------


@pytest.mark.parametrize("narrative", [False, True])
def test_conclusion_blocks_carry_no_tariff_amount(tmp_path, narrative):
    documents = _contracts()
    tariffs = documents[1]
    amounts = [str(tariffs["tariffs"][key]["total"]) for key in tariffs["tariffs"]]
    blob = " ".join(_conclusion_texts(_workbook(tmp_path, documents, narrative=narrative)))
    for amount in amounts:
        assert amount not in blob
    assert "таблицах" in blob


def test_a_block_citing_a_tariff_fact_renders_a_pointer_not_the_amount():
    documents = _contracts()
    packet = build_evidence_packet(*documents, run_id="defects")
    identity = _identity(packet)
    response = FakeNarrativeProvider().generate(packet, identity)
    response["blocks"]["budget"]["text"] = "{currency} {budget_scale} {links_scale}"
    response["blocks"]["budget"]["fact_ids"] = ["currency", "budget_scale", "links_scale"]
    rendered = validate_narrative_response(response, packet, identity=identity)["blocks"]
    assert str(documents[1]["tariffs"]["scale"]["total"]) not in rendered["budget"]
    assert "в таблицах тарифов" in rendered["budget"]
    assert 'Месячный бюджет по тарифу "Scale"' in rendered["budget"]


# --- D3: donor and link counts are whole for the reader ------------------------


@pytest.mark.parametrize(
    ("display", "expected"),
    [
        ("1014,17", "1014"),
        ("682,17", "682"),
        ("-13536,5", "-13537"),
        ("332", "332"),
        ("0", "0"),
        # A measured nonzero count must never read as zero.
        ("0,4", "0,4"),
        ("-0,2", "-0,2"),
        ("н/д", "н/д"),
        ("client.com", "client.com"),
    ],
)
def test_whole_count_display(display, expected):
    assert whole_count_display(display) == expected


def test_donor_mean_is_whole_for_the_reader_and_exact_in_the_contract(tmp_path):
    documents = _contracts()
    analysis = documents[0]
    analysis["averages"]["referring_domains"] = {
        "available": True,
        "value": 1014.166666666667,
    }
    wb = _workbook(tmp_path, documents, narrative=False)
    sheet = wb[SHEET_ANALYSIS]
    row = _metric_row("referring_domains")
    average = sheet.cell(row, 5 + len(analysis["competitors"]))
    assert average.value == pytest.approx(1014.166666666667)
    assert average.number_format == "#,##0"
    packet = build_evidence_packet(*documents, run_id="defects")
    fact = facts_by_id(packet)["avg_rd"]
    assert fact["display"] == "1014"
    assert fact["value"] == pytest.approx(1014.166666666667)
    assert "1014,17" not in fact["clause"]


def test_percentages_and_ratings_keep_their_precision(tmp_path):
    wb = _workbook(tmp_path, _contracts(), narrative=False)
    sheet = wb[SHEET_ANALYSIS]
    assert sheet.cell(_metric_row("dynamics_f"), 2).number_format == "0.00%"
    assert sheet.cell(_metric_row("url_rating"), 6).number_format == "#,##0.00"


# --- D4: no machine-like leftovers ---------------------------------------------


def test_gap_sign_sentence_has_one_owner_and_reads_naturally():
    assert CODE_OWNED_GAP_SIGN is GAP_SIGN_SENTENCE
    assert OLD_GAP_SIGN_SENTENCE not in GAP_SIGN_SENTENCE
    assert "сколько клиенту не хватает" in GAP_SIGN_SENTENCE


@pytest.mark.parametrize("narrative", [False, True])
def test_neither_machine_like_sentence_survives(tmp_path, narrative):
    documents = _contracts()
    documents[0]["competitors"][0]["anomalous"] = True
    blob = " ".join(_conclusion_texts(_workbook(tmp_path, documents, narrative=narrative)))
    assert OLD_GAP_SIGN_SENTENCE not in blob
    assert OLD_ANOMALOUS_CLAUSE not in blob


@pytest.mark.parametrize("narrative", [False, True])
def test_standout_competitors_are_named_with_their_consequence(tmp_path, narrative):
    documents = _contracts()
    documents[0]["competitors"][0]["anomalous"] = True
    documents[0]["competitors"][2]["anomalous"] = True
    blob = " ".join(_conclusion_texts(_workbook(tmp_path, documents, narrative=narrative)))
    assert "Заметно отличаются от остальных конкуренты" in blob
    assert documents[0]["competitors"][0]["domain"] in blob
    assert documents[0]["competitors"][2]["domain"] in blob
    assert "растягивают среднее по выборке" in blob


def test_deterministic_gap_block_reports_the_absence_of_standout_competitors():
    analysis, tariffs, forecast, plan = _contracts()
    gap = render_conclusion_blocks(analysis, tariffs, forecast, plan)["gap"]
    assert "Ни один конкурент выборки" in gap


# --- D5: median benchmark for the annual growth rows ---------------------------


def _growth_documents():
    documents = _contracts(6)
    analysis = documents[0]
    # One competitor collapsed over the year; the signed mean then describes nobody.
    analysis["competitors"][0]["metrics"]["links_growth_year"] = {
        "available": True,
        "value": -82997,
    }
    analysis["competitors"][0]["metrics"]["referring_domains_growth_year"] = {
        "available": True,
        "value": -4546,
    }
    # The share of that growth in the current donor count inherits the collapse.
    analysis["competitors"][0]["metrics"]["dynamics_f"] = {
        "available": True,
        "value": -1.120256283883686,
    }
    return documents


@pytest.mark.parametrize(
    "key", ["links_growth_year", "referring_domains_growth_year", "dynamics_f"]
)
def test_growth_rows_show_a_median_primary_benchmark(tmp_path, key):
    documents = _growth_documents()
    analysis = documents[0]
    sheet = _workbook(tmp_path, documents, narrative=False)[SHEET_ANALYSIS]
    row = _metric_row(key)
    n = len(analysis["competitors"])
    observations = [
        float(comp["metrics"][key]["value"]) for comp in analysis["competitors"]
    ]
    median = statistics.median(observations)
    assert competitor_median(observations) == median
    # The median is the pair the reader meets first.
    assert sheet.cell(1, 3 + n).value == "Ориентир по конкурентам"
    assert sheet.cell(1, 3 + n + 1).value == "Разрыв к ориентиру"
    assert sheet.cell(1, 3 + n + 2).value == "Среднее арифметическое (справочно)"
    assert sheet.cell(1, 3 + n + 3).value == "Разрыв к среднему (справочно)"
    assert sheet.cell(row, 3 + n).value == pytest.approx(median)
    client = float(analysis["client"]["metrics"][key]["value"])
    assert sheet.cell(row, 3 + n + 1).value == pytest.approx(median - client)
    # The signed arithmetic mean stays visible and unchanged, as reference data.
    assert sheet.cell(row, 3 + n + 2).value == pytest.approx(
        float(analysis["averages"][key]["value"])
    )
    assert sheet.cell(row, 3 + n + 3).value == pytest.approx(
        float(analysis["gaps"][key]["value"])
    )
    # Every original observation is preserved.
    for column, value in enumerate(observations, start=3):
        assert sheet.cell(row, column).value == pytest.approx(value)


def test_growth_median_choice_is_disclosed_on_the_sheet(tmp_path):
    sheet = _workbook(tmp_path, _growth_documents(), narrative=False)[SHEET_ANALYSIS]
    note_row = 2 + len(ANALYSIS_METRIC_ROWS)
    assert sheet.cell(note_row, 1).value == GROWTH_MEDIAN_NOTE
    # The note says which value is primary and which is reference.
    assert "Основное сравнение" in GROWTH_MEDIAN_NOTE
    assert "ориентир - медиана по конкурентам" in GROWTH_MEDIAN_NOTE
    assert "справочных столбцах" in GROWTH_MEDIAN_NOTE
    assert "по всем числовым строкам" in GROWTH_MEDIAN_NOTE
    assert "Доли обычных и помеченных ссылок" in GROWTH_MEDIAN_NOTE
    assert "расчёт тарифов и прогноза" in GROWTH_MEDIAN_NOTE


def test_the_share_row_keeps_percent_formatting_on_both_benchmarks(tmp_path):
    documents = _growth_documents()
    sheet = _workbook(tmp_path, documents, narrative=False)[SHEET_ANALYSIS]
    row = _metric_row("dynamics_f")
    n = len(documents[0]["competitors"])
    for column in (3 + n, 3 + n + 1, 3 + n + 2, 3 + n + 3):
        assert sheet.cell(row, column).number_format == "0.00%"
        assert isinstance(sheet.cell(row, column).value, (int, float))


def test_all_scalar_metrics_get_medians_and_keep_reference_means(tmp_path):
    documents = _growth_documents()
    analysis = documents[0]
    sheet = _workbook(tmp_path, documents, narrative=False)[SHEET_ANALYSIS]
    n = len(analysis["competitors"])
    for index, (_label, key, has_average) in enumerate(ANALYSIS_METRIC_ROWS, start=2):
        if not has_average:
            for column in range(3 + n, 7 + n):
                assert sheet.cell(index, column).value is None
            continue
        observations = [float(comp["metrics"][key]["value"]) for comp in analysis["competitors"]]
        assert sheet.cell(index, 3 + n).value == pytest.approx(statistics.median(observations))
        if analysis["averages"][key].get("available"):
            assert sheet.cell(index, 5 + n).value == pytest.approx(
                float(analysis["averages"][key]["value"])
            )
        if analysis["gaps"][key].get("available"):
            assert sheet.cell(index, 6 + n).value == pytest.approx(float(analysis["gaps"][key]["value"]))


def test_growth_aggregation_in_the_analysis_contract_is_unchanged():
    documents = _growth_documents()
    analysis = documents[0]
    # The stored aggregate stays the signed arithmetic mean of TZ; only
    # the client-facing benchmark became the median.
    for key in ("links_growth_year", "referring_domains_growth_year"):
        assert analysis["averages"][key]["value"] != statistics.median(
            float(comp["metrics"][key]["value"]) for comp in analysis["competitors"]
        )


# --- D2 host route: the advertised evidence is always groundable ---------------


def _author_response(packet, identity) -> dict:
    """What a host author does: cite exactly the facts each block is offered."""
    facts = facts_by_id(packet)
    blocks: dict[str, dict] = {}
    for name in ("resume", "budget", "gap", "risk", "recommendations"):
        offered = [
            fact_id
            for fact_id, fact in facts.items()
            if name in (fact.get("blocks") or [])
        ]
        placeholders = " ".join("{" + fact_id + "}" for fact_id in offered)
        if name in ("resume", "recommendations"):
            prose = (
                "Ниже приведены сохранённые показатели и их сопоставление."
                if name == "resume"
                else "Сверьте состав размещений с командой клиента перед запуском."
            )
            text = f"{prose} {placeholders}".strip()
        else:
            text = placeholders
        blocks[name] = {"text": text, "fact_ids": offered}
    return {
        "schema_version": identity["schema_version"],
        "prompt_version": identity["prompt_version"],
        "run_id": identity["run_id"],
        "evidence_sha256": identity["evidence_sha256"],
        "blocks": blocks,
    }


def test_host_response_grounded_in_the_advertised_evidence_validates(tmp_path):
    documents = _contracts()
    packet = build_evidence_packet(*documents, run_id="host-route")
    identity = _identity(packet)
    result = validate_narrative_response(
        _author_response(packet, identity), packet, identity=identity
    )
    blocks = _apply_code_owned_clauses(dict(result["blocks"]), packet)
    path = tmp_path / "host-report.xlsx"
    build_workbook_with_diagnostics(
        *documents, path, diagnostics=[], narrative_blocks=blocks
    )
    sheet = openpyxl.load_workbook(path)[SHEET_CONCLUSIONS]
    blob = " ".join(str(sheet.cell(row, 2).value or "") for row in CONCLUSION_ROWS)
    for key, block in documents[1]["tariffs"].items():
        assert str(block["total"]) not in blob, key


def test_every_advertised_fact_is_citable_in_the_blocks_it_names():
    packet = build_evidence_packet(*_contracts(), run_id="host-route")
    identity = _identity(packet)
    facts = facts_by_id(packet)
    for fact_id, fact in facts.items():
        assert fact["blocks"], fact_id
        for name in fact["blocks"]:
            response = _author_response(packet, identity)
            response["blocks"][name] = {
                "text": "{" + fact_id + "}",
                "fact_ids": [fact_id],
            }
            validate_narrative_response(response, packet, identity=identity)
