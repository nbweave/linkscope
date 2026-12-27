# -*- coding: utf-8 -*-
"""Evidence packet fact ownership, availability, and plan identity."""

from __future__ import annotations

import json
from typing import Any

from jsonschema import Draft202012Validator

from linkscope.narrative.constants import EVIDENCE_SCHEMA_VERSION
from linkscope.narrative.evidence import FROZEN_FACTS, build_evidence_packet
from linkscope.narrative.io import EVIDENCE_SCHEMA_PATH
from tests.test_report import make_contracts


def _facts(packet: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["id"]: item for item in packet["facts"]}


def test_frozen_fact_ownership_and_blocks() -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    packet = build_evidence_packet(analysis, tariffs, forecast, plan, run_id="test")
    facts = _facts(packet)
    assert [item["id"] for item in packet["facts"]] == [spec.id for spec in FROZEN_FACTS]
    assert facts["avg_traffic"]["blocks"] == ["resume", "gap"]
    assert facts["avg_traffic"]["owning_stage"] == "analyze"
    assert facts["avg_traffic"]["subject"] == "competitors_average"
    assert facts["avg_traffic"]["unit"] == "url_traffic"
    assert facts["potential_ratio"]["blocks"] == ["risk"]
    assert facts["currency"]["blocks"] == ["budget"]
    assert facts["budget_scale"]["blocks"] == ["budget", "recommendations"]
    assert facts["links_scale"]["owning_stage"] == "plan"
    for spec in FROZEN_FACTS:
        fact = facts[spec.id]
        assert tuple(fact["blocks"]) == spec.blocks
        assert fact["owning_stage"] == spec.owning_stage
        assert fact["subject"] == spec.subject
        assert fact["unit"] == spec.unit
        assert fact["provenance"] == spec.provenance


def test_zero_numeric_is_zero_not_missing() -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    analysis["client"]["metrics"]["referring_domains"] = {"available": True, "value": 0}
    packet = build_evidence_packet(analysis, tariffs, forecast, plan, run_id="test")
    fact = _facts(packet)["client_rd"]
    assert fact["availability"] == "zero"
    assert fact["display"] == "0"
    assert fact["value"] == 0


def test_missing_metric_distinct_from_zero() -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    del analysis["client"]["metrics"]["referring_domains"]
    packet = build_evidence_packet(analysis, tariffs, forecast, plan, run_id="test")
    fact = _facts(packet)["client_rd"]
    assert fact["availability"] == "missing"
    assert fact["display"] == "н/д"
    assert fact["value"] is None
    assert fact["availability"] != "zero"


def test_unavailable_metric_distinct_from_zero() -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    analysis["client"]["metrics"]["url_traffic"] = {
        "available": False,
        "value": None,
        "absence_reason": "NOT_AVAILABLE",
    }
    packet = build_evidence_packet(analysis, tariffs, forecast, plan, run_id="test")
    fact = _facts(packet)["client_traffic"]
    assert fact["availability"] == "unavailable"
    assert fact["display"] == "н/д"
    assert fact["value"] is None


def test_anomalous_count_zero_is_measured_zero() -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    packet = build_evidence_packet(analysis, tariffs, forecast, plan, run_id="test")
    fact = _facts(packet)["anomalous_count"]
    assert fact["availability"] == "zero"
    # The clause names the competitors that stand out; with none, it says so.
    assert fact["display"] == ""
    assert "Ни один конкурент выборки" in fact["clause"]


def test_sample_and_exact_population_availability() -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    analysis["client"]["metrics"]["url_traffic"] = {
        "available": True,
        "value": 200,
        "basis": "sample",
    }
    analysis["client"]["metrics"]["referring_domains"] = {
        "available": True,
        "value": 50,
        "basis": "exact_population",
    }
    packet = build_evidence_packet(analysis, tariffs, forecast, plan, run_id="test")
    facts = _facts(packet)
    assert facts["client_traffic"]["availability"] == "sample"
    assert facts["client_rd"]["availability"] == "exact_population"


def test_exact_population_zero_stays_zero() -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    analysis["gaps"]["url_traffic"] = {
        "available": True,
        "value": 0,
        "basis": "exact_population",
    }
    packet = build_evidence_packet(analysis, tariffs, forecast, plan, run_id="test")
    fact = _facts(packet)["traffic_gap"]
    assert fact["availability"] == "zero"
    assert fact["display"] == "0"


def test_potential_ratio_zero_traffic_is_not_numeric_zero() -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    forecast["current_organic_traffic"] = 0.0
    forecast["potential_ratio"] = None
    packet = build_evidence_packet(analysis, tariffs, forecast, plan, run_id="test")
    fact = _facts(packet)["potential_ratio"]
    assert fact["display"] == "не рассчитывается от нулевого текущего значения"
    assert "0" not in fact["display"]
    assert fact["availability"] == "unavailable"
    assert fact["availability"] != "zero"


def test_potential_ratio_missing_is_not_zero() -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    forecast["potential_ratio"] = None
    packet = build_evidence_packet(analysis, tariffs, forecast, plan, run_id="test")
    fact = _facts(packet)["potential_ratio"]
    assert fact["display"] == "недоступно"
    assert fact["availability"] == "missing"


def test_plan_identity_urls_horizon_and_tariffs() -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    packet = build_evidence_packet(analysis, tariffs, forecast, plan, run_id="run-1")
    identity = packet["plan_identity"]
    assert identity["first_month_page_urls"] == ["https://client.com/"]
    assert identity["horizon"] == 12
    assert identity["tariff_ids"] == ["starter", "standard", "growth", "scale"]


def test_packet_excludes_credentials_headers_and_dumps() -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    analysis["headers"] = {"Authorization": "secret-token"}
    analysis["credentials"] = {"api_key": "secret-token"}
    tariffs["raw_dump"] = {"token": "secret-token"}
    packet = build_evidence_packet(analysis, tariffs, forecast, plan, run_id="test")
    blob = json.dumps(packet, ensure_ascii=False)
    assert "secret-token" not in blob
    assert "Authorization" not in blob
    assert "api_key" not in blob
    assert "raw_dump" not in blob
    assert "headers" not in blob


def test_packet_matches_evidence_schema() -> None:
    analysis, tariffs, forecast, plan = make_contracts(3)
    packet = build_evidence_packet(analysis, tariffs, forecast, plan, run_id="test")
    schema = json.loads(EVIDENCE_SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(packet)
    assert packet["schema_version"] == EVIDENCE_SCHEMA_VERSION
    assert packet["run_id"] == "test"
