"""The prompt a host actually receives, and its agreement with the fallback.

prepare ships the skill reference whenever it exists and the fallback only
without it, so a rule added to one of them alone never reaches the host or
silently diverges from what the host reads.
"""

from __future__ import annotations

import json
import re

import pytest

import linkscope.narrative.protocol as protocol
from linkscope.narrative.constants import (
    ANCHOR_PLAN_RULE,
    BASE_POTENTIAL_RULE,
    CAVEAT_POSITION_RULE,
    COUNTED_DISPLAY_RULE,
    FALLBACK_PROMPT_XML,
    GAP_FACT_SELECTION_RULE,
    OFFER_LEAD_RULE,
    PLAN_URL_ROLE_RULE,
    SOURCE_SAMPLE_RULE,
    TARIFF_FACTS_RULE,
    TIMING_NOTE_RULE,
)
from linkscope.narrative.errors import StaleNarrativeError
from linkscope.narrative.evidence import build_evidence_packet
from linkscope.narrative.io import SKILL_PROMPT_PATH
from linkscope.narrative.protocol import _apply_code_owned_clauses, prepare_handoff
from linkscope.narrative.validate import validate_narrative_response
from tests.test_client_copy_defects_20260922 import _contracts, _identity
from tests.test_narrative_protocol import _Clock, _write_stages

SKILL_MD = SKILL_PROMPT_PATH.parents[1] / "SKILL.md"


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def test_prepare_ships_the_skill_reference_bytes() -> None:
    assert protocol._prompt_bytes() == SKILL_PROMPT_PATH.read_bytes()


def test_the_fallback_is_shipped_only_without_the_skill_reference(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(protocol, "SKILL_PROMPT_PATH", tmp_path / "absent.xml")
    assert protocol._prompt_bytes() == FALLBACK_PROMPT_XML.encode("utf-8")


@pytest.mark.parametrize("rule", [TARIFF_FACTS_RULE, OFFER_LEAD_RULE, CAVEAT_POSITION_RULE,
                                  ANCHOR_PLAN_RULE, GAP_FACT_SELECTION_RULE, PLAN_URL_ROLE_RULE,
                                  COUNTED_DISPLAY_RULE, BASE_POTENTIAL_RULE, SOURCE_SAMPLE_RULE,
                                  TIMING_NOTE_RULE])
def test_the_shipped_and_fallback_prompts_state_the_same_rule(rule: str) -> None:
    assert _flat(rule) in _flat(SKILL_PROMPT_PATH.read_text(encoding="utf-8"))
    assert _flat(rule) in _flat(FALLBACK_PROMPT_XML)


def test_the_tariff_rule_keeps_the_facts_citable_and_explains_why_to_skip_them() -> None:
    # The validator accepts these facts, so the prompt may advise against them but
    # must not present them as forbidden.
    assert "stay citable" in TARIFF_FACTS_RULE
    assert "only repeats it" in TARIFF_FACTS_RULE
    for text in (SKILL_PROMPT_PATH.read_text(encoding="utf-8"), FALLBACK_PROMPT_XML):
        assert not re.search(r"\bmay (not|never) cite\b|\bNo block may cite\b", text)


def test_a_changed_prompt_file_makes_the_prepared_handoff_stale(monkeypatch, tmp_path) -> None:
    prompt = tmp_path / "narrative-generate.xml"
    prompt.write_bytes(SKILL_PROMPT_PATH.read_bytes())
    monkeypatch.setattr(protocol, "SKILL_PROMPT_PATH", prompt)
    outdir, handoff = tmp_path / "out", tmp_path / "handoff"
    _write_stages(outdir)
    prepare_handoff(outdir, handoff, run_id="test", provider="host", run_started_unix=1000.0, clock=_Clock())
    shipped = (handoff / "prompt.xml").read_bytes()
    assert shipped == prompt.read_bytes()
    identity = json.loads((handoff / "identity.json").read_text(encoding="utf-8"))
    assert identity["prompt_sha256"] == protocol.sha256_bytes(shipped)
    prompt.write_bytes(shipped + b"\n<!-- edited -->\n")
    with pytest.raises(StaleNarrativeError, match="prompt_sha256"):
        prepare_handoff(outdir, handoff, run_id="test", provider="host", run_started_unix=1000.0, clock=_Clock())


def _response(identity, recommendations: dict) -> dict:
    return {
        "schema_version": identity["schema_version"],
        "prompt_version": identity["prompt_version"],
        "run_id": identity["run_id"],
        "evidence_sha256": identity["evidence_sha256"],
        "blocks": {
            "resume": {
                "text": "Сравнение описывает положение сайта внутри выбранной выборки конкурентов. "
                "{client_traffic} {avg_traffic}",
                "fact_ids": ["client_traffic", "avg_traffic"],
            },
            "budget": {"text": "{currency}", "fact_ids": ["currency"]},
            "gap": {"text": "{donors_gap} {traffic_gap}", "fact_ids": ["donors_gap", "traffic_gap"]},
            "risk": {"text": "{potential_ratio}", "fact_ids": ["potential_ratio"]},
            "recommendations": recommendations,
        },
    }


POINTER = 'на листе "Предложение по ссылкам"'


def test_following_the_tariff_rule_shows_the_tables_pointer_once() -> None:
    packet = build_evidence_packet(*_contracts(), run_id="prompt-sync")
    identity = _identity(packet)
    compliant = _response(identity, {
        "text": "Сравните состав размещений по тарифам и обсудите варианты с командой клиента.",
        "fact_ids": [],
    })
    blocks = _apply_code_owned_clauses(
        dict(validate_narrative_response(compliant, packet, identity=identity)["blocks"]), packet
    )
    assert " ".join(map(str, blocks.values())).count(POINTER) == 1
    # Citing a tariff fact stays valid, which is why the prompt only advises
    # against it: the pointer then appears a second time.
    cited = _response(identity, {
        "text": "Сравните состав размещений по тарифам. {budget_standard}",
        "fact_ids": ["budget_standard"],
    })
    blocks = _apply_code_owned_clauses(
        dict(validate_narrative_response(cited, packet, identity=identity)["blocks"]), packet
    )
    assert " ".join(map(str, blocks.values())).count(POINTER) == 2
