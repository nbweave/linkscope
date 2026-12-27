# -*- coding: utf-8 -*-
"""Anchor freshness through the private handoff identity, independent of evidence facts.

identity.json carries plan_anchor_sha256, a digest of every allocated first-month
row (tariff, page, anchor text, class, link type, quantity) in canonical order.
prepare compares it, so a changed allocation stales the handoff; finalize
recomputes it from the stage files and appends a code-owned sentence on the
allocated anchors to recommendations. The current evidence packet uses schema 3.0.0
and twenty facts. The stated trade-off: an anchor-only change leaves the
evidence hash as it was, so a response copied verbatim into a handoff freshly
prepared on the new plan validates and finalizes, and its prose is published;
only the code-owned anchor sentence follows the new plan.
"""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from linkscope.narrative.constants import EVIDENCE_SCHEMA_VERSION, HANDOFF_DIRNAME
from linkscope.narrative.errors import StaleNarrativeError
from linkscope.narrative.evidence import anchor_plan_text, build_evidence_packet, plan_anchor_sha256
from linkscope.narrative.io import canonical_json_bytes
from linkscope.narrative.protocol import finalize_handoff, generate_handoff, prepare_handoff, validate_handoff
from tests.test_narrative_protocol import _Clock
from tests.test_report import make_contracts

SCHEMA = Path(__file__).resolve().parents[1] / "design" / "schemas" / "narrative-evidence.schema.json"


def _row(url: str, anchor: str, anchor_class: str, link_type: str = "crowd", quantity: int = 1) -> dict:
    return {"link_type": link_type, "url": url, "anchor": anchor, "quantity": quantity, "anchor_class": anchor_class}


ROWS = [
    _row("https://client.com/", "client.com", "brand", quantity=3),
    _row("https://client.com/a", "https://client.com/a", "unanchored", "submits", 5),
    _row("https://client.com/b", "логистический запрос", "partial", quantity=2),
]


def _contracts() -> tuple[Any, Any, Any, Any]:
    analysis, tariffs, forecast, plan = make_contracts(3)
    plan = copy.deepcopy(plan)
    for tariff in ("starter", "standard", "growth", "scale"):
        plan["first_month"][tariff]["rows"] = copy.deepcopy(ROWS)
    return analysis, tariffs, forecast, plan


def _write(outdir: Path, plan: Any) -> None:
    analysis, tariffs, forecast, _ = _contracts()
    outdir.mkdir(parents=True, exist_ok=True)
    for name, document in (("analysis.json", analysis), ("tariffs.json", tariffs),
                           ("forecast.json", forecast), ("plan.json", plan)):
        (outdir / name).write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")


def _prepare(outdir: Path, provider: str = "fake", clock: float = 1000.0) -> Path:
    handoff = outdir / HANDOFF_DIRNAME
    prepare_handoff(outdir, handoff, run_id="r", provider=provider, run_started_unix=1000.0, clock=_Clock(clock))
    return handoff


# ---- the digest -------------------------------------------------------------------------

def test_row_order_does_not_change_the_digest() -> None:
    plan = _contracts()[3]
    shuffled = copy.deepcopy(plan)
    for tariff in shuffled["first_month"].values():
        tariff["rows"].reverse()
    assert plan_anchor_sha256(plan) == plan_anchor_sha256(shuffled)


@pytest.mark.parametrize(("field", "value"), [("anchor", "другая формулировка"), ("quantity", 4),
                                              ("url", "https://client.com/c"), ("anchor_class", "exact"),
                                              ("link_type", "submits")])
def test_any_change_to_an_allocated_row_changes_the_digest(field: str, value: Any) -> None:
    plan = _contracts()[3]
    changed = copy.deepcopy(plan)
    changed["first_month"]["standard"]["rows"][0][field] = value
    assert plan_anchor_sha256(plan) != plan_anchor_sha256(changed)


def test_same_totals_with_anchors_swapped_between_pages_changes_the_digest() -> None:
    plan = _contracts()[3]
    swapped = copy.deepcopy(plan)
    rows = swapped["first_month"]["scale"]["rows"]
    rows[0]["url"], rows[2]["url"] = rows[2]["url"], rows[0]["url"]
    assert plan_anchor_sha256(plan) != plan_anchor_sha256(swapped)


