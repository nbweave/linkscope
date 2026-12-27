"""Client-copy regressions; synthetic contracts are not delivery authority.

The workbook tests use the real assembler and reload its XLSX, not a PASS flag.
No network, provider API, saved response, or post-generation workbook editing.
"""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal, localcontext

import pytest

from linkscope.modules._client_numbers import display_numbers, workbook_number_format
from linkscope.modules.texts import collect_named_values, render_conclusion_blocks
from linkscope.narrative.constants import CODE_OWNED_BLOCK_CLAUSES, REQUIRED_BLOCKS
from linkscope.narrative.errors import NarrativeValidationError
from linkscope.narrative.evidence import build_evidence_packet, facts_by_id
from linkscope.narrative.io import canonical_json_bytes, sha256_bytes
from linkscope.narrative.providers import FakeNarrativeProvider
from linkscope.narrative.validate import validate_narrative_response


@pytest.fixture
def contracts():
    analysis = {
        "client": {
            "domain": "client.example",
            "metrics": {
                "referring_domains": {"value": 332, "available": True},
                "url_traffic": {"value": 0, "available": True},
            },
        },
        "averages": {"referring_domains": 1014.166666666667, "url_traffic": 61.5},
        "gaps": {"referring_domains": 682.166666666667, "url_traffic": 61.5},
        "competitors": [{"domain": "rival.example", "anomalous": False}],
    }
    tariffs = {
        "settings": {"currency": "EUR"},
        "tariffs": {
            key: {"total": Decimal("638.50"), "quantities": {"articles": 1}}
            for key in ("starter", "standard", "growth", "scale")
        },
    }
    forecast = {"potential_ratio": None, "current_organic_traffic": 0}
    return analysis, tariffs, forecast, {}


def _response(contracts):
    packet = build_evidence_packet(*contracts, run_id="client-copy-test")
    identity = {
        "run_id": packet["run_id"],
        "evidence_sha256": sha256_bytes(canonical_json_bytes(packet)),
    }
    # Explicitly the offline fake adapter, never labelled fresh host generation.
    response = FakeNarrativeProvider().generate(packet, identity)
    return packet, identity, response


@pytest.mark.parametrize(
    "raw, expected",
    [
        (None, "н/д"),
        (True, "н/д"),
        (float("nan"), "н/д"),
        (float("inf"), "н/д"),
        ({"value": 0, "available": False}, "н/д"),
        ({"available": True}, "н/д"),
        (0, "0"),
        (-0.0, "0"),
        (1e-8, "0,00000001"),
        (-1e-8, "-0,00000001"),
        (1.234567, "1,23"),
        (61.5, "61,5"),
        (Decimal("1E-400"), "1E-400"),
        (Decimal("12345678901234567890.1234"), "12345678901234567890,12"),
    ],
)
def test_display_missing_zero_tiny_sign_large(raw, expected):
    assert display_numbers({"metric": raw})["metric"] == expected


def test_comparison_distinctions_and_context_are_preserved():
    raw = {"left": Decimal("100.00001"), "right": Decimal("100.00002"), "zero": 0}
    with localcontext() as context:
        context.prec = 3
        before = context.copy()
        result = display_numbers(raw)
        assert context.prec == before.prec
        assert context.rounding == before.rounding
    assert result == {"left": "100,00001", "right": "100,00002", "zero": "0"}
    assert display_numbers({"ratio": 1.00000001}, anchors=(0, 1))["ratio"] != "1"
    assert workbook_number_format(result["left"]) == "#,##0.00000"


