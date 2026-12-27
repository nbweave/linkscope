# -*- coding: utf-8 -*-
"""Direct SA-07 forecast delivery provenance falsifiers."""

from __future__ import annotations

from copy import deepcopy
import inspect
import json
from dataclasses import fields
from pathlib import Path
from typing import Any, Iterator, Mapping

import pytest

from linkscope.modules.forecast import (
    ForecastSettings,
    OVERSHOOT_MULTIPLIER,
    _document_scenario_order_diagnostics,
    achievable,
    k_age,
    k_assortment,
    k_links,
    run_forecast,
)
from linkscope.pipeline import delivery
from linkscope.pipeline.manifest import settings_descriptor
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.settings import PipelineSettings, parse_pipeline_settings
from linkscope.pipeline.stages import PipelineError
from linkscope.pipeline.status import DiagnosticCode, ResultStatus
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import block_sockets

pytestmark = pytest.mark.e2e

ROOT = Path(__file__).resolve().parents[1]
FORECAST_SCHEMA = ROOT / "design" / "schemas" / "forecast.schema.json"
CLIENT = "client.example"
COMPETITORS = ["rival-a.example", "rival-b.example", "rival-c.example"]
_MISSING = object()
_ORDER_CODE = DiagnosticCode.FORECAST_SCENARIO_ORDER_BROKEN.value
_CANONICAL_REASONS = (
    "RUN_FAILED",
    "DEMO_ONLY",
    "SOURCE_PROVENANCE_UNVERIFIED",
    "REQUIRES_REVIEW",
    "SOURCE_ALIGNMENT_INCOMPLETE",
    "ACCEPTANCE_EVIDENCE_UNVERIFIED",
)


class BombSource(FixtureSource):
    """A source whose first paid metric proves a pre-network rejection."""

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0
        self.armed = True

    def domain_rating(self, target: str, *, on=None):  # type: ignore[override]
        self.calls += 1
        if self.armed:
            raise AssertionError("source was called before provenance validation")
        return super().domain_rating(target, on=on)


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


def _launch(**overrides: object) -> dict[str, object]:
    settings: dict[str, object] = {
        "geo": "tier1",
        "vertical": "standard",
        "currency": "USD",
        "monotonicity": True,
        "horizon": 12,
        "country_code": "US",
        "backlink_sample_limit": 100,
        "top_pages_limit": 25,
        "organic_keywords_limit": 25,
        "tariff_targets": {
            "starter": "500", "standard": "550.00", "growth": "600.00", "scale": "638.5",
        },
    }
    settings.update(overrides)
    return settings


