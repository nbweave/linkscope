"""Prepared guidance has a truthful default without inventing peer provenance.

These offline cases exercise prompt shipping, closed evidence, actual launch
selection, response rendering and binding. They do not make arbitrary prose
truth a deterministic validation rule.
"""

from __future__ import annotations

import json
import re
from copy import deepcopy
from pathlib import Path
from statistics import median
from xml.etree import ElementTree

import pytest

import linkscope.narrative.protocol as protocol
from linkscope.launch.automatic_selection import select_peers
from linkscope.launch.runtime import pipeline_arguments
from linkscope.narrative.constants import SOURCE_SAMPLE_RULE
from linkscope.narrative.errors import StaleNarrativeError
from linkscope.narrative.evidence import build_evidence_packet, facts_by_id
from linkscope.narrative.io import SKILL_PROMPT_PATH, load_json, sha256_bytes, write_json_atomic
from linkscope.narrative.providers import FakeNarrativeProvider
from linkscope.narrative.validate import validate_narrative_response
from linkscope.pipeline.manifest import build_run_manifest
from linkscope.pipeline.settings import PipelineSettings
from tests.test_automatic_launch_selection import pool, resolved, selection
from tests.test_narrative_protocol import _Clock, _write_stages
from tests.test_narrative_validate import _identity
from tests.test_report import make_contracts


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _guidance(handoff: Path) -> str:
    root = ElementTree.parse(handoff / "prompt.xml").getroot()
    return _flat(" ".join(root.itertext()))


def _default_source(guidance: str) -> str:
    example = re.search(r'Default to neutral wording such as "([^"]+)"', guidance)
    assert example is not None, "The prepared prompt must give a safe source default"
    return example[1]


@pytest.fixture(params=["shipped", "fallback"])
def prepared(request, tmp_path: Path, monkeypatch):
    if request.param == "fallback":
        monkeypatch.setattr(protocol, "SKILL_PROMPT_PATH", tmp_path / "absent.xml")
    outdir = tmp_path / "out"
    handoff = outdir / ".narrative-handoff"
    _write_stages(outdir)
    protocol.prepare_handoff(
        outdir, handoff, run_id="source-guidance", provider="host",
        run_started_unix=1000.0, clock=_Clock(),
    )
    return outdir, handoff


def test_prepared_default_renders_and_finalizes_without_selection_provenance(prepared):
    outdir, handoff = prepared
    packet = load_json(handoff / "evidence.json")
    identity = load_json(handoff / "identity.json")
    before = deepcopy(packet)
    source = _default_source(_guidance(handoff))
    response = FakeNarrativeProvider().generate(packet, identity)
    response["blocks"]["resume"]["text"] = source + " " + response["blocks"]["resume"]["text"]
    response["blocks"]["gap"] = {"text": "{client_rd}", "fact_ids": ["client_rd"]}
    rendered = validate_narrative_response(response, packet, identity=identity)
    assert rendered["blocks"]["resume"].startswith(source)
    assert not any(word in source.lower() for word in ("бизнес", "рынк", "согласован", "передан"))
    assert set(packet) == {"schema_version", "run_id", "facts", "plan_identity"}
    assert len(facts_by_id(packet)) == 20
    assert packet == before
    assert set(response) == {"schema_version", "prompt_version", "run_id", "evidence_sha256", "blocks"}
    assert response["schema_version"] == response["prompt_version"] == packet["schema_version"] == "3.1.0"
    write_json_atomic(handoff / "response.json", response)
    protocol.validate_handoff(handoff, clock=_Clock(1001))
    finalized = load_json(protocol.finalize_handoff(outdir, handoff, clock=_Clock(1002)))
    assert finalized["blocks"]["resume"] == rendered["blocks"]["resume"]
    assert finalized["document_version"] == "2.0.0"
    assert load_json(handoff / "evidence.json") == before


def test_prepared_origin_and_fit_claims_are_conditional_on_supplied_context(prepared):
    _outdir, handoff = prepared
    guidance = _guidance(handoff)
    assert "The closed twenty-fact packet does not state selection origin" in guidance
    assert (
        "State supplied-at-intake origin or host selection from factual business and "
        "market evidence only when the actual context provided to the writer supports that claim"
    ) in guidance
    assert "otherwise keep the neutral wording" in guidance
    assert "Neither geography nor run-manifest competitor_selection=explicit" in guidance
    assert "automatic evidence-derived selection also reaches the pipeline as an explicit list" in guidance
    assert "Selection is not client approval" in guidance
    assert "a competitor sample supplied at intake or selected by the host" not in guidance


