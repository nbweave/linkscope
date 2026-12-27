# -*- coding: utf-8 -*-
"""TZ 10.2 identifier substitution. No LLM, leftover numbers raise."""

from __future__ import annotations

import pytest

from linkscope.modules.report import ReportError, build_conclusion_blocks
from linkscope.modules.texts import (
    BLOCK_KEYS,
    REQUIRED_IDENTIFIERS,
    TEMPLATES,
    TextRenderError,
    assert_numbers_from_identifiers,
    coerce_ratio,
    collect_named_values,
    digit_runs,
    render_conclusion_blocks,
    render_template,
)
from tests.test_report import make_contracts


def test_collects_required_identifiers() -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    named = collect_named_values(analysis, tariffs, forecast, plan)
    assert set(REQUIRED_IDENTIFIERS) <= set(named)
    assert named["domain"] == "client.com"
    assert named["client_rd"] == "50"
    assert named["avg_rd"] == "60"
    assert named["donors_gap"] == "20"
    assert named["client_traffic"] == "200"
    assert named["avg_traffic"] == "600"
    assert named["traffic_gap"] == "400"
    assert named["budget_starter"] == "500"
    assert named["budget_standard"] == "1000"
    assert named["budget_growth"] == "1500"
    assert named["budget_scale"] == "2000"
    assert named["links_scale"] == "274"
    assert named["potential_ratio"] == "1,4"
    assert named["anomalous_count"] == "0"
    assert named["currency"] == "$"


def test_templates_have_no_raw_digits() -> None:
    for key, template in TEMPLATES.items():
        assert key in BLOCK_KEYS
        bare = template
        for name in (*REQUIRED_IDENTIFIERS, "currency", "anomalous_count"):
            bare = bare.replace("{" + name + "}", "")
        assert digit_runs(bare) == [], key
        assert "гарант" not in template.lower()


def test_four_blocks_substitute_identifiers() -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    blocks = render_conclusion_blocks(analysis, tariffs, forecast, plan)
    assert set(blocks) == set(BLOCK_KEYS)
    named = collect_named_values(analysis, tariffs, forecast, plan)
    blob = " ".join(blocks.values())
    assert named["traffic_gap"] in blob
    assert named["donors_gap"] in blob
    # Tariff totals and link counts are shown only in the tariff tables.
    assert named["budget_scale"] not in blob
    assert named["links_scale"] not in blob
    assert named["potential_ratio"] in blob
    assert named["domain"] in blob
    assert "таблицах" in blob
    # Only the forecast block still forecasts; the other three describe the
    # supplied values instead of promising an outcome.
    assert blob.lower().count("на основании расчётов прогнозируем") == 1
    assert "на основании расчётов прогнозируем" in blocks["risk"].lower()
    assert "гарант" not in blob.lower()


def test_leftover_number_in_template_raises() -> None:
    values = {"traffic_gap": "400"}
    with pytest.raises(TextRenderError, match="идентификатор"):
        render_template("разрыв {traffic_gap} на 13 показателей", values)


def test_leftover_number_not_in_identifiers_raises() -> None:
    with pytest.raises(TextRenderError, match="не из идентификатора"):
        assert_numbers_from_identifiers("разрыв 13", {"traffic_gap": "400"})


def test_unknown_placeholder_raises() -> None:
    with pytest.raises(TextRenderError, match="нет идентификатора"):
        render_template("поле {missing_name}", {"traffic_gap": "1"})


def test_guarantee_stem_raises() -> None:
    values = {"traffic_gap": "400"}
    with pytest.raises(TextRenderError, match="гарантию"):
        render_template("на основании расчётов гарантируем {traffic_gap}", values)


def test_report_wrapper_keeps_four_keys() -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    blocks = build_conclusion_blocks(analysis, tariffs, forecast, {}, plan)
    assert set(blocks) == {"resume", "budget", "gap", "risk"}
    assert all(blocks[key] for key in blocks)


def test_report_wrapper_maps_text_error() -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    analysis["client"]["domain"] = "гарантия.example"
    with pytest.raises(ReportError, match="гарантию"):
        build_conclusion_blocks(analysis, tariffs, forecast, {}, plan)


def test_links_scale_falls_back_to_plan() -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    del tariffs["tariffs"]["scale"]["quantities"]
    named = collect_named_values(analysis, tariffs, forecast, plan)
    assert named["links_scale"] == "274"


def test_coerce_ratio_accepts_numeric_and_rejects_the_rest() -> None:
    assert coerce_ratio(1.4) == pytest.approx(1.4)
    assert coerce_ratio(2) == 2.0
    assert coerce_ratio("2.5") == pytest.approx(2.5)
    assert coerce_ratio(None) is None
    assert coerce_ratio(True) is None
    assert coerce_ratio(False) is None
    assert coerce_ratio("nope") is None
    assert coerce_ratio([1, 2]) is None
    assert coerce_ratio({"x": 1}) is None


@pytest.mark.parametrize(
    "raw_ratio",
    ["nope", [1, 2], {"x": 1}, True, False, float("nan"), float("inf"), None],
)
def test_collect_named_values_potential_ratio_undefined_for_malformed_input(
    raw_ratio: object,
) -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    forecast["potential_ratio"] = raw_ratio
    named = collect_named_values(analysis, tariffs, forecast, plan)
    assert named["potential_ratio"] == "недоступно"


def test_collect_named_values_zero_traffic_names_the_zero_baseline() -> None:
    """A measured zero keeps its own wording, distinct from missing data."""
    analysis, tariffs, forecast, plan = make_contracts(3)
    forecast["current_organic_traffic"] = 0.0
    forecast["potential_ratio"] = None
    named = collect_named_values(analysis, tariffs, forecast, plan)
    assert named["potential_ratio"] == "не рассчитывается от нулевого текущего значения"
    # "бесконечно" claimed a magnitude the zero baseline cannot support.
    assert "бесконечно" not in named["potential_ratio"]
    assert named["potential_ratio"] != "недоступно"


def test_collect_named_values_potential_ratio_defined_uses_russian_comma() -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    forecast["potential_ratio"] = 1.4
    named = collect_named_values(analysis, tariffs, forecast, plan)
    assert named["potential_ratio"] == "1,4"


def test_anomalous_count_from_competitor_flags() -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    assert "anomalous" not in analysis["competitors"][0]
    named = collect_named_values(analysis, tariffs, forecast, plan)
    assert named["anomalous_count"] == "0"
    analysis["competitors"][0]["anomalous"] = True
    analysis["competitors"][2]["anomalous"] = True
    named = collect_named_values(analysis, tariffs, forecast, plan)
    assert named["anomalous_count"] == "2"
    blocks = render_conclusion_blocks(analysis, tariffs, forecast, plan)
    # The block now names the competitors that stand out instead of counting them.
    assert "Заметно отличаются от остальных конкуренты" in blocks["gap"]
    for domain in (analysis["competitors"][0]["domain"], analysis["competitors"][2]["domain"]):
        assert domain in blocks["gap"]
    assert analysis["competitors"][1]["domain"] not in blocks["gap"]