def _run(
    tmp_path: Path,
    *,
    source: object | None = None,
    **kwargs: Any,
) -> Any:
    settings = kwargs.pop("settings", None)
    if settings is None:
        settings = _launch()
    if source is None:
        source = FixtureSource()
    return run_pipeline(
        CLIENT,
        COMPETITORS,
        settings,
        outdir=tmp_path,
        source=source,
        **kwargs,
    )


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _dump(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _forecast_delivery() -> tuple[Any, Any]:
    from linkscope.pipeline.forecast_delivery import (
        client_forecast_delivery_ready,
        load_forecast_delivery_readiness,
    )

    return client_forecast_delivery_ready, load_forecast_delivery_readiness


def _isolate_non_forecast_gates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(delivery, "load_page_check_readiness", lambda _path: True)
    monkeypatch.setattr(delivery, "load_tariff_delivery_readiness", lambda _path: True)
    monkeypatch.setattr(delivery, "load_report_delivery_readiness", lambda _path: True)


def _named_offline_success(workbook: Path) -> delivery.ArtifactDisposition:
    return delivery.evaluate_artifact_disposition(
        status=ResultStatus.SUCCESS,
        requested_level="offline_handoff",
        source_provenance="named",
        workbook_path=workbook,
        workbook_available=True,
    )


def _has_key(value: Any, key: str) -> bool:
    if isinstance(value, Mapping):
        if key in value:
            return True
        return any(_has_key(item, key) for item in value.values())
    if isinstance(value, list):
        return any(_has_key(item, key) for item in value)
    return False


def _set_manifest_mode(outdir: Path, mode: object) -> dict[str, Any]:
    path = outdir / "run-manifest.json"
    manifest = _load(path)
    settings = manifest.setdefault("input", {}).setdefault("settings", {})
    if not isinstance(settings, dict):
        settings = {}
        manifest["input"]["settings"] = settings
    forecast = settings.setdefault("forecast", {})
    if not isinstance(forecast, dict):
        forecast = {}
        settings["forecast"] = forecast
    if mode is _MISSING:
        forecast.pop("achievable_mode", None)
    else:
        forecast["achievable_mode"] = mode
    _dump(path, manifest)
    return manifest


def _ordered_forecast_fixture(document: Mapping[str, Any]) -> dict[str, Any]:
    """Generate coherent v3 arrays to isolate manifest checks from order failures."""
    analysis = _strict_band_analysis()
    analysis["run_id"] = document["run_id"]
    result = run_forecast(
        analysis,
        settings=ForecastSettings(produced_at=document["produced_at"]),
    )
    assert result.document is not None
    assert _ORDER_CODE not in result.diagnostic_codes()
    return result.document


def _write_ordered_forecast(outdir: Path) -> dict[str, Any]:
    path = outdir / "forecast.json"
    from linkscope.pipeline.forecast_delivery import forecast_document_is_valid

    ordered = _ordered_forecast_fixture(_load(path))
    assert forecast_document_is_valid(ordered)
    _dump(path, ordered)
    return ordered


def _reconstructed_order_broken(document: Mapping[str, Any]) -> bool:
    return any(
        item.code is DiagnosticCode.FORECAST_SCENARIO_ORDER_BROKEN
        for item in _document_scenario_order_diagnostics(document)
    )


def _persisted_order_codes(document: Mapping[str, Any]) -> set[str]:
    diagnostics = document.get("diagnostics")
    if not isinstance(diagnostics, list):
        return set()
    return {
        str(item.get("code"))
        for item in diagnostics
        if isinstance(item, Mapping) and item.get("code") is not None
    }


def _strict_band_analysis() -> dict[str, Any]:
    mean_traffic = 110.0 / (k_age(0.0) * k_assortment(1.0) * k_links(1.0))
    return {
        "run_id": "sa07-delivery-strict",
        "forecast_inputs": {
            "client_organic_traffic": 100.0,
            "average_competitor_organic_traffic": mean_traffic,
            "age_difference_years": 0.0,
            "assortment_ratio": 1.0,
            "client_donors": 40.0,
            "average_competitor_donors": 40.0,
        },
    }


def _schema_property_names(node: Any) -> set[str]:
    names: set[str] = set()
    if isinstance(node, Mapping):
        properties = node.get("properties")
        if isinstance(properties, Mapping):
            names.update(str(key) for key in properties)
        for item in node.values():
            names.update(_schema_property_names(item))
    elif isinstance(node, list):
        for item in node:
            names.update(_schema_property_names(item))
    return names


def test_default_pipeline_settings_execute_inherited_if() -> None:
    # The guard still pins the exact trailing surface; LIVE-G-02 appended one
    # authorized additive field after achievable_mode, and the live donor reads
    # (contract LIVE-DONOR-READS-20261004 7.2) appended donor_reads, followed by
    # the two host-classification controls. All remain named and ordered here
    # rather than loosening the check to a membership test.
    names = [item.name for item in fields(PipelineSettings)]
    assert names[-9:] == [
        "achievable_mode",
        "exact_nonspam_row_budget",
        "narrative_mode",
        "narrative_handoff",
        "narrative_response",
        "donor_reads",
        "classification_mode",
        "classification_handoff",
        "tier_profile",
    ]
    constructed = PipelineSettings(geo="tier1", vertical="standard")
    parsed = parse_pipeline_settings({"geo": "tier1", "vertical": "standard"})
    assert constructed.achievable_mode == "if"
    assert parsed.achievable_mode == "if"
    assert constructed.donor_reads is None and parsed.donor_reads is None
    assert constructed.classification_mode == "off" and parsed.classification_mode == "off"
    assert constructed.classification_handoff is None and parsed.classification_handoff is None
    # Default remains disabled and invisible to the collect stage contract.
    assert constructed.exact_nonspam_row_budget == 0
    assert parsed.exact_nonspam_row_budget == 0
    assert constructed.narrative_mode == "off"
    assert parsed.narrative_mode == "off"
    assert "exact_nonspam_row_budget" not in parsed.collect_mapping()
    assert "narrative_mode" not in parsed.collect_mapping()
    assert "narrative_handoff" not in parsed.collect_mapping()
    assert "narrative_response" not in parsed.collect_mapping()
    cfg = parsed.forecast_settings("sa07-delivery")
    assert cfg.achievable_mode == "if"
    assert 100.0 < 110.0 < 100.0 * OVERSHOOT_MULTIPLIER
    assert achievable(100.0, 110.0, mode=cfg.achievable_mode) == pytest.approx(110.0)
    assert achievable(100.0, 110.0, mode="max") == pytest.approx(130.0)
    result = run_forecast(_strict_band_analysis(), settings=cfg)
    assert result.document is not None
    assert result.document["achievable_organic_traffic"] == pytest.approx(110.0)
    descriptor = settings_descriptor(parsed)
    assert descriptor["forecast"]["achievable_mode"] == "if"
    assert "achievable_mode" not in descriptor["collect"]
    assert "achievable_mode" not in parsed.collect_mapping()


@pytest.mark.parametrize(
    ("mode", "expected"),
    [("if", 110.0), ("template_if", 110.0), ("max", 130.0)],
)
def test_forecast_settings_passes_closed_vocabulary_modes(
    mode: str, expected: float
) -> None:
    parsed = parse_pipeline_settings(_launch(achievable_mode=mode))
    assert parsed.achievable_mode == mode
    cfg = parsed.forecast_settings("sa07-delivery-mode")
    assert cfg.achievable_mode == mode
    assert achievable(100.0, 110.0, mode=cfg.achievable_mode) == pytest.approx(expected)
    result = run_forecast(_strict_band_analysis(), settings=cfg)
    assert result.document is not None
    assert result.document["achievable_organic_traffic"] == pytest.approx(expected)
    assert settings_descriptor(parsed)["forecast"]["achievable_mode"] == mode


def test_explicit_max_completes_demo_with_provisional_only(tmp_path: Path) -> None:
    result = _run(tmp_path, settings=_launch(achievable_mode="max"))
    assert result.status is not ResultStatus.FAILED
    assert result.report_path is None
    assert result.provisional_report_path is not None
    assert result.provisional_report_path == tmp_path / "report.xlsx"
    assert "DEMO_ONLY" in result.withheld_reasons
    manifest = _load(tmp_path / "run-manifest.json")
    assert manifest["input"]["settings"]["forecast"]["achievable_mode"] == "max"
    raw = _load(tmp_path / "raw.json")
    assert _has_key(raw, "achievable_mode") is False
    forecast = _load(tmp_path / "forecast.json")
    assert _has_key(forecast, "achievable_mode") is False


def test_demo_does_not_consult_forecast_readiness_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import linkscope.pipeline.forecast_delivery as forecast_delivery_mod

    calls: list[object] = []

    def _spy(path: object) -> bool:
        calls.append(path)
        return True

    monkeypatch.setattr(forecast_delivery_mod, "load_forecast_delivery_readiness", _spy)
    monkeypatch.setattr(delivery, "load_forecast_delivery_readiness", _spy, raising=False)
    workbook = tmp_path / "report.xlsx"
    workbook.write_bytes(b"offline-placeholder")
    disposition = delivery.evaluate_artifact_disposition(
        status=ResultStatus.SUCCESS,
        requested_level="demo",
        source_provenance="named",
        workbook_path=workbook,
        workbook_available=True,
    )
    assert calls == []
    assert disposition.report_path is None
    assert disposition.withheld_reasons == ("DEMO_ONLY",)


def test_isolated_max_still_yields_source_alignment_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _run(tmp_path, settings=_launch(achievable_mode="max"))
    assert result.status is not ResultStatus.FAILED
    workbook = result.provisional_report_path
    assert workbook is not None
    document = _write_ordered_forecast(tmp_path)
    assert _reconstructed_order_broken(document) is False
    _isolate_non_forecast_gates(monkeypatch)
    disposition = _named_offline_success(workbook)
    assert disposition.report_path is None
    assert disposition.withheld_reasons == ("SOURCE_ALIGNMENT_INCOMPLETE",)
    manifest = _load(tmp_path / "run-manifest.json")
    assert manifest["input"]["settings"]["forecast"]["achievable_mode"] == "max"
    ready, load = _forecast_delivery()
    assert ready(document, manifest) is False
    assert load(workbook) is False


def test_isolated_if_and_template_if_do_not_trigger_mode_blocker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_non_forecast_gates(monkeypatch)
    ready, load = _forecast_delivery()
    for mode in ("if", "template_if"):
        outdir = tmp_path / mode
        result = _run(outdir, settings=_launch(achievable_mode=mode))
        assert result.status is not ResultStatus.FAILED
        workbook = result.provisional_report_path
        assert workbook is not None
        document = _write_ordered_forecast(outdir)
        assert _reconstructed_order_broken(document) is False
        granted = _named_offline_success(workbook)
        assert granted.report_path == workbook
        assert granted.provisional_report_path is None
        assert granted.withheld_reasons == ()
        assert "SOURCE_ALIGNMENT_INCOMPLETE" not in granted.withheld_reasons
        manifest = _load(outdir / "run-manifest.json")
        assert manifest["input"]["settings"]["forecast"]["achievable_mode"] == mode
        assert ready(document, manifest) is True
        assert load(workbook) is True


def test_changing_if_to_max_invalidates_resume_before_source_call(
    tmp_path: Path,
) -> None:
    source = BombSource()
    source.armed = False
    first = _run(
        tmp_path,
        source=source,
        settings=_launch(achievable_mode="if"),
        stop_after="collect",
    )
    assert first.status is not ResultStatus.FAILED
    assert source.calls > 0
    raw_before = (tmp_path / "raw.json").read_bytes()
    calls_after_first = source.calls
    source.armed = True
    second = _run(
        tmp_path,
        source=source,
        settings=_launch(achievable_mode="max"),
        stop_after="collect",
    )
    assert second.status is ResultStatus.FAILED
    assert "settings" in str(second.error)
    assert second.ran == ()
    assert source.calls == calls_after_first
    assert (tmp_path / "raw.json").read_bytes() == raw_before


@pytest.mark.parametrize(
    "kind",
    [
        "missing_mode",
        "unknown_mode",
        "malformed_mode",
        "deleted_forecast_block",
        "malformed_manifest",
        "deleted_manifest",
        "malformed_forecast",
        "missing_forecast",
    ],
)
def test_missing_malformed_unknown_or_deleted_manifest_mode_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    result = _run(tmp_path, settings=_launch(achievable_mode="if"))
    workbook = result.provisional_report_path
    assert workbook is not None
    document = _write_ordered_forecast(tmp_path)
    manifest: Any = None
    if kind == "missing_mode":
        manifest = _set_manifest_mode(tmp_path, _MISSING)
    elif kind == "unknown_mode":
        manifest = _set_manifest_mode(tmp_path, "nope")
    elif kind == "malformed_mode":
        manifest = _set_manifest_mode(tmp_path, {"mode": "if"})
    elif kind == "deleted_forecast_block":
        manifest = _load(tmp_path / "run-manifest.json")
        manifest["input"]["settings"].pop("forecast", None)
        _dump(tmp_path / "run-manifest.json", manifest)
    elif kind == "malformed_manifest":
        (tmp_path / "run-manifest.json").write_text("{broken", encoding="utf-8")
    elif kind == "deleted_manifest":
        (tmp_path / "run-manifest.json").unlink()
    elif kind == "malformed_forecast":
        (tmp_path / "forecast.json").write_text("{broken", encoding="utf-8")
    else:
        (tmp_path / "forecast.json").unlink()
    _isolate_non_forecast_gates(monkeypatch)
    disposition = _named_offline_success(workbook)
    assert disposition.report_path is None
    assert "SOURCE_ALIGNMENT_INCOMPLETE" in disposition.withheld_reasons
    ready_fn, load = _forecast_delivery()
    assert load(workbook) is False
    if manifest is not None:
        assert ready_fn(document, manifest) is False


def test_load_forecast_delivery_readiness_none_without_workbook(
    tmp_path: Path,
) -> None:
    ready, load = _forecast_delivery()
    assert tuple(inspect.signature(ready).parameters)[:2] == ("document", "manifest")
    assert tuple(inspect.signature(load).parameters)[:1] == ("workbook_path",)
    assert load(None) is None
    assert load(tmp_path / "missing.xlsx") is None


@pytest.mark.parametrize("bad", ["nope", "IF", "MAX", "", 1, True, "inherited_if"])
def test_unknown_launch_mode_fails_before_source_construction(
    tmp_path: Path, bad: object
) -> None:
    with pytest.raises(PipelineError):
        parse_pipeline_settings(_launch(achievable_mode=bad))
    with pytest.raises(PipelineError):
        parse_pipeline_settings(
            PipelineSettings(geo="tier1", vertical="standard", achievable_mode=bad)
        )
    source = BombSource()
    result = _run(tmp_path, source=source, settings=_launch(achievable_mode=bad))
    assert result.status is ResultStatus.FAILED
    assert source.calls == 0
    assert not (tmp_path / "raw.json").exists()
    assert result.ran == ()


def test_mode_never_appears_in_raw_and_extra_is_reserved(tmp_path: Path) -> None:
    result = _run(tmp_path, settings=_launch(achievable_mode="if"))
    assert result.status is not ResultStatus.FAILED
    raw = _load(tmp_path / "raw.json")
    assert _has_key(raw, "achievable_mode") is False
    parsed = parse_pipeline_settings(_launch(achievable_mode="max"))
    assert "achievable_mode" not in parsed.collect_mapping()

    injected = PipelineSettings(
        geo="tier1",
        vertical="standard",
        currency="USD",
        country_code="US",
        backlink_sample_limit=100,
        top_pages_limit=25,
        organic_keywords_limit=25,
        extra={"achievable_mode": "max"},
    )
    with pytest.raises(PipelineError, match="extra cannot override reserved"):
        parse_pipeline_settings(injected)
    with pytest.raises(PipelineError, match="extra cannot override reserved"):
        injected.collect_mapping()

    source = BombSource()
    leaked = _run(tmp_path / "extra", source=source, settings=injected)
    assert leaked.status is ResultStatus.FAILED
    assert source.calls == 0
    assert not (tmp_path / "extra" / "raw.json").exists()


def test_reconstructed_scenario_order_broken_withholds_without_clamping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _run(tmp_path, settings=_launch(achievable_mode="if"))
    assert result.status is not ResultStatus.FAILED
    assert result.generation_passed is True
    assert result.report_path is None
    assert result.provisional_report_path is not None
    assert _ORDER_CODE in result.codes()
    forecast = _load(tmp_path / "forecast.json")
    assert forecast["schema_version"] == "3.0.0"
    assert _ORDER_CODE in _persisted_order_codes(forecast)
    assert _reconstructed_order_broken(forecast) is True
    forecast["diagnostics"] = [
        item
        for item in forecast.get("diagnostics", [])
        if not (isinstance(item, Mapping) and item.get("code") == _ORDER_CODE)
    ]
    _dump(tmp_path / "forecast.json", forecast)
    workbook = result.provisional_report_path
    _isolate_non_forecast_gates(monkeypatch)
    disposition = _named_offline_success(workbook)
    assert disposition.report_path is None
    assert disposition.withheld_reasons == ("SOURCE_ALIGNMENT_INCOMPLETE",)
    assert _reconstructed_order_broken(_load(tmp_path / "forecast.json")) is True
    manifest = _load(tmp_path / "run-manifest.json")
    ready, load = _forecast_delivery()
    assert ready(forecast, manifest) is False
    assert load(workbook) is False


def _rehash_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    from linkscope.pipeline.manifest import _hash_value

    hashes = dict(manifest["hashes"])
    hashes["settings_sha256"] = _hash_value(manifest["input"]["settings"])
    manifest["hashes"] = hashes
    manifest["fingerprint"] = _hash_value(
        {
            "manifest_version": manifest["manifest_version"],
            "run_mode": manifest["run_mode"],
            **hashes,
        }
    )
    return manifest


def _one_scenario_partial(document: Mapping[str, Any]) -> dict[str, Any]:
    payload = json.loads(json.dumps(document))
    baseline = payload.get("baseline")
    if isinstance(baseline, Mapping) and "realistic" in baseline:
        payload["baseline"] = {"realistic": baseline["realistic"]}
    return payload


@pytest.mark.parametrize(
    "kind",
    ["empty", "marker_only", "one_scenario_partial"],
)
def test_empty_marker_and_partial_forecast_documents_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    result = _run(tmp_path, settings=_launch(achievable_mode="if"))
    workbook = result.provisional_report_path
    assert workbook is not None
    ordered = _write_ordered_forecast(tmp_path)
    assert _reconstructed_order_broken(ordered) is False
    if kind == "empty":
        document: Any = {}
    elif kind == "marker_only":
        document = {"forecast_mode": "full"}
    else:
        document = _one_scenario_partial(ordered)
    _dump(tmp_path / "forecast.json", document)
    _isolate_non_forecast_gates(monkeypatch)
    disposition = _named_offline_success(workbook)
    assert disposition.report_path is None
    assert disposition.withheld_reasons == ("SOURCE_ALIGNMENT_INCOMPLETE",)
    ready, load = _forecast_delivery()
    manifest = _load(tmp_path / "run-manifest.json")
    assert ready(document, manifest) is False
    assert load(workbook) is False


@pytest.mark.parametrize("mode", [" if", "if ", "template_if "])
def test_whitespace_persisted_mode_fails_closed_even_after_rehash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    result = _run(tmp_path, settings=_launch(achievable_mode="if"))
    workbook = result.provisional_report_path
    assert workbook is not None
    document = _write_ordered_forecast(tmp_path)
    assert _reconstructed_order_broken(document) is False
    manifest = _set_manifest_mode(tmp_path, mode)
    stale_hash = manifest["hashes"]["settings_sha256"]
    ready, load = _forecast_delivery()
    assert ready(document, manifest) is False
    _rehash_manifest(manifest)
    _dump(tmp_path / "run-manifest.json", manifest)
    assert manifest["hashes"]["settings_sha256"] != stale_hash
    assert manifest["input"]["settings"]["forecast"]["achievable_mode"] == mode
    _isolate_non_forecast_gates(monkeypatch)
    disposition = _named_offline_success(workbook)
    assert disposition.report_path is None
    assert disposition.withheld_reasons == ("SOURCE_ALIGNMENT_INCOMPLETE",)
    assert ready(document, manifest) is False
    assert load(workbook) is False


def test_nested_max_to_if_with_stale_settings_hash_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _run(tmp_path, settings=_launch(achievable_mode="max"))
    assert result.status is not ResultStatus.FAILED
    workbook = result.provisional_report_path
    assert workbook is not None
    document = _write_ordered_forecast(tmp_path)
    assert _reconstructed_order_broken(document) is False
    before = _load(tmp_path / "run-manifest.json")
    stale_settings = before["hashes"]["settings_sha256"]
    stale_fingerprint = before["fingerprint"]
    assert before["input"]["settings"]["forecast"]["achievable_mode"] == "max"
    manifest = _set_manifest_mode(tmp_path, "if")
    assert manifest["input"]["settings"]["forecast"]["achievable_mode"] == "if"
    assert manifest["hashes"]["settings_sha256"] == stale_settings
    assert manifest["fingerprint"] == stale_fingerprint
    _isolate_non_forecast_gates(monkeypatch)
    disposition = _named_offline_success(workbook)
    assert disposition.report_path is None
    assert disposition.withheld_reasons == ("SOURCE_ALIGNMENT_INCOMPLETE",)
    ready, load = _forecast_delivery()
    assert ready(document, manifest) is False
    assert load(workbook) is False


def test_self_consistent_incomplete_manifest_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from linkscope.pipeline.manifest import _hash_value, verify_stored_manifest_identity

    result = _run(tmp_path, settings=_launch(achievable_mode="if"))
    workbook = result.provisional_report_path
    assert workbook is not None
    document = _write_ordered_forecast(tmp_path)
    assert _reconstructed_order_broken(document) is False
    manifest = _load(tmp_path / "run-manifest.json")
    hashes = {"settings_sha256": _hash_value(manifest["input"]["settings"])}
    manifest["manifest_version"] = "garbage"
    manifest["run_mode"] = "garbage"
    manifest["hashes"] = hashes
    manifest["fingerprint"] = _hash_value(
        {
            "manifest_version": "garbage",
            "run_mode": "garbage",
            **hashes,
        }
    )
    _dump(tmp_path / "run-manifest.json", manifest)
    assert verify_stored_manifest_identity(manifest) is False
    ready, load = _forecast_delivery()
    assert ready(document, manifest) is False
    assert load(workbook) is False
    _isolate_non_forecast_gates(monkeypatch)
    disposition = _named_offline_success(workbook)
    assert disposition.report_path is None
    assert disposition.withheld_reasons == ("SOURCE_ALIGNMENT_INCOMPLETE",)


def test_empty_created_by_run_id_fails_closed_without_binding_forecast_run_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from linkscope.pipeline.manifest import verify_stored_manifest_identity

    result = _run(tmp_path, settings=_launch(achievable_mode="if"))
    workbook = result.provisional_report_path
    assert workbook is not None
    document = _write_ordered_forecast(tmp_path)
    manifest = _load(tmp_path / "run-manifest.json")
    manifest["created_by_run_id"] = ""
    _dump(tmp_path / "run-manifest.json", manifest)
    assert document["run_id"] != ""
    assert verify_stored_manifest_identity(manifest) is False
    ready, load = _forecast_delivery()
    assert ready(document, manifest) is False
    assert load(workbook) is False
    _isolate_non_forecast_gates(monkeypatch)
    disposition = _named_offline_success(workbook)
    assert disposition.report_path is None
    assert disposition.withheld_reasons == ("SOURCE_ALIGNMENT_INCOMPLETE",)


def test_mixed_stage_run_ids_do_not_block_ready_if_forecast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _run(tmp_path, settings=_launch(achievable_mode="if"))
    workbook = result.provisional_report_path
    assert workbook is not None
    document = _write_ordered_forecast(tmp_path)
    assert _reconstructed_order_broken(document) is False
    manifest = _load(tmp_path / "run-manifest.json")
    manifest["created_by_run_id"] = "force-from-other-stage"
    _dump(tmp_path / "run-manifest.json", manifest)
    assert document["run_id"] != "force-from-other-stage"
    _isolate_non_forecast_gates(monkeypatch)
    disposition = _named_offline_success(workbook)
    assert disposition.report_path == workbook
    assert disposition.withheld_reasons == ()
    ready, load = _forecast_delivery()
    assert ready(document, manifest) is True
    assert load(workbook) is True


def test_public_forecast_facade_and_schema_remain_mode_free() -> None:
    from linkscope.modules import forecast as forecast_facade

    assert "achievable_mode" not in inspect.signature(run_forecast).parameters
    assert "achievable_mode" not in inspect.signature(forecast_facade.run_forecast).parameters
    disposition_sig = inspect.signature(delivery.evaluate_artifact_disposition)
    assert tuple(disposition_sig.parameters) == (
        "status",
        "requested_level",
        "source_provenance",
        "workbook_path",
        "workbook_available",
    )
    schema = json.loads(FORECAST_SCHEMA.read_text(encoding="utf-8"))
    assert "achievable_mode" not in schema.get("properties", {})
    assert "achievable_mode" not in _schema_property_names(schema)
    assert delivery.WITHHOLDING_REASON_ORDER == _CANONICAL_REASONS
    assert [item.name for item in ResultStatus] == [
        "SUCCESS",
        "SUCCESS_WITH_WARNINGS",
        "REQUIRES_REVIEW",
        "FAILED",
    ]


def test_forecast_delivery_readiness_version_and_ratio_compatibility(
    tmp_path: Path,
) -> None:
    _run(tmp_path, settings=_launch(achievable_mode="if"))
    document = _write_ordered_forecast(tmp_path)
    manifest = _load(tmp_path / "run-manifest.json")
    ready, _ = _forecast_delivery()

    # Current producer emits 3.0.0 and is delivery-ready.
    assert document["schema_version"] == "3.0.0"
    assert ready(document, manifest) is True

    # Historical full artifacts use their own metadata contract.
    doc_2_0 = deepcopy(document)
    doc_2_0["schema_version"] = "2.0.0"
    doc_2_0.pop("display_policy")
    doc_2_0["model"].pop("pessimistic_shift")
    doc_2_0["model"].pop("very_pessimistic_shift")
    assert ready(doc_2_0, manifest) is True

    # Historical 1.0.0 with numeric ratio is delivery-ready
    doc_1_0_num = deepcopy(doc_2_0)
    doc_1_0_num["schema_version"] = "1.0.0"
    doc_1_0_num["potential_ratio"] = 1.5
    assert ready(doc_1_0_num, manifest) is True

    # Historical 1.0.0 with null ratio is rejected by delivery readiness
    doc_1_0_null = deepcopy(doc_2_0)
    doc_1_0_null["schema_version"] = "1.0.0"
    doc_1_0_null["potential_ratio"] = None
    assert ready(doc_1_0_null, manifest) is False

    # An unsupported future major is rejected by delivery readiness.
    doc_future = deepcopy(document)
    doc_future["schema_version"] = "4.0.0"
    assert ready(doc_future, manifest) is False
