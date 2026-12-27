# -*- coding: utf-8 -*-
"""Wave 13 regression locks for CLI, prompt coupling and finite prose defenses.

The CLI case resumes only report with the same explicit tariff targets and
handoff directory. Quantity/approval counterexamples are rejection cases, not
legitimate prose. Number-free causal prose remains a human-review limitation.
"""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest

from linkscope.modules.texts import TextRenderError, assert_no_guarantee
from linkscope.narrative.cli import main as narrative_main
from linkscope.narrative.constants import HANDOFF_DIRNAME
from linkscope.narrative.errors import NarrativeValidationError
from linkscope.narrative.evidence import FROZEN_FACTS, build_evidence_packet
from linkscope.narrative.io import SKILL_PROMPT_PATH
from linkscope.narrative.providers import FakeNarrativeProvider
from linkscope.narrative.validate import validate_narrative_response
from linkscope.pipeline.__main__ import main as pipeline_main
from linkscope.pipeline.report_binding import UPSTREAM_JSON_NAMES
from tests.test_report import make_contracts

_STAGE_DOCUMENTS = (
    "raw.json",
    "classified.json",
    "analysis.json",
    "tariffs.json",
    "forecast.json",
    "plan.json",
)
_NARRATIVE_FAILURE_CODES = (
    "NARRATIVE_STALE",
    "NARRATIVE_UNAVAILABLE",
    "NARRATIVE_VALIDATION_FAILED",
)


