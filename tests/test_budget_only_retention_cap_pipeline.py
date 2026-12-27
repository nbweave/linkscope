"""Public deterministic admission, failure and identity checks. UNEXECUTED authoring."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from linkscope.launch.inputs import LaunchError
from linkscope.launch.spec import normalize
from linkscope.modules.tariffs import compute_tariffs, min_only_analysis
from linkscope.pipeline import __main__ as cli
from linkscope.pipeline import runner
from linkscope.pipeline.diagnostics import FAILED_OPERATOR_MESSAGE
from linkscope.pipeline.io import _tariffs_complete
from linkscope.pipeline.manifest import build_run_manifest, settings_descriptor, verify_stored_manifest_identity
from linkscope.pipeline.settings import PipelineSettings, parse_pipeline_settings
from linkscope.pipeline.stages import PipelineError
from linkscope.pipeline.status import ResultStatus
from linkscope.pipeline.tariff_delivery import (
    cached_tariffs_match_settings,
    client_tariff_delivery_ready,
    provisional_tariffs_reuse_allowed,
    tariff_document_is_valid,
)

CLIENT = "client.example"
COMPETITORS = ["rival-a.example", "rival-b.example", "rival-c.example"]
SETTINGS = {"geo": "tier1", "vertical": "standard"}


def _args(outdir: Path) -> list[str]:
    return [
        "--domain", CLIENT, "--geo", "tier1", "--vertical", "standard",
        "--source", "fixture", "--outdir", str(outdir),
        "--competitors", ",".join(COMPETITORS), "--stop-after", "tariffs",
    ]


def _read(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_real_cli_budget_only_reaches_producer_and_stays_provisional(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main([*_args(tmp_path), "--client-budget", "500"]) == 0
    payload = json.loads(capsys.readouterr().out.splitlines()[0])
    assert payload["status"] != "FAILED"
    assert "tariffs" in payload["ran"]
    assert payload["report"] is None
    raw = _read(tmp_path / "raw.json")
    analysis = _read(tmp_path / "analysis.json")
    document = _read(tmp_path / "tariffs.json")
    # Recompute an independent no-budget control through the actual public producer.
    control = compute_tariffs(analysis, SETTINGS)
    assert Decimal(str(document["tariffs"]["scale"]["target_amount"])) == control.targets.real
    assert document["tariffs"]["starter"]["target_amount"] == 500
    assert document["volume"] == control.document["volume"]
    assert raw["settings"]["client_budget"] == document["settings"]["client_budget"] == {
        "amount": 500, "currency": "USD", "period": "month",
    }
    assert "tariff_targets" not in raw["settings"]
    assert document["target_mapping"]["mode"] == "competitor_proposal"
    assert document["target_mapping"]["complete"] is False
    assert document["target_mapping"]["target_input_sha256"] is None
    assert tariff_document_is_valid(document) is True
    assert _tariffs_complete(document) is False
    assert client_tariff_delivery_ready(document, None) is False
    manifest = _read(tmp_path / "run-manifest.json")
    assert verify_stored_manifest_identity(manifest) is True
    assert manifest["input"]["settings"]["tariff"]["client_budget"]["amount"] == "500"
    assert manifest["input"]["settings"]["tariff"]["tariff_targets"] is None
    cfg = parse_pipeline_settings({**SETTINGS, "client_budget": 500})
    assert cached_tariffs_match_settings(tmp_path / "tariffs.json", cfg) is False
    assert provisional_tariffs_reuse_allowed(tmp_path / "tariffs.json", cfg, document) is False
    assert not (tmp_path / ".narrative-handoff").exists()


def test_above_real_fails_at_real_cli_tariffs_without_success_artifacts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    baseline_dir = tmp_path / "baseline"
    assert cli.main(_args(baseline_dir)) == 0
    capsys.readouterr()
    baseline = _read(baseline_dir / "tariffs.json")
    real = Decimal(str(baseline["tariffs"]["scale"]["target_amount"]))
    budget = real + Decimal("0.01")
    assert parse_pipeline_settings({**SETTINGS, "client_budget": budget}).client_budget == budget
    failed_dir = tmp_path / "above-real"
    assert cli.main([*_args(failed_dir), "--client-budget", str(budget)]) == 1
    lines = capsys.readouterr().out.splitlines()
    payload = json.loads(lines[0])
    assert payload["status"] == "FAILED"
    assert "above computed benchmark" in payload["error"]
    assert "analyze" in payload["ran"]
    assert payload["report"] is None
    assert payload["provisional_report"] is None
    assert lines[1:] == [FAILED_OPERATOR_MESSAGE]
    assert (failed_dir / "analysis.json").is_file()
    for filename in ("tariffs.json", "forecast.json", "plan.json", "report.xlsx", "report-binding.json"):
        assert not (failed_dir / filename).exists()


@pytest.mark.parametrize("budget", ["0", "-1", "NaN", "Infinity", "499.99", "500.001"])
def test_invalid_cli_budget_fails_before_source_construction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], budget: str,
) -> None:
    def no_source(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("invalid budget constructed a source")

    monkeypatch.setattr(runner, "resolve_source", no_source)
    assert cli.main([*_args(tmp_path), "--client-budget", budget]) == 1
    lines = capsys.readouterr().out.splitlines()
    payload = json.loads(lines[0])
    assert payload["status"] == "FAILED"
    assert payload["ran"] == []
    assert payload["report"] is None
    assert lines[1:] == [FAILED_OPERATOR_MESSAGE]
    assert not (tmp_path / "raw.json").exists()
    assert not (tmp_path / "tariffs.json").exists()


@pytest.mark.parametrize("budget", ["true", "null", "not-money"])
def test_malformed_cli_budget_keeps_parse_failure_contract(tmp_path: Path, budget: str) -> None:
    with pytest.raises(SystemExit):
        cli.main([*_args(tmp_path), "--client-budget", budget])
    assert not (tmp_path / "raw.json").exists()
    assert not (tmp_path / "tariffs.json").exists()


@pytest.mark.parametrize("mode", ["host", "fake"])
@pytest.mark.parametrize("with_budget", [False, True])
def test_host_fake_normalize_distinguishes_no_budget_from_supplied_budget(mode: str, with_budget: bool) -> None:
    spec = {
        "version": 1, "domain": CLIENT, "competitors": COMPETITORS,
        "geo": "tier1", "vertical": "standard", "source": "fixture", "output": mode,
    }
    if with_budget:
        spec["client_budget"] = 500
        with pytest.raises(LaunchError, match="Narrative requires explicit"):
            normalize(spec)
    else:
        normalized = normalize(spec)
        assert normalized["output"] == mode
        assert "tariff_targets" not in normalized and "client_budget" not in normalized
    spec["tariff_targets"] = {"starter": 500, "standard": 550, "growth": 600, "scale": 650}
    assert normalize(spec)["tariff_targets"] == {
        "starter": "500.00", "standard": "550.00", "growth": "600.00", "scale": "650.00",
    }


@pytest.mark.parametrize("mode", ["host", "fake"])
def test_cli_cannot_bypass_budget_only_narrative_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], mode: str,
) -> None:
    def no_source(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("budget-only narrative constructed a source")

    monkeypatch.setattr(runner, "resolve_source", no_source)
    assert cli.main([*_args(tmp_path), "--client-budget", "500", "--narrative", mode]) == 1
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    payload = json.loads(lines[0])
    assert captured.err == ""
    assert lines[1:] == [FAILED_OPERATOR_MESSAGE]
    assert payload["status"] == "FAILED"
    assert "budget-only requires deterministic" in payload["error"]
    assert payload["generation_passed"] is False
    assert payload["ran"] == []
    assert payload["report"] is None
    assert payload["provisional_report"] is None
    for filename in (
        "run-manifest.json", "run-start.json", "raw.json", "tariffs.json",
        "forecast.json", "plan.json", "report.xlsx",
    ):
        assert not (tmp_path / filename).exists()
    assert not (tmp_path / ".narrative-handoff").exists()


@pytest.mark.parametrize("mode", ["host", "fake"])
@pytest.mark.parametrize("from_settings", [False, True])
def test_library_budget_only_narrative_returns_failed_before_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, from_settings: bool,
) -> None:
    def no_source(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("budget-only narrative constructed a source")

    monkeypatch.setattr(runner, "resolve_source", no_source)
    cfg = PipelineSettings(
        geo="tier1", vertical="standard", client_budget=Decimal("500"),
        narrative_mode=mode if from_settings else "off",
    )
    result = runner.run_pipeline(
        CLIENT, COMPETITORS, cfg, outdir=tmp_path, source="fixture",
        narrative_mode=None if from_settings else mode, stop_after="tariffs",
    )
    assert result.status is ResultStatus.FAILED
    assert "budget-only requires deterministic" in str(result.error)
    assert result.generation_passed is False
    assert result.ran == ()
    assert result.report_path is None
    assert result.provisional_report_path is None
    for filename in (
        "run-manifest.json", "run-start.json", "raw.json", "tariffs.json",
        "forecast.json", "plan.json", "report.xlsx",
    ):
        assert not (tmp_path / filename).exists()


def test_deterministic_normalize_budget_and_effective_route_guard() -> None:
    spec = normalize({
        "version": 1, "domain": CLIENT, "competitors": COMPETITORS,
        "geo": "tier1", "vertical": "standard", "source": "fixture",
        "output": "deterministic", "client_budget": 500,
    })
    assert Decimal(str(spec["client_budget"])) == Decimal("500")
    assert "tariff_targets" not in spec
    for mode in ("host", "fake"):
        cfg = parse_pipeline_settings({**SETTINGS, "client_budget": 500})
        cfg.narrative_mode = mode  # Matches the actual runner-only override timing.
        with pytest.raises(PipelineError, match="budget-only requires deterministic"):
            settings_descriptor(cfg)
        cfg.tariff_targets = {"starter": 500, "standard": 550, "growth": 600, "scale": 650}
        assert cfg.tariff_mapping()["tariff_targets"] == cfg.tariff_targets
        legacy = parse_pipeline_settings(SETTINGS)
        legacy.narrative_mode = mode
        assert "client_budget" not in legacy.collect_mapping()  # No-budget path unchanged.


def test_different_budgets_change_settings_and_artifact_identity() -> None:
    analysis = min_only_analysis(client_rd=4000, competitor_rd=3000, growth=2400)
    manifests = []
    artifact_hashes = []
    for budget in (650, 700):
        cfg = parse_pipeline_settings({**SETTINGS, "shares": {"submit": 1}, "client_budget": budget})
        descriptor = settings_descriptor(cfg)
        assert descriptor["collect"]["client_budget"]["amount"] == budget
        assert descriptor["tariff"]["client_budget"]["amount"] == str(budget)
        assert descriptor["tariff"]["tariff_targets"] is None
        manifest = build_run_manifest(
            domain=CLIENT, competitors=COMPETITORS, source="fixture", settings=cfg,
            page_checks=None, reference_mode=False, run_id="same-identity-test",
        )
        assert verify_stored_manifest_identity(manifest) is True
        manifests.append(manifest)
        document = compute_tariffs(
            analysis, cfg.tariff_mapping(), run_id="same-identity-test",
            produced_at=datetime(2026, 9, 16, tzinfo=timezone.utc),
        ).document
        assert document["produced_at"] == "2026-09-16T00:00:00+00:00"
        assert document["settings"]["client_budget"]["amount"] == budget
        assert document["target_mapping"]["target_input_sha256"] is None
        artifact_hashes.append(hashlib.sha256(json.dumps(document, sort_keys=True).encode("utf-8")).hexdigest())
    assert manifests[0]["fingerprint"] != manifests[1]["fingerprint"]
    assert manifests[0]["hashes"]["settings_sha256"] != manifests[1]["hashes"]["settings_sha256"]
    assert artifact_hashes[0] != artifact_hashes[1]
    tampered = deepcopy(manifests[0])
    tampered["input"]["settings"]["tariff"]["client_budget"]["amount"] = "700"
    assert verify_stored_manifest_identity(tampered) is False


def test_changed_budget_cannot_resume_old_artifacts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main([*_args(tmp_path), "--client-budget", "500"]) == 0
    capsys.readouterr()
    original = (tmp_path / "tariffs.json").read_bytes()
    assert cli.main([*_args(tmp_path), "--client-budget", "501"]) == 1
    payload = json.loads(capsys.readouterr().out.splitlines()[0])
    assert payload["status"] == "FAILED"
    assert "manifest mismatch" in payload["error"]
    assert payload["ran"] == []
    assert (tmp_path / "tariffs.json").read_bytes() == original