def test_automatic_evidence_selection_and_supplied_peers_both_have_explicit_manifests(prepared):
    outdir, handoff = prepared
    request = resolved()
    checkpoint = pool()
    chosen = select_peers(request, checkpoint, selection(checkpoint))
    assert chosen["selection_status"] == "evidence_derived"
    assert chosen["operator_confirmed"] is False
    supplied = {**request, "competitors": chosen["competitors"]}
    for context, peers in ((request, chosen["competitors"]), (supplied, supplied["competitors"])):
        argv = pipeline_arguments(context, outdir, peers, outdir / "pipeline")
        assert "--competitors=" + ",".join(peers) in argv
        manifest = build_run_manifest(
            domain=context["domain"], competitors=peers, source="ahrefs",
            settings=PipelineSettings(geo=context["geo"], vertical=context["vertical"]),
            page_checks=None, reference_mode=False, run_id="source-guidance",
        )
        assert manifest["input"]["competitor_selection"] == "explicit"
    packet = load_json(handoff / "evidence.json")
    assert "selection_status" not in packet and "competitor_selection" not in packet
    assert "explicit" not in _default_source(_guidance(handoff))


def test_primary_median_guidance_keeps_opposite_signed_reference_mean_citable(prepared):
    _outdir, handoff = prepared
    guidance = _guidance(handoff)
    assert "Prefer the client population clauses in gap" in guidance
    assert "refer to the analysis sheet for the primary median comparison" in guidance
    assert "Mean and gap facts remain citable for an explicitly labelled reference comparison" in guidance
    contracts = make_contracts(3)
    analysis = contracts[0]
    for peer, value in zip(analysis["competitors"], (10, 100, 100), strict=True):
        peer["metrics"]["referring_domains"] = {"available": True, "value": value}
    analysis["client"]["metrics"]["referring_domains"] = {"available": True, "value": 80}
    analysis["averages"]["referring_domains"] = {"available": True, "value": 70}
    analysis["gaps"]["referring_domains"] = {"available": True, "value": -10}
    before = deepcopy(contracts)
    packet = build_evidence_packet(*contracts, run_id="reference-guidance")
    facts = facts_by_id(packet)
    assert median((10, 100, 100)) - 80 > 0 > facts["donors_gap"]["value"]
    identity = _identity(packet)
    response = FakeNarrativeProvider().generate(packet, identity)
    response["blocks"]["gap"] = {
        "text": "{client_rd} {avg_rd} {donors_gap}",
        "fact_ids": ["client_rd", "avg_rd", "donors_gap"],
    }
    rendered = validate_narrative_response(response, packet, identity=identity)["blocks"]["gap"]
    assert facts["avg_rd"]["clause"] in rendered and facts["donors_gap"]["clause"] in rendered
    assert "справочно" in rendered and "медиан" not in rendered
    assert facts["avg_rd"]["provenance"] == "analysis.averages.referring_domains"
    assert facts["donors_gap"]["provenance"] == "analysis.gaps.referring_domains"
    assert contracts == before


def test_new_guidance_requires_fresh_identity_without_changing_evidence_or_schema(tmp_path, monkeypatch):
    old_rule = (
        "Explicitly describe data as saved source metrics for the client domain and "
        "a competitor sample supplied at intake or selected by the host from factual "
        "business and market evidence. Selection is not client approval. Explicitly "
        "describe tariffs and first-month allocations strictly as calculated "
        "parameters and cost options for comparison."
    )
    prompt = _flat(SKILL_PROMPT_PATH.read_text(encoding="utf-8"))
    assert SOURCE_SAMPLE_RULE in prompt
    legacy = tmp_path / "legacy-prompt.xml"
    legacy.write_text(prompt.replace(SOURCE_SAMPLE_RULE, old_rule), encoding="utf-8")
    monkeypatch.setattr(protocol, "SKILL_PROMPT_PATH", legacy)
    outdir, handoff = tmp_path / "out", tmp_path / "handoff"
    _write_stages(outdir)
    protocol.prepare_handoff(
        outdir, handoff, run_id="source-guidance", provider="host",
        run_started_unix=1000.0, clock=_Clock(),
    )
    before = {name: (handoff / name).read_bytes() for name in (
        "identity.json", "evidence.json", "response.schema.json", "prompt.xml",
    )}
    identity = json.loads(before["identity.json"])
    monkeypatch.setattr(protocol, "SKILL_PROMPT_PATH", SKILL_PROMPT_PATH)
    assert identity["prompt_sha256"] != sha256_bytes(protocol._prompt_bytes())
    with pytest.raises(StaleNarrativeError, match="prompt_sha256"):
        protocol.prepare_handoff(
            outdir, handoff, run_id="source-guidance", provider="host",
            run_started_unix=1000.0, clock=_Clock(1001),
        )
    assert all((handoff / name).read_bytes() == data for name, data in before.items())