def test_the_same_row_in_another_tariff_changes_the_digest() -> None:
    plan = _contracts()[3]
    moved = copy.deepcopy(plan)
    moved["first_month"]["standard"]["rows"].append(moved["first_month"]["starter"]["rows"].pop())
    assert plan_anchor_sha256(plan) != plan_anchor_sha256(moved)


# ---- the current evidence schema keeps its anchor-independent shape ---------------------------------------------------

def test_the_evidence_packet_uses_schema_3_1_0_and_twenty_facts() -> None:
    analysis, tariffs, forecast, plan = _contracts()
    packet = json.loads(canonical_json_bytes(build_evidence_packet(analysis, tariffs, forecast, plan, run_id="r")))
    assert EVIDENCE_SCHEMA_VERSION == "3.1.0" and len(packet["facts"]) == 20
    jsonschema.validate(packet, json.loads(SCHEMA.read_text(encoding="utf-8")))


def test_an_anchor_only_change_leaves_the_evidence_hash_so_the_identity_must_carry_it() -> None:
    analysis, tariffs, forecast, plan = _contracts()
    changed = copy.deepcopy(plan)
    changed["first_month"]["starter"]["rows"][2]["anchor"] = "оформить пропуск"
    old = canonical_json_bytes(build_evidence_packet(analysis, tariffs, forecast, plan, run_id="r"))
    new = canonical_json_bytes(build_evidence_packet(analysis, tariffs, forecast, changed, run_id="r"))
    assert old == new and plan_anchor_sha256(plan) != plan_anchor_sha256(changed)


# ---- staleness through the identity ----------------------------------------------------------

def test_an_anchor_change_makes_an_existing_handoff_stale_on_prepare(tmp_path: Path) -> None:
    outdir = tmp_path / "out"
    plan = _contracts()[3]
    _write(outdir, plan)
    _prepare(outdir)
    plan["first_month"]["starter"]["rows"][1]["anchor"] = "пропуск на ттк"
    _write(outdir, plan)
    with pytest.raises(StaleNarrativeError, match="plan_anchor_sha256"):
        _prepare(outdir, clock=1001.0)


def test_a_handoff_from_before_the_binding_is_stale_on_prepare(tmp_path: Path) -> None:
    outdir = tmp_path / "out"
    _write(outdir, _contracts()[3])
    handoff = _prepare(outdir)
    identity_path = handoff / "identity.json"
    identity = json.loads(identity_path.read_text(encoding="utf-8"))
    del identity["plan_anchor_sha256"]
    identity_path.write_text(json.dumps(identity), encoding="utf-8")
    with pytest.raises(StaleNarrativeError, match="plan_anchor_sha256"):
        _prepare(outdir, clock=1001.0)


def test_finalize_refuses_when_only_the_anchors_changed_after_prepare(tmp_path: Path) -> None:
    outdir = tmp_path / "out"
    plan = _contracts()[3]
    _write(outdir, plan)
    handoff = _prepare(outdir)
    generate_handoff(handoff, provider="fake", clock=_Clock(1001))
    validate_handoff(handoff, clock=_Clock(1002))
    plan["first_month"]["standard"]["rows"][0]["anchor"] = "другая формулировка"
    _write(outdir, plan)
    with pytest.raises(StaleNarrativeError, match="finalize"):
        finalize_handoff(outdir, handoff, clock=_Clock(1003))
    assert not (outdir / "narrative.json").exists()


