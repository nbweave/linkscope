"""Independent regressions for NARRATIVE-GROUNDING-20261003 contract v1.

Written before implementation. Inputs are synthetic; no workbook, provider call,
or production client artifact is required. Source-error classes follow the
parent's explicit clarification: NarrativeValidationError, not ValueError.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from linkscope.narrative.constants import (
    EVIDENCE_SCHEMA_VERSION,
    FALLBACK_PROMPT_XML,
    NARRATIVE_DOCUMENT_VERSION,
    PROMPT_VERSION,
    RESPONSE_SCHEMA_VERSION,
)
from linkscope.narrative.errors import (
    NarrativeDeadlineExceeded,
    NarrativeProviderDisabled,
    NarrativeValidationError,
    StaleNarrativeError,
)
from linkscope.narrative.evidence import build_evidence_packet, facts_by_id
from linkscope.narrative.io import (
    EVIDENCE_SCHEMA_PATH,
    RESPONSE_SCHEMA_PATH,
    SKILL_PROMPT_PATH,
    canonical_json_bytes,
    sha256_bytes,
)
from linkscope.narrative.protocol import finalize_handoff, prepare_handoff, validate_handoff
from linkscope.narrative.providers import DisabledLiveProvider, FakeNarrativeProvider
from linkscope.narrative.validate import validate_narrative_response
from tests.test_report import make_contracts


NS_METRIC = "referring_domains_non_spam"
NS_FACTS = ("client_rd_non_spam", "avg_rd_non_spam")
DONOR_FACTS = ("client_rd", "avg_rd", *NS_FACTS)
OLD_FACTS = {
    "domain", "client_rd", "avg_rd", "donors_gap", "client_traffic", "avg_traffic",
    "traffic_gap", "potential_ratio", "anomalous_count", "currency",
    "budget_starter", "budget_standard", "budget_growth", "budget_scale",
    "links_starter", "links_standard", "links_growth", "links_scale",
}


def _contracts():
    contracts = make_contracts(3)
    analysis = contracts[0]
    analysis["client"]["metrics"][NS_METRIC] = {"available": True, "value": 23}
    # Deliberately unlike a recomputed average of the synthetic competitor rows.
    analysis["averages"][NS_METRIC] = {"available": True, "value": 17.25}
    return contracts


def _packet(contracts=None):
    return build_evidence_packet(*(contracts or _contracts()), run_id="ns-grounding")


def _identity(packet):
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


def _valid(packet=None):
    packet = packet if packet is not None else _packet()
    identity = _identity(packet)
    response = FakeNarrativeProvider().generate(packet, identity)
    validate_narrative_response(response, packet, identity=identity)
    return packet, identity, response


def _cell(analysis, fact_id):
    return analysis["client"]["metrics"] if fact_id == NS_FACTS[0] else analysis["averages"]


def _fact(packet, fact_id):
    facts = facts_by_id(packet)
    assert fact_id in facts, f"required evidence fact absent: {fact_id}"
    return facts[fact_id]


def _validate_changed_packet(packet):
    # Rebind the synthetic hash so packet-contract rejection, not hash drift,
    # must defeat forged permissions or malformed evidence.
    identity = _identity(packet)
    response = FakeNarrativeProvider().generate(_packet(), identity)
    return validate_narrative_response(response, packet, identity=identity)


def test_major_versions_and_closed_twenty_fact_schema():
    packet, _, response = _valid()
    assert (PROMPT_VERSION, RESPONSE_SCHEMA_VERSION, EVIDENCE_SCHEMA_VERSION) == (
        "3.1.0", "3.1.0", "3.1.0"
    )
    assert NARRATIVE_DOCUMENT_VERSION == "2.0.0"
    assert packet["schema_version"] == "3.1.0"
    assert len(packet["facts"]) == 20
    assert set(facts_by_id(packet)) == OLD_FACTS | set(NS_FACTS)
    for path, document in ((EVIDENCE_SCHEMA_PATH, packet), (RESPONSE_SCHEMA_PATH, response)):
        schema = json.loads(path.read_text(encoding="utf-8"))
        Draft202012Validator(schema).validate(document)
    assert '3.1.0' in SKILL_PROMPT_PATH.read_text(encoding="utf-8")
    assert '3.1.0' in FALLBACK_PROMPT_XML


@pytest.mark.parametrize("fact_id", NS_FACTS)
@pytest.mark.parametrize("value", [0, 23, 17.25])
@pytest.mark.parametrize("basis", [None, "exact_population"])
def test_ns_preserves_source_value_and_population_clause_including_zero(fact_id, value, basis):
    contracts = _contracts()
    metric = {"available": True, "value": value}
    if basis is not None:
        metric["basis"] = basis
    _cell(contracts[0], fact_id)[NS_METRIC] = metric
    before = copy.deepcopy(contracts)
    packet = _packet(contracts)
    fact = _fact(packet, fact_id)
    assert fact["value"] == value
    if value == 0:
        assert fact["availability"] == "zero"
    else:
        assert fact["availability"] in {"available", "exact_population"}
    assert fact["blocks"] == ["gap"]
    assert fact["owning_stage"] == "analyze"
    assert fact["unit"] == "referring_domains"
    subject = "client" if fact_id == NS_FACTS[0] else "competitors_average"
    source = "analysis.client.metrics" if fact_id == NS_FACTS[0] else "analysis.averages"
    assert fact["subject"] == subject
    assert fact["provenance"] == source + "." + NS_METRIC
    assert "неспам" in fact["clause"].lower() or "без спама" in fact["clause"].lower()
    assert "полной совокупности" in fact["clause"]
    assert fact["display"] in fact["clause"]
    assert "качеств" not in fact["clause"].lower()
    if basis is None:
        assert fact.get("basis") != "exact_population", "Do not invent an upstream basis field"
    assert contracts == before, "Evidence projection must not mutate numerical contracts"


@pytest.mark.parametrize("fact_id", NS_FACTS)
def test_ns_large_finite_integer_keeps_exact_value_display_and_clause(fact_id):
    contracts = _contracts()
    _valid(_packet(contracts))
    value = 10**400
    expected_display = "1" + "0" * 400
    _cell(contracts[0], fact_id)[NS_METRIC] = {"available": True, "value": value}
    packet, identity, response = _valid(_packet(contracts))
    fact = _fact(packet, fact_id)
    assert type(fact["value"]) is int
    assert fact["value"] == value
    assert fact["display"] == expected_display
    assert len(fact["display"]) == 401
    assert fact["clause"].count(expected_display) == 1
    assert "полной совокупности" in fact["clause"]
    response["blocks"]["gap"] = {"text": "{" + fact_id + "}", "fact_ids": [fact_id]}
    rendered = validate_narrative_response(response, packet, identity=identity)
    assert rendered["blocks"]["gap"] == fact["clause"]


@pytest.mark.parametrize("fact_id", NS_FACTS)
@pytest.mark.parametrize("absent_form", ["missing_key", "null_cell"])
def test_ns_missing_is_null_and_distinct_from_unavailable(fact_id, absent_form):
    contracts = _contracts()
    cell = _cell(contracts[0], fact_id)
    if absent_form == "missing_key":
        del cell[NS_METRIC]
    else:
        cell[NS_METRIC] = None
    missing = _fact(_packet(contracts), fact_id)
    assert missing["availability"] == "missing"
    assert missing["value"] is None
    assert missing["display"] == "н/д"
    cell[NS_METRIC] = {"available": False, "value": 999, "absence_reason": "NOT_AVAILABLE"}
    unavailable = _fact(_packet(contracts), fact_id)
    assert unavailable["availability"] == "unavailable"
    assert unavailable["value"] is None
    assert unavailable["display"] == "н/д"
    assert "999" not in unavailable["clause"]
    assert unavailable["clause"] != missing["clause"]
    assert "нет в исходных данных" in missing["clause"]
    assert "не рассчитывается" in unavailable["clause"] or "недоступ" in unavailable["clause"]


@pytest.mark.parametrize("fact_id", NS_FACTS)
@pytest.mark.parametrize("raw", [
    {"available": True, "value": 0, "basis": "sample"},
    {"available": True, "value": 19, "basis": "sample"},
    {"available": True, "value": True},
    {"available": True, "value": -1},
    {"available": True, "value": "19"},
    {"available": True, "value": float("inf")},
    {"available": True, "value": float("nan")},
    {"available": True, "value": []},
    {"available": True, "value": None},
    {"available": True},
    {"available": "true", "value": 19},
    {"available": 1, "value": 19},
    {"value": 19},
    {},
    19,
], ids=["sample_zero", "sample_positive", "boolean", "negative", "string", "infinity",
        "nan", "list", "null_value", "missing_value", "string_available", "integer_available",
        "missing_available", "empty_metric", "scalar"])
def test_invalid_ns_source_is_rejected_without_numeric_inference(fact_id, raw):
    contracts = _contracts()
    _valid(_packet(contracts))
    _cell(contracts[0], fact_id)[NS_METRIC] = raw
    with pytest.raises(NarrativeValidationError, match=r"(?i)(non.?spam|non_spam)"):
        _packet(contracts)


def test_ns_uses_canonical_average_and_does_not_read_sample_composition():
    contracts = _contracts()
    baseline = _packet(contracts)
    before = [_fact(baseline, name) for name in NS_FACTS]
    assert before[1]["value"] == 17.25
    analysis = contracts[0]
    analysis["type_shares"] = {"with_spam": {"client": {"spam": 0.99}}}
    analysis["client"]["donors"] = [{"is_spam": False}] * 100
    for competitor in analysis["competitors"]:
        competitor["metrics"][NS_METRIC] = {"available": True, "value": 9999}
    changed = _packet(contracts)
    assert [_fact(changed, name) for name in NS_FACTS] == before
    assert set(facts_by_id(changed)) == OLD_FACTS | set(NS_FACTS)
    analysis["averages"][NS_METRIC] = {"available": False, "value": None}
    unavailable = _fact(_packet(contracts), NS_FACTS[1])
    assert unavailable["availability"] == "unavailable"
    assert unavailable["value"] is None, "Never reconstruct an average from remaining competitors"
    del analysis["client"]["metrics"][NS_METRIC]
    missing = _fact(_packet(contracts), NS_FACTS[0])
    assert missing["availability"] == "missing"
    assert missing["value"] is None, "Sample donor flags must not fill a missing population metric"


def test_nonspam_projection_leaves_existing_facts_and_availability_unchanged():
    contracts = _contracts()
    contracts[0]["client"]["metrics"]["url_traffic"] = {
        "available": True, "value": 0, "basis": "sample"
    }
    first = facts_by_id(_packet(contracts))
    assert first["client_traffic"]["availability"] == "zero"
    contracts[0]["client"]["metrics"][NS_METRIC]["value"] = 1
    contracts[0]["averages"][NS_METRIC]["value"] = 2
    second = facts_by_id(_packet(contracts))
    assert {name: first[name] for name in OLD_FACTS} == {
        name: second[name] for name in OLD_FACTS
    }
    assert second["client_traffic"]["availability"] == "zero"
    assert set(second) == OLD_FACTS | set(NS_FACTS)


@pytest.mark.parametrize("fact_id", DONOR_FACTS)
@pytest.mark.parametrize("used", [False, True], ids=["listed_only", "used_placeholder"])
def test_all_donor_facts_are_gap_only_even_when_merely_listed(fact_id, used):
    packet, identity, response = _valid()
    _fact(packet, fact_id)
    response["blocks"]["resume"] = {
        "text": "{" + fact_id + "}" if used else "Сохраненные метрики требуют проверки.",
        "fact_ids": [fact_id],
    }
    with pytest.raises(NarrativeValidationError, match=r"(?i)(not allowed|forbidden|ownership|gap.only)"):
        validate_narrative_response(response, packet, identity=identity)


def test_all_four_donor_facts_still_render_in_gap():
    packet, identity, response = _valid()
    for name in DONOR_FACTS:
        _fact(packet, name)
    response["blocks"]["gap"] = {
        "text": " ".join("{" + name + "}" for name in DONOR_FACTS),
        "fact_ids": list(DONOR_FACTS),
    }
    rendered = validate_narrative_response(response, packet, identity=identity)
    assert rendered["blocks"]["gap"] == " ".join(
        facts_by_id(packet)[name]["clause"] for name in DONOR_FACTS
    )


@pytest.mark.parametrize("fact_id", DONOR_FACTS)
def test_forged_packet_resume_permission_cannot_override_canonical_ownership(fact_id):
    packet, _, _ = _valid()
    fact = _fact(packet, fact_id)
    fact["blocks"] = ["resume", "gap"]
    identity = _identity(packet)
    response = FakeNarrativeProvider().generate(packet, identity)
    response["blocks"]["resume"] = {"text": "{" + fact_id + "}", "fact_ids": [fact_id]}
    with pytest.raises(NarrativeValidationError, match=r"(?i)(evidence|packet|fact|ownership|allowed|blocks)"):
        validate_narrative_response(response, packet, identity=identity)


@pytest.mark.parametrize("mutation", ["eighteen_facts", "duplicate_fact", "extra_fact", "wrong_unit",
                                      "wrong_subject", "wrong_provenance", "legacy_packet_version"])
def test_invalid_packet_contract_rejected_before_prose_is_trusted(mutation):
    packet, _, _ = _valid()
    if mutation == "eighteen_facts":
        packet["facts"] = [fact for fact in packet["facts"] if fact["id"] not in NS_FACTS]
        assert len(packet["facts"]) == 18
    elif mutation == "duplicate_fact":
        original = _fact(packet, "budget_starter")
        packet["facts"] = [copy.deepcopy(original) if f["id"] == "budget_standard" else f for f in packet["facts"]]
    elif mutation == "extra_fact":
        added = copy.deepcopy(_fact(packet, "budget_starter"))
        added["id"] = "invented_quality_score"
        packet["facts"].append(added)
    elif mutation == "legacy_packet_version":
        packet["schema_version"] = "2.0.0"
    else:
        field, replacement = {
            "wrong_unit": ("unit", "money"),
            "wrong_subject": ("subject", "competitors_average"),
            "wrong_provenance": ("provenance", "analysis.type_shares.sample"),
        }[mutation]
        _fact(packet, "client_rd")[field] = replacement
    with pytest.raises(NarrativeValidationError, match=r"(?i)(evidence|packet|schema|fact|contract)"):
        _validate_changed_packet(packet)


@pytest.mark.parametrize("field", ["schema_version", "prompt_version"])
def test_old_response_and_prompt_versions_rejected_without_migration(field):
    packet, identity, response = _valid()
    response[field] = "2.1.0"
    with pytest.raises(NarrativeValidationError, match=r"(?i)(schema|version)"):
        validate_narrative_response(response, packet, identity=identity)


NEUTRAL = (
    "Проверьте качество площадок перед размещением.",
    "Количество доноров не доказывает качество ссылочного профиля.",
    "Само число доноров не является сильной стороной сайта.",
    "Большое число доноров само по себе не доказывает качество ссылочного профиля.",
    "В отчете описаны сохраненные метрики сайта и выборка конкурентов.",
)


@pytest.mark.parametrize("block", ["resume", "recommendations"])
@pytest.mark.parametrize("text", NEUTRAL, ids=[
    "review_guidance", "count_not_proof", "not_a_strength", "large_count_not_proof", "saved_metrics",
])
def test_safe_denials_and_neutral_review_guidance_stay_permitted(block, text):
    packet, identity, response = _valid()
    response["blocks"][block] = {"text": text, "fact_ids": []}
    result = validate_narrative_response(response, packet, identity=identity)
    assert result["blocks"][block] == text


@pytest.mark.parametrize("text,reason", [
    ("Получим 999 переходов. {client_traffic}", r"invented number|не из идентификатора"),
    ("Лидеры ниши представлены в сравнении. {client_traffic}", "leadership"),
    ("{client_traffic}{avg_traffic}", "separated by whitespace"),
])
def test_existing_validation_causes_are_not_masked_by_donor_ownership(text, reason):
    packet, identity, response = _valid()
    response["blocks"]["resume"] = {
        "text": text, "fact_ids": ["client_traffic", "avg_traffic"]
    }
    with pytest.raises(NarrativeValidationError, match=reason):
        validate_narrative_response(response, packet, identity=identity)


def _write_json(path: Path, document: Any) -> None:
    path.write_bytes(canonical_json_bytes(document))


def _prepared(tmp_path, *, legacy_clock=False):
    outdir = tmp_path / "out"
    outdir.mkdir()
    contracts = _contracts()
    for name, document in zip(("analysis", "tariffs", "forecast", "plan"), contracts):
        _write_json(outdir / (name + ".json"), document)
    if legacy_clock:
        from tests.test_narrative_protocol import _write_legacy_start
        _write_legacy_start(outdir)
    handoff = tmp_path / "handoff"
    prepare_handoff(outdir, handoff, run_id="ns-grounding", provider="host",
                    run_started_unix=1000.0, clock=lambda: 1000.0)
    packet = json.loads((handoff / "evidence.json").read_text(encoding="utf-8"))
    identity = json.loads((handoff / "identity.json").read_text(encoding="utf-8"))
    # Fake only supplies offline text; protocol identity remains the host identity.
    response = FakeNarrativeProvider().generate(packet, identity)
    validate_narrative_response(response, packet, identity=identity)
    _write_json(handoff / "response.json", response)
    validate_handoff(handoff, clock=lambda: 1001.0)
    return outdir, handoff


@pytest.mark.parametrize("consumer", ["prepare", "finalize"])
@pytest.mark.parametrize("fact_id", NS_FACTS)
def test_changed_nonspam_stage_evidence_makes_existing_handoff_stale(tmp_path, consumer, fact_id):
    outdir, handoff = _prepared(tmp_path)
    identity = (handoff / "identity.json").read_bytes()
    clock = (outdir / "run-start.json").read_bytes()
    unchanged = {name: (outdir / name).read_bytes() for name in ("tariffs.json", "forecast.json", "plan.json")}
    analysis_path = outdir / "analysis.json"
    analysis = json.loads(analysis_path.read_text(encoding="utf-8"))
    _cell(analysis, fact_id)[NS_METRIC]["value"] += 1
    _write_json(analysis_path, analysis)
    with pytest.raises(StaleNarrativeError, match="evidence"):
        if consumer == "prepare":
            prepare_handoff(outdir, handoff, run_id="ns-grounding", provider="host",
                            run_started_unix=1000.0, clock=lambda: 1002.0)
        else:
            finalize_handoff(outdir, handoff, clock=lambda: 1002.0)
    assert (handoff / "identity.json").read_bytes() == identity
    assert (outdir / "run-start.json").read_bytes() == clock
    assert all((outdir / name).read_bytes() == body for name, body in unchanged.items())
    assert not (outdir / "narrative.json").exists()


@pytest.mark.parametrize("consumer", ["validate", "finalize"])
@pytest.mark.parametrize("now", [1300.0, 1300.001])
def test_exact_or_late_expiry_never_publishes_or_refreshes_clock(tmp_path, consumer, now):
    outdir, handoff = _prepared(tmp_path, legacy_clock=True)
    clock = (outdir / "run-start.json").read_bytes()
    identity = (handoff / "identity.json").read_bytes()
    with pytest.raises(NarrativeDeadlineExceeded, match="deadline"):
        if consumer == "validate":
            validate_handoff(handoff, clock=lambda: now)
        else:
            finalize_handoff(outdir, handoff, clock=lambda: now)
    assert (outdir / "run-start.json").read_bytes() == clock
    assert (handoff / "identity.json").read_bytes() == identity
    assert not (outdir / "narrative.json").exists()


def test_last_in_budget_finalize_preserves_document_version_and_host_identity(tmp_path):
    outdir, handoff = _prepared(tmp_path)
    identity = (handoff / "identity.json").read_bytes()
    clock = (outdir / "run-start.json").read_bytes()
    path = finalize_handoff(outdir, handoff, clock=lambda: 1299.999)
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["document_version"] == "2.0.0"
    assert document["provider"] == "host"
    assert document["model"] == "host-agent"
    assert (handoff / "identity.json").read_bytes() == identity
    assert (outdir / "run-start.json").read_bytes() == clock
    assert not list(outdir.glob("*.xlsx"))


def test_live_provider_remains_disabled():
    packet, identity, _ = _valid()
    with pytest.raises(NarrativeProviderDisabled, match="offline mode"):
        DisabledLiveProvider().generate(packet, identity)