@pytest.mark.parametrize("custom_handoff", [False, True])
def test_documented_cli_host_workflow_survives_two_pipeline_invocations(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    custom_handoff: bool,
) -> None:
    """Documented fake rehearsal, no --run-id, default AND nondefault handoff."""
    outdir = tmp_path / "run"
    handoff = tmp_path / "editorial" if custom_handoff else outdir / HANDOFF_DIRNAME
    targets = tmp_path / "operator-targets.json"
    targets.write_text(
        json.dumps(
            {
                "starter": "500", "standard": "550.00", "growth": "600.00", "scale": "638.50",
            }
        ),
        encoding="utf-8",
    )
    common_args = [
        "--domain",
        "client.example",
        "--geo",
        "tier1",
        "--vertical",
        "standard",
        "--source",
        "fixture",
        "--outdir",
        str(outdir),
        "--competitors",
        "rival-a.example,rival-b.example,rival-c.example",
        "--tariff-targets",
        str(targets),
    ]
    if custom_handoff:
        common_args += ["--narrative-handoff", str(handoff)]
    code = pipeline_main([*common_args, "--stop-after", "plan"])
    capsys.readouterr()
    assert code == 0
    for name in _STAGE_DOCUMENTS:
        assert (outdir / name).is_file(), name
    assert (
        narrative_main(
            [
                "prepare",
                "--outdir",
                str(outdir),
                "--handoff",
                str(handoff),
                "--provider",
                "fake",
            ]
        )
        == 0
    )
    assert narrative_main(["generate", "--handoff", str(handoff), "--provider", "fake"]) == 0
    assert narrative_main(["validate", "--handoff", str(handoff)]) == 0
    assert (
        narrative_main(["finalize", "--outdir", str(outdir), "--handoff", str(handoff)])
        == 0
    )

    def no_source(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("saved report resume must not construct a source")

    monkeypatch.setattr("linkscope.pipeline.runner.resolve_source", no_source)
    capsys.readouterr()
    code = pipeline_main(
        [*common_args, "--rebuild-saved", "--force-from", "report", "--narrative", "fake"]
    )
    # _print_cli_result emits JSON on its own line; FAILED adds a diagnostic.
    payload: dict[str, Any] = json.loads(capsys.readouterr().out.splitlines()[0])
    assert code == 0
    assert payload["status"] != "FAILED"
    assert payload["error"] is None
    assert payload["ran"] == ["report"]
    codes = set(payload["codes"])
    for bad_code in _NARRATIVE_FAILURE_CODES:
        assert bad_code not in codes, (bad_code, codes)
    binding = json.loads((outdir / "report-binding.json").read_text(encoding="utf-8"))
    assert "narrative" in binding
    assert set(binding["upstream_sha256"]) == set(UPSTREAM_JSON_NAMES)
    assert len(binding["upstream_sha256"]) == 6


def test_prompt_frozen_fact_ids_matches_evidence_frozen_facts() -> None:
    root = ET.parse(SKILL_PROMPT_PATH).getroot()
    frozen = root.find(".//frozen_fact_ids")
    assert frozen is not None, "narrative-generate.xml has no frozen_fact_ids element"
    xml_facts = [(fact.get("id"), fact.get("blocks")) for fact in frozen.findall("fact")]
    expected = [(spec.id, ",".join(spec.blocks)) for spec in FROZEN_FACTS]
    assert xml_facts == expected


_RUN_ID = "wave13-contract-run"


def _fake_response_with_extra(
    block: str, sentence: str
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    analysis, tariffs, forecast, plan = make_contracts(3)
    packet = build_evidence_packet(analysis, tariffs, forecast, plan, run_id=_RUN_ID)
    identity = {"run_id": _RUN_ID, "evidence_sha256": "e" * 64}
    response = FakeNarrativeProvider().generate(packet, identity)
    response["blocks"][block]["text"] += " " + sentence
    return response, packet, identity


@pytest.mark.parametrize(
    "phrase",
    ["почти вдвое", "трёхкратный рост", "около полутора тысяч", "на десятки процентов"],
)
def test_quantity_stated_in_words_is_rejected(phrase: str) -> None:
    response, packet, identity = _fake_response_with_extra(
        "gap", f"Прирост оценивается {phrase}."
    )
    with pytest.raises(NarrativeValidationError, match="quantity in words"):
        validate_narrative_response(response, packet, identity=identity)


@pytest.mark.parametrize(
    "sentence",
    [
        "Тройка тарифов уже согласована с клиентом.",
        "Десяток лет компания работает на рынке.",
    ],
)
def test_previously_misclassified_quantity_controls_are_rejected(sentence: str) -> None:
    response, packet, identity = _fake_response_with_extra("gap", sentence)
    with pytest.raises(NarrativeValidationError, match="quantity in words"):
        validate_narrative_response(response, packet, identity=identity)


@pytest.mark.parametrize(
    "sentence",
    [
        "Сравнение показывает сопоставимый уровень.",
        "Состав размещений стоит обсудить с командой.",
        "Выбор варианта остаётся за клиентом.",
        "Однако стоимость следует обсудить отдельно.",
    ],
)
def test_ordinary_sentence_without_quantity_words_is_accepted_in_editorial_block(
    sentence: str,
) -> None:
    response, packet, identity = _fake_response_with_extra("recommendations", sentence)
    result = validate_narrative_response(response, packet, identity=identity)
    assert sentence in result["blocks"]["recommendations"]


def test_number_free_causal_claim_still_requires_human_review() -> None:
    # M7: acceptance here documents a limit, NOT evidence that the cause is true.
    sentence = "Разница по донорам объясняется отбором площадок."
    response, packet, identity = _fake_response_with_extra("recommendations", sentence)
    result = validate_narrative_response(response, packet, identity=identity)
    assert sentence in result["blocks"]["recommendations"]


@pytest.mark.parametrize("block", ["budget", "gap", "risk"])
def test_code_owned_blocks_reject_number_free_editorial_paraphrases(block: str) -> None:
    response, packet, identity = _fake_response_with_extra(
        block, "Формулировка пересказывает обязательное пояснение другими словами."
    )
    with pytest.raises(NarrativeValidationError, match="code-owned"):
        validate_narrative_response(response, packet, identity=identity)


# Explicit escapes keep invisible/homoglyph spellings inspectable in source.
_GUARANTEE_CASES: dict[str, str] = {
    "plain": "Мы гарантируем результат по расчёту.",
    "latin_homoglyph": "Мы гар\u0061нтируем результат по расчёту.",
    "combining_acute": "Мы гара\u0301нтируем результат по расчёту.",
    "soft_hyphen": "Мы гара\u00adнтируем результат по расчёту.",
    "zero_width_space": "Мы гара\u200bнтируем результат по расчёту.",
}


@pytest.mark.parametrize("text", _GUARANTEE_CASES.values(), ids=list(_GUARANTEE_CASES.keys()))
def test_guarantee_stem_rejected_even_when_obfuscated(text: str) -> None:
    with pytest.raises(TextRenderError, match="гарантию"):
        assert_no_guarantee(text)


@pytest.mark.parametrize(
    "text",
    [
        "Сравнение показывает сопоставимый уровень.",
        "Рекомендации подготовлены на основе расчёта.",
    ],
)
def test_clean_sentence_is_accepted_by_guarantee_check(text: str) -> None:
    assert_no_guarantee(text) is None