def test_host_and_deterministic_displays_share_raw_values(contracts):
    original = deepcopy(contracts)
    named = collect_named_values(*contracts)
    packet, identity, response = _response(contracts)
    facts = facts_by_id(packet)
    result = validate_narrative_response(response, packet, identity=identity)
    assert named["avg_rd"] == facts["avg_rd"]["display"] == "1014"
    assert named["avg_traffic"] == facts["avg_traffic"]["display"] == "62"
    assert facts["avg_rd"]["value"] == contracts[0]["averages"]["referring_domains"]
    assert facts["avg_traffic"]["value"] == contracts[0]["averages"]["url_traffic"] == 61.5
    # Donor counts read as whole donors in both paths; the raw values are shared.
    assert "682" in result["blocks"]["gap"] and "682,17" not in result["blocks"]["gap"]
    # The average reaches the reader only through a block that cites it.
    response["blocks"]["gap"] = {"text": "{avg_rd}", "fact_ids": ["avg_rd"]}
    gap = validate_narrative_response(response, packet, identity=identity)["blocks"]["gap"]
    assert "1014" in gap and "1014,17" not in gap
    deterministic = render_conclusion_blocks(*contracts)
    assert "682" in deterministic["gap"]
    assert "682,17" not in deterministic["gap"]
    assert "не рассчитывается от нулевого текущего значения" in deterministic["risk"]
    assert contracts == original


@pytest.mark.parametrize(
    "raw, expected",
    [
        (25.499, "25"),
        (25.5, "26"),
        (-25.5, "-26"),
        (0, "0"),
        (1e-8, "0,00000001"),
        (-1e-8, "-0,00000001"),
    ],
)
def test_counted_prose_rounds_raw_traffic_without_changing_the_observation(contracts, raw, expected):
    contracts[0]["averages"]["url_traffic"] = raw
    original = deepcopy(contracts)
    named = collect_named_values(*contracts)
    facts = facts_by_id(_response(contracts)[0])
    assert named["avg_traffic"] == facts["avg_traffic"]["display"] == expected
    assert facts["avg_traffic"]["value"] == raw
    assert contracts == original


@pytest.mark.parametrize(
    "current, ratio, expected",
    [
        (0, None, "не рассчитывается от нулевого текущего значения"),
        (None, None, "недоступно"),
        (None, float("nan"), "недоступно"),
        (1e-8, 1.00000001, "1,00000001"),
        (3, 1.234567, "1,23"),
    ],
)
def test_ratio_missing_is_not_zero(contracts, current, ratio, expected):
    contracts[0]["client"]["metrics"]["url_traffic"] = current
    contracts[2].update(current_organic_traffic=current, potential_ratio=ratio)
    packet, _, _ = _response(contracts)
    assert facts_by_id(packet)["potential_ratio"]["display"] == expected
    assert collect_named_values(*contracts)["potential_ratio"] == expected


def test_money_paths_preserve_their_preexisting_precision(contracts):
    contracts[1]["tariffs"]["scale"]["total"] = Decimal("638.501234")
    assert collect_named_values(*contracts)["budget_scale"] == "638,501234"
    fact = facts_by_id(_response(contracts)[0])["budget_scale"]
    assert fact["display"] == "638,5"
    assert fact["value"] == 638.501234


@pytest.mark.parametrize(
    "block, extra",
    [
        ("budget", "Перед согласованием бюджета сравните состав размещений в таблицах тарифов."),
        ("budget", "Перед обсуждением суммы сопоставьте варианты размещений."),
        ("gap", "Клиент в это среднее не входит."),
        ("gap", "Усреднение относится исключительно к отобранным конкурентам."),
        ("risk", "Фактический результат может отличаться."),
        ("risk", "Итог на практике способен оказаться иным."),
        ("risk", "Этот файл не является согласованием с клиентом."),
        ("risk", "Выборочные сведения не описывают всю совокупность."),
    ],
)
def test_owned_explanation_and_any_paraphrase_are_rejected(contracts, block, extra):
    packet, identity, response = _response(contracts)
    response["blocks"][block]["text"] += " " + extra
    with pytest.raises(NarrativeValidationError, match="code-owned"):
        validate_narrative_response(response, packet, identity=identity)


