"""The code-owned median explanation must not invent a declining competitor."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from linkscope.narrative.io import canonical_json_bytes
from linkscope.narrative.protocol import finalize_handoff, prepare_handoff, validate_handoff
from tests.test_report import make_contracts


@pytest.mark.parametrize("growth", [(10, 20, 30), (-100, 20, 30), (None, None, None)],
                         ids=["positive_no_anomalies", "negative_observation", "unavailable"])
def test_finalized_host_gap_explains_method_without_inventing_a_decline(
    tmp_path: Path, growth: tuple[int | None, ...],
) -> None:
    contracts = make_contracts(3)
    analysis = contracts[0]
    for competitor, value in zip(analysis["competitors"], growth, strict=True):
        competitor["anomalous"] = False
        for metric in ("links_growth_year", "referring_domains_growth_year",
                       "referring_domains_non_spam_growth_year"):
            competitor["metrics"][metric] = (
                {"available": True, "value": value} if value is not None else
                {"available": False, "value": None, "absence_reason": "NOT_AVAILABLE"}
            )
    original = copy.deepcopy(contracts)
    outdir, handoff = tmp_path / "out", tmp_path / "handoff"
    outdir.mkdir()
    stage_bytes = {}
    for name, contract in zip(("analysis", "tariffs", "forecast", "plan"), contracts, strict=True):
        data = canonical_json_bytes(contract)
        stage_bytes[name] = data
        (outdir / f"{name}.json").write_bytes(data)
    prepare_handoff(outdir, handoff, run_id="gap-explanation", provider="host",
                    run_started_unix=1000.0, clock=lambda: 1000.0)
    identity = json.loads((handoff / "identity.json").read_text())
    response = {
        **{key: identity[key] for key in
           ("schema_version", "prompt_version", "run_id", "evidence_sha256")},
        "blocks": {
            "resume": {"text": "Сравнение описывает сохраненные показатели сайта.", "fact_ids": []},
            "budget": {"text": "{currency}", "fact_ids": ["currency"]},
            "gap": {"text": "{donors_gap} {traffic_gap}", "fact_ids": ["donors_gap", "traffic_gap"]},
            "risk": {"text": "{potential_ratio}", "fact_ids": ["potential_ratio"]},
            "recommendations": {"text": "Сверьте исходные показатели перед размещением.", "fact_ids": []},
        },
    }
    (handoff / "response.json").write_bytes(canonical_json_bytes(response))
    validate_handoff(handoff, clock=lambda: 1001.0)
    document = json.loads(finalize_handoff(outdir, handoff, clock=lambda: 1002.0).read_text())
    gap = document["blocks"]["gap"]
    assert "один сайт выборки с резким падением" not in gap
    assert "медиана, которая уменьшает влияние отдельных крайних значений." in gap
    assert "Положительная разница показывает, сколько клиенту не хватает" in gap
    assert "отрицательная - насколько он его опережает" in gap
    assert "показатели клиента в него не входят" in gap
    assert 'На листе "Анализ конкурентов" по всем числовым строкам основной ориентир - медиана' in gap
    assert "Среднее арифметическое и разница с ним приведены справочно" in gap
    assert document["provider"] == "host"
    assert contracts == original
    assert all((outdir / f"{name}.json").read_bytes() == data for name, data in stage_bytes.items())