def test_the_report_stage_reports_a_stale_narrative_after_an_anchor_change(tmp_path: Path,
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    import time
    from types import SimpleNamespace

    import linkscope.pipeline.steps as steps
    from linkscope.pipeline.diagnostics import DiagnosticCollector

    started = time.time()  # a pipeline run records this in run-start.json
    monkeypatch.setattr(steps, "_run_started_unix", lambda: started)
    outdir = tmp_path / "out"
    plan = _contracts()[3]
    _write(outdir, plan)
    cfg = SimpleNamespace(narrative_mode="fake", narrative_handoff=None, narrative_response=None)
    first = DiagnosticCollector()
    blocks, _ = steps._narrative_report_inputs(cfg=cfg, dest=outdir / "report.xlsx", run_id="r", collector=first)
    assert blocks is not None
    plan["first_month"]["scale"]["rows"][1]["anchor"] = "пропуск на садовое"
    _write(outdir, plan)
    second = DiagnosticCollector()
    blocks, _ = steps._narrative_report_inputs(cfg=cfg, dest=outdir / "report.xlsx", run_id="r", collector=second)
    assert blocks is None
    assert "NARRATIVE_STALE" in {str(getattr(d.code, "value", d.code)) for d in second.collect()}


def test_a_response_copied_verbatim_into_a_fresh_handoff_is_published(tmp_path: Path) -> None:
    """The stated trade-off of this route: the response names only run_id and evidence_sha256."""
    old_out, new_out = tmp_path / "old", tmp_path / "new"
    plan = _contracts()[3]
    _write(old_out, plan)
    old_handoff = _prepare(old_out)
    generate_handoff(old_handoff, provider="fake", clock=_Clock(1001))
    changed = copy.deepcopy(plan)
    changed["first_month"]["scale"]["rows"][0]["anchor"] = "оформить пропуск"
    _write(new_out, changed)
    new_handoff = _prepare(new_out)
    shutil.copy(old_handoff / "response.json", new_handoff / "response.json")
    validate_handoff(new_handoff, clock=_Clock(1002))  # passes: the evidence hash is unchanged
    finalize_handoff(new_out, new_handoff, clock=_Clock(1003))  # and the old prose is published
    old_identity = json.loads((old_handoff / "identity.json").read_text(encoding="utf-8"))
    new_identity = json.loads((new_handoff / "identity.json").read_text(encoding="utf-8"))
    assert old_identity["plan_anchor_sha256"] != new_identity["plan_anchor_sha256"]
    recommendations = json.loads((new_out / "narrative.json").read_text(encoding="utf-8"))["blocks"]["recommendations"]
    assert anchor_plan_text(changed) in recommendations  # only the code-owned sentence follows the new plan
    old_prose = json.loads((old_handoff / "response.json").read_text(encoding="utf-8"))["blocks"]["recommendations"]["text"]
    prefix = old_prose.split("{")[0].strip()[:40]
    assert prefix and prefix in recommendations  # the carried prose itself is published


# ---- the code-owned anchor sentence, appended by finalize ---------------------------------

def test_finalize_appends_the_anchor_sentence_to_recommendations(tmp_path: Path) -> None:
    outdir = tmp_path / "out"
    plan = _contracts()[3]
    _write(outdir, plan)
    handoff = _prepare(outdir)
    generate_handoff(handoff, provider="fake", clock=_Clock(1001))
    validate_handoff(handoff, clock=_Clock(1002))
    finalize_handoff(outdir, handoff, clock=_Clock(1003))
    blocks = json.loads((outdir / "narrative.json").read_text(encoding="utf-8"))["blocks"]
    sentence = anchor_plan_text(plan)
    assert sentence and sentence in blocks["recommendations"]
    assert "Запросы на листе \"Стратегия на 6 месяцев\" - рекомендации, а не распределённые ссылки." in sentence
    assert not any(token in sentence for token in ("unanchored", "partial", "brand", "exact"))


def test_a_plan_without_anchor_classes_gets_no_anchor_sentence() -> None:
    plan = _contracts()[3]
    for tariff in plan["first_month"].values():
        for row in tariff["rows"]:
            row.pop("anchor_class")
    assert anchor_plan_text(plan) is None


def test_the_documented_anchor_sentence_boundary_case_fits_its_reserve() -> None:
    """A documented boundary case, not a proof of the maximum: every tariff names all six
    kinds (four known classes, another class, unclassified links) in the per-tariff form,
    kept per-tariff by different unknown classes, which render the same words."""
    from linkscope.narrative.clauses import anchor_plan_sentence
    from linkscope.narrative.constants import ANCHOR_SENTENCE_MAX, code_owned_reserve

    known = {"exact", "partial", "brand", "unanchored"}
    boundary = {tariff: {"classes": known | {f"other_{i}"}, "unclassified": True}
                for i, tariff in enumerate(("starter", "standard", "growth", "scale"))}
    sentence = anchor_plan_sentence(boundary)
    assert len(sentence) == 792 and len(sentence) <= ANCHOR_SENTENCE_MAX
    assert code_owned_reserve("recommendations") == ANCHOR_SENTENCE_MAX + 1
    # Among single-tariff shapes, naming every kind gives the longest per-tariff part.
    from itertools import combinations

    kinds = ["exact", "partial", "brand", "unanchored", "other"]
    shapes = [{"classes": set(c), "unclassified": u} for n in range(1, 6) for c in combinations(kinds, n)
              for u in (False, True)]
    fragments = [anchor_plan_sentence({"starter": shape, "standard": {"classes": {"brand"}, "unclassified": False}})
                 for shape in shapes]
    everything = anchor_plan_sentence({"starter": {"classes": set(kinds), "unclassified": True},
                                       "standard": {"classes": {"brand"}, "unclassified": False}})
    assert max(len(f) for f in fragments) == len(everything)


def test_the_recommendations_budget_is_stated_exactly_in_every_prompt_path() -> None:
    from linkscope.narrative.constants import FALLBACK_PROMPT_XML, RECOMMENDATIONS_OWN_BUDGET
    from linkscope.narrative.io import SKILL_PROMPT_PATH

    assert RECOMMENDATIONS_OWN_BUDGET == 3099
    stated = f"at most {RECOMMENDATIONS_OWN_BUDGET} characters of its own"
    validate_reference = SKILL_PROMPT_PATH.with_name("narrative-validate.xml").read_text(encoding="utf-8")
    assert stated in FALLBACK_PROMPT_XML
    assert stated in " ".join(SKILL_PROMPT_PATH.read_text(encoding="utf-8").split())
    assert f"at most {RECOMMENDATIONS_OWN_BUDGET} characters of its own" in " ".join(validate_reference.split())
    assert "about 3100" not in SKILL_PROMPT_PATH.read_text(encoding="utf-8")


def test_finalize_refuses_an_evidence_only_change_after_prepare(tmp_path: Path) -> None:
    outdir = tmp_path / "out"
    analysis, tariffs, forecast, plan = _contracts()
    _write(outdir, plan)
    handoff = _prepare(outdir)
    generate_handoff(handoff, provider="fake", clock=_Clock(1001))
    validate_handoff(handoff, clock=_Clock(1002))
    analysis = copy.deepcopy(analysis)
    analysis["client"]["domain"] = "other-client.com"
    (outdir / "analysis.json").write_text(json.dumps(analysis, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(StaleNarrativeError, match="finalize"):
        finalize_handoff(outdir, handoff, clock=_Clock(1003))


# ---- final checks: the reserve boundary, idempotency, tariff shapes ------------------------

def _worst_case_plan() -> Any:
    plan = _contracts()[3]
    unclassified = {"link_type": "crowd", "url": "https://client.com/u", "anchor": "u", "quantity": 1}
    every = ROWS + [_row("https://client.com/e", "e", "exact"), _row("https://client.com/o", "o", "odd_class"),
                    unclassified]
    plan["first_month"]["starter"]["rows"] = copy.deepcopy(every)
    plan["first_month"]["standard"]["rows"] = copy.deepcopy(every[:-1])
    plan["first_month"]["growth"]["rows"] = copy.deepcopy(every)
    plan["first_month"]["scale"]["rows"] = [_row("https://client.com/", "client.com", "brand"), dict(unclassified)]
    return plan


def _filled(length: int) -> str:
    base = "Сверьте состав размещений с командой клиента. "
    text = (base * (length // len(base) + 1))[:length - 1].rstrip()
    return text + "а" * (length - 1 - len(text)) + "."


def test_the_recommendations_limit_holds_at_the_exact_reserved_boundary(tmp_path: Path) -> None:
    from linkscope.narrative.constants import NARRATIVE_MAX_BLOCK_CHARS, code_owned_reserve
    from linkscope.narrative.errors import NarrativeValidationError
    from linkscope.narrative.validate import validate_narrative_response

    outdir = tmp_path / "out"
    plan = _worst_case_plan()
    _write(outdir, plan)
    handoff = _prepare(outdir, provider="host")
    identity = json.loads((handoff / "identity.json").read_text(encoding="utf-8"))
    packet = json.loads((handoff / "evidence.json").read_text(encoding="utf-8"))
    budget = NARRATIVE_MAX_BLOCK_CHARS - code_owned_reserve("recommendations")

    def response(text: str) -> dict:
        return {"schema_version": identity["schema_version"], "prompt_version": identity["prompt_version"],
                "run_id": identity["run_id"], "evidence_sha256": identity["evidence_sha256"],
                "blocks": {"resume": {"text": "{domain}", "fact_ids": ["domain"]},
                           "budget": {"text": "{currency}", "fact_ids": ["currency"]},
                           "gap": {"text": "{donors_gap}", "fact_ids": ["donors_gap"]},
                           "risk": {"text": "{potential_ratio}", "fact_ids": ["potential_ratio"]},
                           "recommendations": {"text": text, "fact_ids": []}}}

    at_limit = _filled(budget)
    assert len(at_limit) == budget
    validate_narrative_response(response(at_limit), packet, identity=identity)
    with pytest.raises(NarrativeValidationError, match="exceeds"):
        validate_narrative_response(response(_filled(budget + 1)), packet, identity=identity)
    (handoff / "response.json").write_text(json.dumps(response(at_limit), ensure_ascii=False), encoding="utf-8")
    validate_handoff(handoff, clock=_Clock(1002))
    finalize_handoff(outdir, handoff, clock=_Clock(1003))
    recommendations = json.loads((outdir / "narrative.json").read_text(encoding="utf-8"))["blocks"]["recommendations"]
    assert recommendations.startswith(at_limit) and anchor_plan_text(plan) in recommendations
    assert len(recommendations) <= NARRATIVE_MAX_BLOCK_CHARS


def test_finalize_twice_gives_the_same_narrative_with_one_anchor_sentence(tmp_path: Path) -> None:
    outdir = tmp_path / "out"
    plan = _contracts()[3]
    _write(outdir, plan)
    handoff = _prepare(outdir)
    generate_handoff(handoff, provider="fake", clock=_Clock(1001))
    validate_handoff(handoff, clock=_Clock(1002))
    finalize_handoff(outdir, handoff, clock=_Clock(1003))
    first = (outdir / "narrative.json").read_bytes()
    finalize_handoff(outdir, handoff, clock=_Clock(1004))
    assert (outdir / "narrative.json").read_bytes() == first
    recommendations = json.loads(first)["blocks"]["recommendations"]
    assert recommendations.count("В плане первого месяца") == 1
    assert recommendations.count("рекомендации, а не распределённые ссылки") == 1


@pytest.mark.parametrize(("rows_by_tariff", "expected", "absent"), [
    ({"starter": [], "standard": ROWS, "growth": ROWS, "scale": ROWS},
     ['по тарифу "Starter" ссылок нет', "точных анкоров нет ни в одном тарифе"], ["по всем тарифам"]),
    ({"starter": [], "standard": [], "growth": [], "scale": ROWS},
     ['по тарифу "Scale" - '], ["по всем тарифам"]),
    ({t: [_row("https://client.com/", "x", "Exact")] for t in ("starter", "standard", "growth", "scale")},
     ["анкоры другого вида"], [" нет", "Exact"]),
    ({t: [_row("https://client.com/", "x", "brand"),
          {"link_type": "crowd", "url": "https://client.com/a", "anchor": "a", "quantity": 2}]
      for t in ("starter", "standard", "growth", "scale")},
     ["брендовые анкоры и ссылки без указанного вида анкора"], [" нет"]),
])
def test_tariff_shapes_read_honestly(rows_by_tariff: dict, expected: list[str], absent: list[str]) -> None:
    plan = _contracts()[3]
    for tariff, rows in rows_by_tariff.items():
        plan["first_month"][tariff]["rows"] = copy.deepcopy(rows)
    sentence = anchor_plan_text(plan) or ""
    head = sentence.split(". ")[0]
    assert all(part in sentence for part in expected)
    assert not any(part in head for part in absent)


def test_unreadable_or_missing_tariff_data_is_never_called_no_links() -> None:
    plan = _contracts()[3]
    plan["first_month"]["starter"]["rows"] = [dict(ROWS[0], quantity="3")]
    del plan["first_month"]["standard"]
    sentence = anchor_plan_text(plan) or ""
    assert 'по тарифу "Starter" - нет в исходных данных' in sentence
    assert 'по тарифу "Standard" - нет в исходных данных' in sentence
    assert "ссылок нет" not in sentence and "точных анкоров нет" not in sentence


def test_a_plan_with_only_zero_quantities_gets_no_anchor_sentence() -> None:
    plan = _contracts()[3]
    for tariff in plan["first_month"].values():
        for row in tariff["rows"]:
            row["quantity"] = 0
    assert anchor_plan_text(plan) is None


def test_rows_that_are_not_a_list_never_crash_the_digest() -> None:
    plan = _contracts()[3]
    plan["first_month"]["standard"]["rows"] = 5
    assert plan_anchor_sha256(plan)
    assert 'по тарифу "Standard" - нет в исходных данных' in (anchor_plan_text(plan) or "")