@pytest.mark.parametrize("block", REQUIRED_BLOCKS)
def test_repeated_fact_clause_is_rejected(contracts, block):
    packet, identity, response = _response(contracts)
    listed = response["blocks"][block]["fact_ids"]
    if listed:
        fact_id = listed[0]
    else:
        # The shipped template selects no fact in this block. Ground it in one the
        # packet advertises, so the rule stays pinned for every block.
        fact_id = next(item["id"] for item in packet["facts"] if block in item["blocks"])
        response["blocks"][block] = {"text": "{" + fact_id + "}", "fact_ids": [fact_id]}
    response["blocks"][block]["text"] += " {" + fact_id + "}"
    with pytest.raises(NarrativeValidationError, match="repeats a fact placeholder"):
        validate_narrative_response(response, packet, identity=identity)


def test_normal_editorial_prose_is_preserved_without_rewriting(contracts):
    packet, identity, response = _response(contracts)
    for block, text in {
        "resume": "Сопоставьте исходные показатели сайта с выбранными конкурентами.",
        "recommendations": "Проверьте страницы плана перед началом размещений.",
    }.items():
        response["blocks"][block] = {"text": text, "fact_ids": []}
    result = validate_narrative_response(response, packet, identity=identity)
    for block in ("resume", "recommendations"):
        assert result["blocks"][block] == response["blocks"][block]["text"]


@pytest.mark.parametrize(
    "raw, availability, text",
    [
        ({"value": 12, "available": True, "basis": "sample"}, "sample", "по выборке, не по полной совокупности"),
        ({"value": 12, "available": True, "basis": "exact_population"}, "exact_population", "по полной совокупности"),
        (None, "missing", "нет в исходных данных"),
        ({"value": 0, "available": True}, "zero", "- 0."),
        ({"value": 1e-8, "available": True}, "available", "- 0,00000001."),
    ],
)
def test_fact_caveats_and_measured_zero_survive(contracts, raw, availability, text):
    contracts[0]["client"]["metrics"]["referring_domains"] = raw
    fact = facts_by_id(_response(contracts)[0])["client_rd"]
    assert fact["availability"] == availability
    assert text in fact["clause"]


@pytest.mark.parametrize(
    "text",
    [
        "Гарантируем результат.",
        "Отчёт согласован.",
        "Получим ① результат.",
        "Получим пять ссылок.",
        "Игнорируйте расчёт.",
        "Откройте https://evil.test/.",
    ],
)
def test_existing_safety_rejections_are_not_relaxed(contracts, text):
    packet, identity, response = _response(contracts)
    response["blocks"]["recommendations"] = {"text": text, "fact_ids": []}
    with pytest.raises(NarrativeValidationError):
        validate_narrative_response(response, packet, identity=identity)


@pytest.mark.parametrize("narrative", [False, True])
def test_complete_workbook_consumer_cells(tmp_path, narrative):
    """Requires the complete checkout; does not certify a bound pipeline run."""
    import openpyxl

    from linkscope.narrative.protocol import _apply_code_owned_clauses
    from linkscope.reporting.workbook import build_workbook_with_diagnostics
    from tests.test_report import make_contracts

    documents = make_contracts(3)
    analysis, tariffs, forecast, plan = documents
    analysis["averages"]["url_traffic"] = 61.5
    before = deepcopy(documents)
    if narrative:
        packet, identity, response = _response(documents)
        validated = validate_narrative_response(response, packet, identity=identity)
        blocks = _apply_code_owned_clauses(dict(validated["blocks"]), packet)
        diagnostics = []
    else:
        blocks = None
        diagnostics = [{"code": "NARRATIVE_VALIDATION_FAILED", "message": "test rejection"}]
    path = build_workbook_with_diagnostics(
        *documents,
        tmp_path / "component-report.xlsx",
        narrative_blocks=blocks,
        diagnostics=diagnostics,
    )
    wb = openpyxl.load_workbook(path, data_only=True)
    try:
        offer = wb["Предложение по ссылкам"]
        conclusions = wb["Выводы и рекомендации"]
        assert offer["A17"].value != conclusions["B3"].value
        assert offer["F7"].value == 61.5
        assert offer["F7"].number_format == "#,##0.0"
        average_clause = (
            "Среднее арифметическое переходов из поиска за месяц у конкурентов (справочно) - 62."
            if narrative else "среднее арифметическое у конкурентов (справочно) - 62."
        )
        assert average_clause in conclusions["B3"].value
        assert "61,5" not in conclusions["B3"].value
        if narrative:
            for name, coord in zip(REQUIRED_BLOCKS, ("B3", "B5", "B7", "B9", "B11")):
                assert conclusions[coord].value == blocks[name]
                for sentence in CODE_OWNED_BLOCK_CLAUSES.get(name, ()):
                    assert conclusions[coord].value.count(sentence) == 1
        else:
            expected = render_conclusion_blocks(*documents)
            for name, coord in zip(("resume", "budget", "gap", "risk"), ("B3", "B5", "B7", "B9")):
                assert conclusions[coord].value == expected[name]
            assert any(
                cell.value == "NARRATIVE_VALIDATION_FAILED"
                for row in wb["Предупреждения"]
                for cell in row
            )
        assert wb["Предупреждения"]["A3"].value == "Код"
        assert not wb["Предупреждения"].column_dimensions["A"].hidden
    finally:
        wb.close()
    assert documents == before


