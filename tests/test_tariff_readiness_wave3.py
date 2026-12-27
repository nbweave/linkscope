"""Literal saved-tariff completeness witnesses, independent of the assembler."""

from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import json

import pytest

from linkscope.pipeline import io
from linkscope.pipeline.tariff_delivery import tariff_document_is_valid


IDS = ("starter", "standard", "growth", "scale")
KINDS = ("crowd", "articles", "submits", "regional_directory", "homepage", "pbn")
OPEN_DECISIONS: list[str] = []


def artifact(targets=(1, 2, 3, 4)):
    prices = {key: 1 for key in KINDS[:4]}
    return {
        "schema_version": "1.2.0", "run_id": "literal-case",
        "produced_at": "2026-09-05T00:00:00Z",
        "settings": {
            "geography": {"price_geo": "tier2"}, "currency": "EUR", "vertical": "standard",
            "horizon_months": 12, "monotonicity": True,
        },
        "volume": {"D": 0, "k": 0.6, "L": 0, "N": 12, "G": -1},
        "price_list": {
            "currency": "EUR", "price_geo": "tier2", "vertical": "standard", "unit_prices": prices,
        },
        "target_mapping": {
            "mode": "operator_exact", "complete": True, "target_input_sha256": "0" * 64,
            "delivery_authority": True, "unresolved_decisions": list(OPEN_DECISIONS),
        },
        "tariffs": {
            key: {
                "target_amount": amount, "quantities": {kind: 0 for kind in KINDS},
                "unit_prices": dict(prices), "total": 0, "in_budget_range": False,
            }
            for key, amount in zip(IDS, targets, strict=True)
        },
    }


def admitted(tmp_path, document):
    path = tmp_path / "tariffs.json"
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    before = sha256(path.read_bytes()).hexdigest()
    try:
        return io.is_valid_stage_json(path, "tariffs")
    finally:
        assert sha256(path.read_bytes()).hexdigest() == before


@pytest.mark.parametrize("targets", [(1, 2, 3, 4), (1, 1, 1, 1), (0.1, 1, 1, 2)])
def test_complete_provisional_tariffs_allow_equal_targets_and_zero_purchases(tmp_path, targets):
    document = artifact(targets)
    assert tariff_document_is_valid(document)
    assert admitted(tmp_path, document) is True
    assert document["target_mapping"]["delivery_authority"] is True
    assert document["target_mapping"]["unresolved_decisions"] == OPEN_DECISIONS


@pytest.mark.parametrize("targets", [(0, 1, 2, 3), (1, 3, 2, 4), (4, 3, 2, 1)])
def test_schema_valid_targets_must_still_be_positive_and_ordered(tmp_path, targets):
    document = artifact(targets)
    assert tariff_document_is_valid(document)
    assert admitted(tmp_path, document) is False


@pytest.mark.parametrize("key", IDS)
@pytest.mark.parametrize("value", [None, 0])
def test_each_schema_valid_null_or_zero_target_blocks_resume(tmp_path, key, value):
    document = artifact()
    document["tariffs"][key]["target_amount"] = value
    assert tariff_document_is_valid(document)
    assert admitted(tmp_path, document) is False


@pytest.mark.parametrize("field", ["target_amount", "total"])
@pytest.mark.parametrize("value", [True, False, -1, "1", "bad", float("nan"), float("inf")])
def test_invalid_or_nonfinite_money_never_becomes_ready(tmp_path, field, value):
    document = artifact()
    document["tariffs"]["scale"][field] = value
    assert admitted(tmp_path, document) is False


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("value", [True, -1, 1.0])
def test_quantity_type_is_strict_even_when_schema_accepts_integral_float(tmp_path, kind, value):
    document = artifact()
    document["tariffs"]["standard"]["quantities"][kind] = value
    if type(value) is float:
        assert tariff_document_is_valid(document)
    assert admitted(tmp_path, document) is False


@pytest.mark.parametrize("group", ["settings", "price_list", "volume", "tariffs", "target_mapping"])
def test_missing_required_group_is_not_a_marker_dialect(tmp_path, group):
    document = artifact()
    del document[group]
    assert admitted(tmp_path, document) is False


@pytest.mark.parametrize("variant", ["proposal", "legacy", "blank-run", "no-target"])
def test_structurally_valid_but_incomplete_evidence_is_not_reusable(tmp_path, variant):
    document = artifact()
    if variant == "proposal":
        document["target_mapping"].update(
            mode="competitor_proposal",
            complete=False,
            target_input_sha256=None,
            delivery_authority=False,
        )
    elif variant == "legacy":
        document["schema_version"] = "1.0.0"
        document.pop("target_mapping")
    elif variant == "blank-run":
        document["run_id"] = " "
    else:
        document["tariffs"]["starter"].pop("target_amount")
    assert tariff_document_is_valid(document)
    assert admitted(tmp_path, document) is False


@pytest.mark.parametrize(
    "patch",
    [
        {"delivery_authority": "yes"}, {"unresolved_decisions": ["OPEN-1"]},
        {"complete": False}, {"target_input_sha256": "x" * 64},
        {"extra": "unrecognized"},
    ],
)
def test_mapping_cannot_forge_client_authority_or_completeness(tmp_path, patch):
    document = artifact()
    document["target_mapping"].update(patch)
    assert admitted(tmp_path, document) is False


def test_full_schema_failure_is_not_silently_downgraded(monkeypatch):
    error = RuntimeError("broken validator")
    events = []

    def validate(document):
        events.append("schema")
        raise error

    monkeypatch.setattr(io, "tariff_document_is_valid", validate)
    with pytest.raises(RuntimeError) as caught:
        io._tariffs_complete({})
    assert caught.value is error
    assert events == ["schema"]


def test_previous_version_stays_valid_but_is_never_reused(tmp_path):
    """A 1.1.0 document predates article withholding: readable, not resumable.

    Stage identity (io) is the reading contract and keeps 1.1.0; the resume
    gate (cached_tariffs_match_settings) is the reuse contract and refuses it.
    """
    from linkscope.pipeline.tariff_delivery import cached_tariffs_match_settings
    from linkscope.tariffs.provenance import normalize_exact_targets, target_input_sha256

    targets = dict(zip(IDS, (1, 2, 3, 4), strict=True))
    current = artifact()
    current["target_mapping"]["target_input_sha256"] = target_input_sha256(
        normalize_exact_targets(targets)
    )
    document = {**current, "schema_version": "1.1.0"}
    assert tariff_document_is_valid(document)
    assert admitted(tmp_path, document) is True
    assert cached_tariffs_match_settings(tmp_path / "tariffs.json", {"tariff_targets": targets}) is False
    assert admitted(tmp_path, current) is True
    assert cached_tariffs_match_settings(tmp_path / "tariffs.json", {"tariff_targets": targets}) is True


def test_completeness_does_not_mutate_the_document():
    document = artifact()
    before = deepcopy(document)
    assert io._tariffs_complete(document)
    assert document == before
