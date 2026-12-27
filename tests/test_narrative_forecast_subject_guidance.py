"""Ship forecast-subject guidance while preserving supported editorial actions.

Guidance assertions prove what the writer receives, not how a future model will
interpret it. Behavioral cases preserve valid site comparisons and separate
page monitoring without adding a deterministic arbitrary-prose truth checker.
"""

from __future__ import annotations

import re
from pathlib import Path
from xml.etree import ElementTree

import pytest

import linkscope.narrative.protocol as protocol
from linkscope.narrative.constants import FALLBACK_PROMPT_XML, PLAN_URL_ROLE_RULE
from linkscope.narrative.errors import StaleNarrativeError
from linkscope.narrative.evidence import facts_by_id
from linkscope.narrative.io import SKILL_PROMPT_PATH, load_json, sha256_bytes, write_json_atomic
from linkscope.narrative.validate import validate_narrative_response
from tests.test_narrative_protocol import _Clock, _write_stages


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


@pytest.fixture(params=["shipped", "fallback"])
def prepared(request, tmp_path: Path, monkeypatch):
    if request.param == "fallback":
        monkeypatch.setattr(protocol, "SKILL_PROMPT_PATH", tmp_path / "absent.xml")
    outdir = tmp_path / "out"
    handoff = outdir / ".narrative-handoff"
    _write_stages(outdir)
    protocol.prepare_handoff(
        outdir, handoff, run_id="forecast-subject", provider="host",
        run_started_unix=1000.0, clock=_Clock(),
    )
    return outdir, handoff


def test_prepared_forecast_subject_guidance_matches_fallback_and_human_checklist(prepared):
    _outdir, handoff = prepared
    shipped = (handoff / "prompt.xml").read_bytes()
    guidance = _flat(" ".join(ElementTree.fromstring(shipped).itertext()))
    assert PLAN_URL_ROLE_RULE in guidance
    assert PLAN_URL_ROLE_RULE in _flat(FALLBACK_PROMPT_XML)
    review = ElementTree.parse(SKILL_PROMPT_PATH.with_name("narrative-validate.xml"))
    scope = PLAN_URL_ROLE_RULE[PLAN_URL_ROLE_RULE.index("Link allocations"):]
    assert scope in _flat(review.findtext("editorial_evaluation"))
    assert "not additional deterministic rejection rules" in review.findtext("editorial_evaluation")
    identity = load_json(handoff / "identity.json")
    assert identity["prompt_sha256"] == sha256_bytes(shipped)


@pytest.mark.parametrize("monitor_pages", [False, True])
def test_site_forecast_comparison_and_separate_actual_page_monitoring_finalize(prepared, monitor_pages):
    outdir, handoff = prepared
    upstream = {name: (outdir / name).read_bytes() for name in (
        "analysis.json", "tariffs.json", "forecast.json", "plan.json", "run-start.json",
    )}
    packet = load_json(handoff / "evidence.json")
    evidence = (handoff / "evidence.json").read_bytes()
    identity = load_json(handoff / "identity.json")
    url = packet["plan_identity"]["first_month_page_urls"][0]
    recommendations = (
        "Сверяйте фактически размещённые ссылки с планом по целевым страницам. "
        "Сопоставляйте поисковый трафик сайта в целом с расчётным прогнозом "
        "за сопоставимый период. "
        f"Адрес {url} входит в план целевых страниц."
    )
    if monitor_pages:
        recommendations += " Фактический поисковый трафик этой целевой страницы отслеживайте отдельно."
    response = {
        "schema_version": identity["schema_version"],
        "prompt_version": identity["prompt_version"],
        "run_id": identity["run_id"],
        "evidence_sha256": identity["evidence_sha256"],
        "blocks": {
            "resume": {"text": "{domain} {client_traffic} {avg_traffic}",
                       "fact_ids": ["domain", "client_traffic", "avg_traffic"]},
            "budget": {"text": "{currency}", "fact_ids": ["currency"]},
            "gap": {"text": "{client_rd} {avg_rd} {donors_gap}",
                    "fact_ids": ["client_rd", "avg_rd", "donors_gap"]},
            "risk": {"text": "{potential_ratio}", "fact_ids": ["potential_ratio"]},
            "recommendations": {"text": recommendations, "fact_ids": []},
        },
    }
    rendered = validate_narrative_response(response, packet, identity=identity)
    assert rendered["blocks"]["recommendations"] == recommendations
    write_json_atomic(handoff / "response.json", response)
    protocol.validate_handoff(handoff, clock=_Clock(1001))
    document = load_json(protocol.finalize_handoff(outdir, handoff, clock=_Clock(1002)))
    assert document["blocks"]["recommendations"].startswith(recommendations)
    assert document["blocks"]["resume"] == rendered["blocks"]["resume"]
    assert document["document_version"] == "2.0.0"
    assert identity["prompt_version"] == identity["schema_version"] == packet["schema_version"] == "3.1.0"
    facts = facts_by_id(packet)
    assert len(facts) == 20
    assert facts["client_traffic"]["subject"] == facts["potential_ratio"]["subject"] == "client"
    assert facts["client_traffic"]["provenance"] == "analysis.client.metrics.url_traffic"
    assert facts["potential_ratio"]["provenance"] == "forecast.potential_ratio"
    for fact_id in ("avg_rd", "avg_rd_non_spam", "avg_traffic", "donors_gap", "traffic_gap"):
        assert "арифметическ" in facts[fact_id]["clause"]
        assert "справочно" in facts[fact_id]["clause"]
    assert (handoff / "evidence.json").read_bytes() == evidence
    assert all((outdir / name).read_bytes() == data for name, data in upstream.items())


def test_previous_prompt_cannot_reprepare_under_forecast_subject_guidance(tmp_path, monkeypatch):
    current = _flat(SKILL_PROMPT_PATH.read_text(encoding="utf-8"))
    old_rule, separator, _scope = PLAN_URL_ROLE_RULE.partition(" Link allocations")
    assert separator and PLAN_URL_ROLE_RULE in current
    legacy = tmp_path / "previous-prompt.xml"
    legacy.write_text(current.replace(PLAN_URL_ROLE_RULE, old_rule), encoding="utf-8")
    monkeypatch.setattr(protocol, "SKILL_PROMPT_PATH", legacy)
    outdir, handoff = tmp_path / "out", tmp_path / "handoff"
    _write_stages(outdir)
    protocol.prepare_handoff(
        outdir, handoff, run_id="forecast-subject", provider="host",
        run_started_unix=1000.0, clock=_Clock(),
    )
    before = {path: path.read_bytes() for path in handoff.iterdir() if path.is_file()}
    start = (outdir / "run-start.json").read_bytes()
    monkeypatch.setattr(protocol, "SKILL_PROMPT_PATH", SKILL_PROMPT_PATH)
    assert load_json(handoff / "identity.json")["prompt_sha256"] != sha256_bytes(protocol._prompt_bytes())
    with pytest.raises(StaleNarrativeError, match="prompt_sha256"):
        protocol.prepare_handoff(
            outdir, handoff, run_id="forecast-subject", provider="host",
            run_started_unix=1000.0, clock=_Clock(1001),
        )
    assert all(path.read_bytes() == data for path, data in before.items())
    assert (outdir / "run-start.json").read_bytes() == start