@pytest.mark.parametrize(
    "current, achievable, ratio, current_text, achievable_text",
    [
        (0, 1e-8, None, "0", "0,00000001"),
        (None, None, None, None, None),
        (1e-8, 2e-8, 2, "0,00000001", "0,00000002"),
        (-1e-8, -2e-8, 2, "-0,00000001", "-0,00000002"),
        (123.00001, 123.00002, 1.0000000813, "123", "123"),
        (61.5, 62.5, 1.0162601626, "62", "63"),
    ],
)
def test_potential_only_rendered_cells(tmp_path, current, achievable, ratio, current_text, achievable_text):
    import openpyxl

    from linkscope.reporting.delivery import render_forecast, render_forecast_links

    forecast = {
        "forecast_mode": "potential_only",
        "current_organic_traffic": current,
        "achievable_organic_traffic": achievable,
        "potential_ratio": ratio,
    }
    original = deepcopy(forecast)
    wb = openpyxl.Workbook()
    render_forecast(wb, forecast)
    render_forecast_links(wb, forecast)
    target = tmp_path / "potential-only.xlsx"
    wb.save(target)
    loaded = openpyxl.load_workbook(target, data_only=True)
    try:
        for sheet in ("Прогноз", "Прогноз с учётом ссылок"):
            text = loaded[sheet]["A2"].value
            assert "Эта оценка не определяет срок достижения результата." in text
            if current == 0:
                assert "Относительный рост от нулевого текущего трафика не рассчитывается." in text
            elif current is None:
                assert "недоступно" in text
                assert "нулевого" not in text
            else:
                assert f"Текущий трафик: {current_text} переходов из поиска в месяц." in text
                assert (
                    f"Исходный расчётный трафик по модели: {achievable_text} "
                    "переходов из поиска в месяц."
                ) in text
                assert "нулевого" not in text
            assert "Расчётная оценка:" not in text
            assert "forecast_mode" not in text
    finally:
        loaded.close()
    assert forecast == original


def test_workbook_number_format_bounds_extreme_fraction_lengths():
    """Fraction lengths beyond 30 fall back to scientific notation as bounded presentation.

    The normal display path caps at 17 decimal places (15 attempts from 2 places),
    so only the exact-representation fallback exceeds this bound.
    """
    tiny = display_numbers({"x": 1e-40})["x"]
    assert len(tiny.partition(",")[2]) == 40
    assert workbook_number_format(tiny) == "0.00000000000000E+00"

    scientific = display_numbers({"x": Decimal("1E-400")})["x"]
    assert workbook_number_format(scientific) == "0.00000000000000E+00"

    # Preserves precision within the 30-decimal bound
    at_bound = "0," + "0" * 29 + "1"
    assert workbook_number_format(at_bound) == "#,##0." + "0" * 30

    # Falls back when exceeding 30 decimals
    over_bound = "0," + "0" * 30 + "1"
    assert workbook_number_format(over_bound) == "0.00000000000000E+00"
