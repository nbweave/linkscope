# -*- coding: utf-8 -*-
"""Pipeline 1-7: stage graph, resume, and statuses from 12.4 / 3.6."""

from __future__ import annotations

import json
import os
from decimal import Decimal
from pathlib import Path

import openpyxl
import pytest

from linkscope.modules.collect import MAX_COMPETITORS
from linkscope.modules.plan import ANCHOR_CLASSES
from linkscope.modules.report import SHEET_NAMES, SHEET_WARNINGS, ReportError
from linkscope.modules.tariffs import min_only_analysis
from linkscope.pipeline.diagnostics import FAILED_OPERATOR_MESSAGE, FailureSituation
from linkscope.pipeline.manifest import build_run_manifest
from linkscope.pipeline.runner import PipelineResult, run_pipeline
from linkscope.pipeline.stages import PipelineError
from linkscope.pipeline.settings import parse_pipeline_settings
from linkscope.pipeline.io import (
    is_valid_stage_json,
    matches_stage_identity,
    write_json_atomic,
)
from linkscope.pipeline.status import REQUIRED_RAISE_SITES, DiagnosticCode, ResultStatus
from linkscope.sources.ahrefs import AhrefsSource
from linkscope.sources.base import MissingApiKeyError
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs import (
    DUMMY_API_KEY,
    FakeTransport,
    block_sockets,
)

pytestmark = pytest.mark.e2e

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "manual_example"
CLIENT = "client.example"
RIVALS3 = ("rival-a.example", "rival-b.example", "rival-c.example")


class BombSource(FixtureSource):
    """A source whose first paid metric would make a pre-network guard fail."""

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    def domain_rating(self, target: str, *, on=None):  # type: ignore[override]
        self.calls += 1
        raise AssertionError("source was called before provenance validation")


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


def _settings(**overrides: object) -> dict:
    base: dict = {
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
    base.update(overrides)
    return base


def _run(
    tmp_path: Path,
    *,
    domain: str = CLIENT,
    competitors: list[str] | tuple[str, ...] | None = RIVALS3,
    source: object | None = None,
    **kwargs: object,
) -> PipelineResult:
    settings = kwargs.pop("settings", None)
    if settings is None:
        settings = _settings()
    if source is None:
        source = FixtureSource()
    requested_competitors = list(competitors) if competitors is not None else None
    # Tests that deliberately seed intermediate contracts model an explicit
    # import: give those files provenance before asking force_from to consume
    # them. Production never adopts unmanifested outputs.
    if kwargs.get("force_from") and any(tmp_path.glob("*.json")):
        cfg = parse_pipeline_settings(settings)
        if kwargs.get("taxonomy"):
            cfg.taxonomy = str(kwargs["taxonomy"])
        if kwargs.get("g_basis"):
            cfg.g_basis = str(kwargs["g_basis"])
        manifest = build_run_manifest(
            domain=domain,
            competitors=requested_competitors,
            source=source,
            settings=cfg,
            page_checks=kwargs.get("page_checks"),
            reference_mode=bool(kwargs.get("reference_mode", False)),
            run_id="test-import",
        )
        write_json_atomic(tmp_path / "run-manifest.json", manifest)
    return run_pipeline(
        domain,
        requested_competitors,
        settings,
        outdir=tmp_path,
        source=source,
        **kwargs,
    )


def _codes(result: PipelineResult) -> set[str]:
    return result.codes()


def _write(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _client_gaming_competitors() -> list[str]:
    raw = json.loads((FIXTURES / "raw.json").read_text(encoding="utf-8"))
    return list(raw["competitors"])


def test_happy_path_n3_fixture_writes_xlsx(tmp_path: Path) -> None:
    assert os.environ.get("AHREFS_API_KEY") is None
    result = _run(tmp_path)
    xlsx = tmp_path / "report.xlsx"
    assert xlsx.is_file()
    assert result.provisional_report_path == xlsx
    assert result.report_path is None
    assert result.status is not ResultStatus.FAILED
    assert result.run_id
    assert "collect" in result.ran
    assert "report" in result.ran
    assert (tmp_path / "raw.json").is_file()
    assert (tmp_path / "classified.json").is_file()
    assert (tmp_path / "analysis.json").is_file()
    assert (tmp_path / "tariffs.json").is_file()
    assert (tmp_path / "forecast.json").is_file()
    assert (tmp_path / "plan.json").is_file()
    raw = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    assert raw["competitor_count"] == 3
    assert len(raw["competitors"]) == 3


def test_reused_ahrefs_source_logs_only_the_current_run_ledger(
    tmp_path: Path,
) -> None:
    source = AhrefsSource(
        transport=FakeTransport.for_case("healthy"),
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _seconds: None,
    )
    settings = _settings(preflight_unknown="skip")

    first = _run(
        tmp_path / "first",
        source=source,
        settings=settings,
        stop_after="collect",
    )
    first_units = source.measured_units
    first_calls = source.paid_calls
    second = _run(
        tmp_path / "second",
        source=source,
        settings=settings,
        stop_after="collect",
    )

    first_external = [
        row for row in first.log.records() if row.get("event") == "external_call"
    ]
    second_external = [
        row for row in second.log.records() if row.get("event") == "external_call"
    ]
    assert first.log.units_spent == first_units
    assert second.log.units_spent == source.measured_units - first_units
    assert len(first_external) == len(second_external) == first_calls
    assert source.paid_calls == first_calls * 2
    assert len(source.ledger) == source.paid_calls


def test_deadline_after_admission_preserves_ahrefs_usage_in_run_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful admission call remains visible when the wave is rejected."""

    from linkscope.pipeline.deadline import RunDeadline

    class ConcurrentFixtureTransport:
        supports_concurrent_requests = True

        def __init__(self) -> None:
            self.inner = FakeTransport.for_case("healthy")

        def request(self, *args: object, **kwargs: object) -> object:
            return self.inner.request(*args, **kwargs)  # type: ignore[arg-type]

        def close(self) -> None:
            return None

    source = AhrefsSource(
        transport=ConcurrentFixtureTransport(),
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _seconds: None,
    )
    original_domain_rating = source.domain_rating
    clock = [0.0]

    def delayed_admission(target: str, *, on=None):
        rating = original_domain_rating(target, on=on)
        if target == CLIENT:
            clock[0] = 0.1
        return rating

    source.domain_rating = delayed_admission  # type: ignore[method-assign]
    monkeypatch.setattr(
        "linkscope.pipeline.runner.RunDeadline",
        lambda: RunDeadline(duration=0.1, clock=lambda: clock[0]),
    )

    result = _run(
        tmp_path,
        source=source,
        competitors=[f"rival-{index}.example" for index in range(6)],
    )

    assert result.status is ResultStatus.FAILED
    assert result.error == "run deadline exceeded at ahrefs-subject:before-submit"
    assert result.report_path is None
    assert result.provisional_report_path is None
    assert not (tmp_path / "raw.json").exists()
    assert source.paid_calls == 1
    assert len(source.ledger) == 1
    assert source.ledger[0].measured_units == 50
    external = [
        row for row in result.log.records() if row.get("event") == "external_call"
    ]
    assert len(external) == 1
    assert external[0]["units"] == 50
    assert result.log.units_spent == 50


def test_n4_is_not_hardcoded_three(tmp_path: Path) -> None:
    rivals = [f"rival-{i}.example" for i in range(4)]
    result = _run(tmp_path, competitors=rivals)
    raw = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    assert raw["competitor_count"] == 4
    assert len(raw["competitors"]) == 4
    assert DiagnosticCode.INSUFFICIENT_COMPETITORS.value not in _codes(result)
    assert DiagnosticCode.OUTSIDE_CALIBRATION_RANGE.value not in _codes(result)
    assert result.provisional_report_path is not None
    assert result.report_path is None


def test_resume_skips_completed_stages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = _run(tmp_path)
    assert "collect" in first.ran
    calls: list[str] = []
    real = __import__("linkscope.modules.collect", fromlist=["collect"]).collect

    def _spy(*args: object, **kwargs: object):
        calls.append("collect")
        return real(*args, **kwargs)

    monkeypatch.setattr("linkscope.pipeline.steps.collect", _spy)
    second = _run(tmp_path)
    assert calls == []
    assert "collect" in second.skipped
    assert "classify" in second.skipped
    assert second.provisional_report_path is not None
    assert second.report_path is None


def test_forecast_order_warning_is_persisted_and_survives_resume(
    tmp_path: Path,
) -> None:
    first = _run(tmp_path)
    code = DiagnosticCode.FORECAST_SCENARIO_ORDER_BROKEN.value
    assert code in first.codes()
    forecast = json.loads((tmp_path / "forecast.json").read_text(encoding="utf-8"))
    assert forecast["schema_version"] == "3.0.0"
    assert code in {item["code"] for item in forecast["diagnostics"]}

    second = _run(tmp_path)
    assert second.ran == ()
    assert json.loads((tmp_path / "forecast.json").read_text(encoding="utf-8")) == forecast
    assert code in second.codes()
    assert second.status is ResultStatus.SUCCESS_WITH_WARNINGS
    assert second.generation_passed is True
    assert second.provisional_report_path is not None
    assert second.report_path is None
    workbook = openpyxl.load_workbook(second.provisional_report_path, read_only=True)
    warning_rows = list(workbook[SHEET_WARNINGS].iter_rows(values_only=True))
    workbook.close()
    assert any(
        row[0] == code and "первый месяц нарушения" in row[2]
        for row in warning_rows
    )


def test_resume_rebuilds_cached_workbook_without_warnings_sheet(tmp_path: Path) -> None:
    first = _run(tmp_path)
    assert first.provisional_report_path is not None
    assert first.report_path is None
    workbook = openpyxl.load_workbook(first.provisional_report_path)
    del workbook[SHEET_WARNINGS]
    workbook.save(first.provisional_report_path)
    workbook.close()

    second = _run(tmp_path)

    assert "report" in second.ran
    assert second.provisional_report_path is not None
    assert second.report_path is None
    rebuilt = openpyxl.load_workbook(second.provisional_report_path, read_only=True)
    assert SHEET_WARNINGS in rebuilt.sheetnames
    rebuilt.close()


def test_resume_rebuilds_cached_workbook_missing_any_required_sheet(
    tmp_path: Path,
) -> None:
    first = _run(tmp_path)
    assert first.provisional_report_path is not None
    assert first.report_path is None
    missing = next(name for name in SHEET_NAMES if name != SHEET_WARNINGS)
    workbook = openpyxl.load_workbook(first.provisional_report_path)
    del workbook[missing]
    workbook.save(first.provisional_report_path)
    workbook.close()

    second = _run(tmp_path)

    assert second.ran == ("report",)
    assert second.provisional_report_path is not None
    assert second.report_path is None
    rebuilt = openpyxl.load_workbook(second.provisional_report_path, read_only=True)
    assert tuple(rebuilt.sheetnames) == SHEET_NAMES
    rebuilt.close()


def test_manifest_rejects_horizon_change_before_source_call(tmp_path: Path) -> None:
    source = FixtureSource()
    first = _run(tmp_path, source=source, stop_after="collect")
    assert first.status is not ResultStatus.FAILED
    raw_before = (tmp_path / "raw.json").read_bytes()
    second = _run(
        tmp_path,
        source=source,
        settings=_settings(horizon=18),
        stop_after="collect",
    )
    assert second.status is ResultStatus.FAILED
    assert "settings" in str(second.error)
    assert second.ran == ()
    assert (tmp_path / "raw.json").read_bytes() == raw_before


@pytest.mark.parametrize(
    ("first_settings", "second_settings", "first_kwargs", "second_kwargs"),
    [
        (_settings(gamma=0.5), _settings(gamma=0.9), {}, {}),
        (
            _settings(potential_threshold=0.01),
            _settings(potential_threshold=0.02),
            {},
            {},
        ),
        (_settings(), _settings(), {"taxonomy": "b501"}, {"taxonomy": "tza"}),
    ],
)
def test_manifest_rejects_downstream_setting_change_before_source_call(
    tmp_path: Path,
    first_settings: dict,
    second_settings: dict,
    first_kwargs: dict,
    second_kwargs: dict,
) -> None:
    source = FixtureSource()
    first = _run(
        tmp_path,
        source=source,
        settings=first_settings,
        stop_after="collect",
        **first_kwargs,
    )
    assert first.status is not ResultStatus.FAILED
    second = _run(
        tmp_path,
        source=source,
        settings=second_settings,
        stop_after="collect",
        **second_kwargs,
    )
    assert second.status is ResultStatus.FAILED
    assert "settings" in str(second.error)
    assert second.ran == ()


def test_manifest_rejects_changed_runtime_hook_before_source_call(
    tmp_path: Path,
) -> None:
    class Checker:
        def check_pages(self, _urls: object) -> None:
            return None

    source = FixtureSource()
    first = _run(
        tmp_path,
        source=source,
        page_checker=Checker(),
        stop_after="collect",
    )
    assert first.status is not ResultStatus.FAILED
    second = _run(
        tmp_path,
        source=source,
        page_checker=Checker(),
        stop_after="collect",
    )
    assert second.status is ResultStatus.FAILED
    assert "settings" in str(second.error)
    assert second.ran == ()


def test_manifest_rejects_domain_change(tmp_path: Path) -> None:
    _run(tmp_path, stop_after="collect")
    result = _run(tmp_path, domain="other.example", stop_after="collect")
    assert result.status is ResultStatus.FAILED
    assert "domain" in str(result.error)
    assert result.ran == ()


def test_manifest_rejects_competitor_change(tmp_path: Path) -> None:
    _run(tmp_path, stop_after="collect")
    changed = ["rival-a.example", "rival-b.example", "rival-z.example"]
    result = _run(tmp_path, competitors=changed, stop_after="collect")
    assert result.status is ResultStatus.FAILED
    assert "competitors" in str(result.error)
    assert result.ran == ()


def test_manifest_rejects_source_change_without_calling_it(tmp_path: Path) -> None:
    _run(tmp_path, stop_after="collect")
    bomb = BombSource()
    result = _run(tmp_path, source=bomb, stop_after="collect")
    assert result.status is ResultStatus.FAILED
    assert "source" in str(result.error)
    assert result.ran == ()
    assert bomb.calls == 0


def test_missing_manifest_with_outputs_fails_before_source(tmp_path: Path) -> None:
    source = FixtureSource()
    first = _run(tmp_path, source=source, stop_after="collect")
    assert first.status is not ResultStatus.FAILED
    raw_before = (tmp_path / "raw.json").read_bytes()
    (tmp_path / "run-manifest.json").unlink()

    bomb = BombSource()
    second = _run(tmp_path, source=bomb, stop_after="collect")

    assert second.status is ResultStatus.FAILED
    assert "run-manifest.json is missing" in str(second.error)
    assert second.ran == ()
    assert bomb.calls == 0
    assert (tmp_path / "raw.json").read_bytes() == raw_before
    assert not (tmp_path / "run-manifest.json").exists()


def test_unreadable_manifest_fails_before_source(tmp_path: Path) -> None:
    source = FixtureSource()
    seeded = _run(tmp_path, source=source, stop_after="collect")
    assert seeded.status is not ResultStatus.FAILED
    raw_before = (tmp_path / "raw.json").read_bytes()
    (tmp_path / "run-manifest.json").write_text("{not-json", encoding="utf-8")

    bomb = BombSource()
    second = _run(tmp_path, source=bomb, stop_after="collect")

    assert second.status is ResultStatus.FAILED
    assert "unreadable" in str(second.error)
    assert second.ran == ()
    assert bomb.calls == 0
    assert (tmp_path / "raw.json").read_bytes() == raw_before
    assert (tmp_path / "run-manifest.json").read_text(encoding="utf-8") == "{not-json"


def test_manifest_non_object_fails_before_source(tmp_path: Path) -> None:
    source = FixtureSource()
    seeded = _run(tmp_path, source=source, stop_after="collect")
    assert seeded.status is not ResultStatus.FAILED
    raw_before = (tmp_path / "raw.json").read_bytes()
    (tmp_path / "run-manifest.json").write_text("[]\n", encoding="utf-8")

    second = _run(tmp_path, source=source, stop_after="collect")

    assert second.status is ResultStatus.FAILED
    assert "not an object" in str(second.error)
    assert second.ran == ()
    assert (tmp_path / "raw.json").read_bytes() == raw_before


def test_force_replaces_unreadable_manifest(tmp_path: Path) -> None:
    first = _run(tmp_path, stop_after="collect")
    assert first.status is not ResultStatus.FAILED
    (tmp_path / "run-manifest.json").write_text("{not-json", encoding="utf-8")

    second = _run(tmp_path, force=True, stop_after="collect")

    assert second.status is not ResultStatus.FAILED
    assert second.ran == ("collect",)
    payload = json.loads((tmp_path / "run-manifest.json").read_text(encoding="utf-8"))
    assert payload["manifest_version"] == "1.0.0"


def test_repeated_resume_stays_idle(tmp_path: Path) -> None:
    first = _run(tmp_path)
    second = _run(tmp_path)
    third = _run(tmp_path)

    assert first.provisional_report_path is not None
    assert first.report_path is None
    assert second.ran == ()
    assert third.ran == ()
    assert third.skipped
    assert third.provisional_report_path is not None
    assert third.report_path is None
    assert third.status is second.status


def test_startup_removes_leftover_stage_tmp(tmp_path: Path) -> None:
    first = _run(tmp_path, stop_after="collect")
    leftover = tmp_path / "raw.json.tmp"
    leftover.write_text("{partial", encoding="utf-8")
    xlsx_tmp = tmp_path / "report.xlsx.tmp"
    xlsx_tmp.write_bytes(b"partial-xlsx")

    second = _run(tmp_path, stop_after="collect")

    assert second.status is not ResultStatus.FAILED
    assert "collect" in second.skipped
    assert not leftover.exists()
    assert not xlsx_tmp.exists()
    json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    assert first.ran == ("collect",)


def test_write_json_atomic_failure_does_not_leave_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "raw.json"

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("linkscope.pipeline.io.json.dump", _boom)
    with pytest.raises(OSError, match="disk full"):
        write_json_atomic(target, {"client": "x"})
    assert not target.exists()
    assert not (tmp_path / "raw.json.tmp").exists()


def test_force_replaces_mismatched_manifest_and_reruns(tmp_path: Path) -> None:
    _run(tmp_path, stop_after="collect")
    result = _run(
        tmp_path,
        settings=_settings(horizon=18),
        force=True,
        stop_after="collect",
    )
    assert result.status is not ResultStatus.FAILED
    assert result.ran == ("collect",)
    raw = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    assert raw["settings"]["horizon_months"] == 18


def test_manifest_contains_hashes_and_no_secret_values(tmp_path: Path) -> None:
    result = _run(tmp_path, stop_after="collect")
    assert result.status is not ResultStatus.FAILED
    payload = json.loads((tmp_path / "run-manifest.json").read_text(encoding="utf-8"))
    assert payload["manifest_version"] == "1.0.0"
    assert len(payload["fingerprint"]) == 64
    assert set(payload["hashes"]) >= {
        "domain_sha256",
        "competitors_sha256",
        "source_sha256",
        "settings_sha256",
        "schema_sha256",
        "code_sha256",
    }
    text = json.dumps(payload, ensure_ascii=False).lower()
    assert "ahrefs_api_key" not in text
    assert "authorization" not in text


def test_force_reruns_collect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _run(tmp_path)
    calls: list[str] = []
    real = __import__("linkscope.modules.collect", fromlist=["collect"]).collect

    def _spy(*args: object, **kwargs: object):
        calls.append("collect")
        return real(*args, **kwargs)

    monkeypatch.setattr("linkscope.pipeline.steps.collect", _spy)
    result = _run(tmp_path, force=True)
    assert calls == ["collect"]
    assert "collect" in result.ran
    assert "collect" not in result.skipped


def test_force_from_plan_keeps_upstream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _run(tmp_path)
    seen: list[str] = []
    real_collect = __import__("linkscope.modules.collect", fromlist=["collect"]).collect
    real_tariffs = __import__("linkscope.modules.tariffs", fromlist=["compute_tariffs"]).compute_tariffs

    def _collect(*args: object, **kwargs: object):
        seen.append("collect")
        return real_collect(*args, **kwargs)

    def _tariffs(*args: object, **kwargs: object):
        seen.append("tariffs")
        return real_tariffs(*args, **kwargs)

    monkeypatch.setattr("linkscope.pipeline.steps.collect", _collect)
    monkeypatch.setattr("linkscope.pipeline.steps.compute_tariffs", _tariffs)
    result = _run(tmp_path, force_from="plan")
    assert "collect" not in seen
    assert "tariffs" not in seen
    assert "plan" in result.ran
    assert "report" in result.ran
    assert "collect" in result.skipped


def test_invalid_json_is_not_treated_as_success(tmp_path: Path) -> None:
    first = _run(tmp_path)
    assert first.provisional_report_path is not None
    assert first.report_path is None
    (tmp_path / "analysis.json").write_text("{not-json", encoding="utf-8")
    second = _run(tmp_path)
    assert "analyze" in second.ran
    assert (tmp_path / "analysis.json").is_file()
    json.loads((tmp_path / "analysis.json").read_text(encoding="utf-8"))


def test_empty_object_analysis_is_not_treated_as_success(tmp_path: Path) -> None:
    first = _run(tmp_path)
    assert first.provisional_report_path is not None
    assert first.report_path is None
    (tmp_path / "analysis.json").write_text("{}\n", encoding="utf-8")

    second = _run(tmp_path)

    assert "analyze" in second.ran
    analysis = json.loads((tmp_path / "analysis.json").read_text(encoding="utf-8"))
    assert "client" in analysis
    assert "averages" in analysis
    assert analysis != {}
    assert second.documents.get("analyze") != {}
    assert second.provisional_report_path is not None
    assert second.report_path is None
    assert "report" in second.ran


def test_empty_object_classified_is_not_skipped_on_resume(tmp_path: Path) -> None:
    first = _run(tmp_path, stop_after="classify")
    assert first.status is not ResultStatus.FAILED
    (tmp_path / "classified.json").write_text("{}\n", encoding="utf-8")

    second = _run(tmp_path, stop_after="classify")

    assert "classify" in second.ran
    classified = json.loads((tmp_path / "classified.json").read_text(encoding="utf-8"))
    assert "donors" in classified


def test_reference_n7_analysis_still_counts_as_valid_resume(tmp_path: Path) -> None:
    rivals = _client_gaming_competitors()
    first = _run(
        tmp_path,
        domain="client-gaming.example",
        competitors=rivals,
        reference_mode=True,
        source=FixtureSource.from_manual_example(),
        stop_after="analyze",
    )
    assert first.status is not ResultStatus.FAILED
    analysis_path = tmp_path / "analysis.json"
    raw = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    assert raw["competitor_count"] == 7
    assert is_valid_stage_json(analysis_path, "analyze")
    assert is_valid_stage_json(tmp_path / "raw.json", "collect")

    second = _run(
        tmp_path,
        domain="client-gaming.example",
        competitors=rivals,
        reference_mode=True,
        source=FixtureSource.from_manual_example(),
        stop_after="analyze",
    )
    assert "analyze" in second.skipped
    assert "collect" in second.skipped


def test_stage_identity_rejects_cross_stage_dialects() -> None:
    production_raw = {
        "client": {"domain": "client.example"},
        "ahrefs_date": "2026-08-17",
        "settings": _settings(),
        "competitors": [],
        "competitor_count": 3,
    }
    production_analysis = {
        "client": {"domain": "client.example"},
        "averages": {"url_traffic": {"available": True, "value": 1}},
        "competitor_count": 3,
    }
    min_only = min_only_analysis(n_competitors=3)
    fixture_raw = json.loads((FIXTURES / "raw.json").read_text(encoding="utf-8"))
    fixture_analysis = json.loads((FIXTURES / "analysis.json").read_text(encoding="utf-8"))

    assert matches_stage_identity(production_raw, "collect")
    assert not matches_stage_identity(production_raw, "analyze")
    assert matches_stage_identity(production_analysis, "analyze")
    assert not matches_stage_identity(production_analysis, "collect")
    assert matches_stage_identity(min_only, "analyze")
    assert not matches_stage_identity(min_only, "collect")
    assert matches_stage_identity(fixture_raw, "collect")
    assert not matches_stage_identity(fixture_raw, "analyze")
    assert not matches_stage_identity(fixture_raw, "classify")
    assert matches_stage_identity(fixture_analysis, "analyze")
    assert not matches_stage_identity(fixture_analysis, "collect")
    assert not matches_stage_identity({}, "collect")
    assert not matches_stage_identity({}, "analyze")
    assert not matches_stage_identity({"client": "x"}, "analyze")
    assert not matches_stage_identity({"client": "x"}, "collect")
    assert not matches_stage_identity(
        {"client": "x", "averages": {}}, "analyze"
    )
    assert not matches_stage_identity(
        {"client": "x", "metrics": {}}, "analyze"
    )
    assert matches_stage_identity({"donors": []}, "classify")
    assert not matches_stage_identity({"donors": {}}, "classify")
    assert not matches_stage_identity({"tariffs": {}}, "tariffs")
    assert not matches_stage_identity({"tariffs": {"minimum": {}}}, "tariffs")
    assert not matches_stage_identity({"forecast_mode": "full"}, "forecast")
    assert not matches_stage_identity({"forecast_mode": ""}, "forecast")
    assert not matches_stage_identity({"first_month": {}}, "plan")
    assert not matches_stage_identity(
        {"first_month": {"basic": {"rows": []}}}, "plan"
    )
    assert not matches_stage_identity(
        {"client": {"domain": "client.example"}}, "collect"
    )
    assert not matches_stage_identity(
        {"client": {"domain": "x"}, "averages": {"foo": None}}, "analyze"
    )
    assert not matches_stage_identity(
        {
            "tariffs": {
                "minimum": {"quantities": {}},
                "basic": {"quantities": {}},
                "maximum": {"quantities": {}},
                "real": {"quantities": {}},
            }
        },
        "tariffs",
    )
    assert matches_stage_identity(
        {
            "forecast_mode": "full",
            "baseline": {"realistic": {"monthly_organic_traffic": [1]}},
        },
        "forecast",
    )
    assert matches_stage_identity(
        {
            "first_month": {
                "minimum": {"rows": []},
                "basic": {"rows": []},
                "maximum": {"rows": []},
                "real": {"rows": []},
            }
        },
        "plan",
    )


def test_raw_copied_onto_analysis_reruns_analyze_and_restores_averages(
    tmp_path: Path,
) -> None:
    first = _run(tmp_path, stop_after="analyze")
    assert first.status is not ResultStatus.FAILED
    raw_bytes = (tmp_path / "raw.json").read_bytes()
    (tmp_path / "analysis.json").write_bytes(raw_bytes)
    assert not is_valid_stage_json(tmp_path / "analysis.json", "analyze")
    assert is_valid_stage_json(tmp_path / "raw.json", "collect")

    second = _run(tmp_path, stop_after="analyze")

    assert "analyze" in second.ran
    assert "collect" in second.skipped
    assert "classify" in second.skipped
    analysis = json.loads((tmp_path / "analysis.json").read_text(encoding="utf-8"))
    assert "averages" in analysis
    assert "client" in analysis
    assert "ahrefs_date" not in analysis
    assert second.documents.get("analyze") != json.loads(raw_bytes)
    assert is_valid_stage_json(tmp_path / "analysis.json", "analyze")
    assert not is_valid_stage_json(tmp_path / "raw.json", "analyze")
    assert second.status is not ResultStatus.FAILED


def test_analysis_copied_onto_raw_reruns_collect(tmp_path: Path) -> None:
    first = _run(tmp_path, stop_after="analyze")
    assert first.status is not ResultStatus.FAILED
    (tmp_path / "raw.json").write_bytes((tmp_path / "analysis.json").read_bytes())
    assert not is_valid_stage_json(tmp_path / "raw.json", "collect")

    second = _run(tmp_path, stop_after="analyze")

    assert "collect" in second.ran
    raw = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    assert "ahrefs_date" in raw
    assert "averages" not in raw
    assert is_valid_stage_json(tmp_path / "raw.json", "collect")
    assert second.status is not ResultStatus.FAILED


def test_marker_only_averages_object_reruns_analyze(tmp_path: Path) -> None:
    first = _run(tmp_path, stop_after="analyze")
    assert first.status is not ResultStatus.FAILED
    _write(tmp_path / "analysis.json", {"client": "x", "averages": {}})
    assert not is_valid_stage_json(tmp_path / "analysis.json", "analyze")

    second = _run(tmp_path, stop_after="analyze")

    assert "analyze" in second.ran
    assert "collect" in second.skipped
    analysis = json.loads((tmp_path / "analysis.json").read_text(encoding="utf-8"))
    assert "averages" in analysis
    assert analysis.get("averages") != {}
    assert is_valid_stage_json(tmp_path / "analysis.json", "analyze")
    assert second.status is not ResultStatus.FAILED


def test_min_only_analysis_remains_valid_analyze_identity() -> None:
    payload = min_only_analysis(n_competitors=3)
    assert "averages" not in payload
    assert isinstance(payload["client"], str)
    assert matches_stage_identity(payload, "analyze")
    assert not matches_stage_identity(payload, "collect")


def test_thin_collect_without_competitors_reruns(tmp_path: Path) -> None:
    first = _run(tmp_path, stop_after="collect")
    assert first.status is not ResultStatus.FAILED
    _write(tmp_path / "raw.json", {"client": {"domain": CLIENT}})
    assert not is_valid_stage_json(tmp_path / "raw.json", "collect")

    second = _run(tmp_path, stop_after="collect")
    assert "collect" in second.ran
    raw = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    assert isinstance(raw.get("competitors"), list)
    assert is_valid_stage_json(tmp_path / "raw.json", "collect")
    assert second.status is not ResultStatus.FAILED


def test_null_average_cell_reruns_analyze(tmp_path: Path) -> None:
    first = _run(tmp_path, stop_after="analyze")
    assert first.status is not ResultStatus.FAILED
    _write(
        tmp_path / "analysis.json",
        {"client": {"domain": "x"}, "averages": {"foo": None}},
    )
    assert not is_valid_stage_json(tmp_path / "analysis.json", "analyze")

    second = _run(tmp_path, stop_after="analyze")
    assert "analyze" in second.ran
    analysis = json.loads((tmp_path / "analysis.json").read_text(encoding="utf-8"))
    assert analysis.get("averages") != {"foo": None}
    assert is_valid_stage_json(tmp_path / "analysis.json", "analyze")
    assert second.status is not ResultStatus.FAILED


def test_thin_tariffs_forecast_plan_rerun(tmp_path: Path) -> None:
    first = _run(tmp_path, stop_after="plan")
    assert first.status is not ResultStatus.FAILED
    _write(tmp_path / "tariffs.json", {"tariffs": {"minimum": {}}})
    _write(tmp_path / "forecast.json", {"forecast_mode": "full"})
    _write(tmp_path / "plan.json", {"first_month": {"basic": {"rows": []}}})
    assert not is_valid_stage_json(tmp_path / "tariffs.json", "tariffs")
    assert not is_valid_stage_json(tmp_path / "forecast.json", "forecast")
    assert not is_valid_stage_json(tmp_path / "plan.json", "plan")

    second = _run(tmp_path, stop_after="plan")
    assert "tariffs" in second.ran
    assert "forecast" in second.ran
    assert "plan" in second.ran
    assert is_valid_stage_json(tmp_path / "tariffs.json", "tariffs")
    assert is_valid_stage_json(tmp_path / "forecast.json", "forecast")
    assert is_valid_stage_json(tmp_path / "plan.json", "plan")
    assert second.status is not ResultStatus.FAILED


def test_repeated_resume_idles_after_rejected_raw_analysis_swap(
    tmp_path: Path,
) -> None:
    first = _run(tmp_path)
    assert first.provisional_report_path is not None
    assert first.report_path is None
    (tmp_path / "analysis.json").write_bytes((tmp_path / "raw.json").read_bytes())

    second = _run(tmp_path)
    assert "analyze" in second.ran
    repaired = json.loads((tmp_path / "analysis.json").read_text(encoding="utf-8"))
    assert "averages" in repaired
    assert second.provisional_report_path is not None
    assert second.report_path is None

    third = _run(tmp_path)
    assert third.ran == ()
    assert "analyze" in third.skipped
    assert "collect" in third.skipped
    assert third.provisional_report_path is not None
    assert third.report_path is None
    assert third.status is not ResultStatus.FAILED


def test_empty_url_is_failed(tmp_path: Path) -> None:
    result = _run(tmp_path, domain="")
    assert result.status is ResultStatus.FAILED
    assert result.failure is FailureSituation.EMPTY_URL
    assert result.operator_message == FAILED_OPERATOR_MESSAGE
    assert not (tmp_path / "raw.json").exists()
    assert result.generation_passed is False


def test_zero_competitor_mean_is_failed(tmp_path: Path) -> None:
    raw = {
        "schema_version": "1.0.0",
        "run_id": "zero-mean",
        "client": {
            "domain": "c.test",
            "metrics": {
                "url_traffic": {"available": True, "value": 10},
                "organic_traffic": {"available": True, "value": 10},
                "referring_domains": {"available": True, "value": 10},
            },
        },
        "competitors": [
            {
                "domain": "a.com",
                "metrics": {
                    "url_traffic": {"available": True, "value": 0},
                    "organic_traffic": {"available": True, "value": 0},
                    "referring_domains": {"available": True, "value": 5},
                },
            },
            {
                "domain": "b.com",
                "metrics": {
                    "url_traffic": {"available": True, "value": 0},
                    "organic_traffic": {"available": True, "value": 0},
                    "referring_domains": {"available": True, "value": 5},
                },
            },
            {
                "domain": "d.com",
                "metrics": {
                    "url_traffic": {"available": True, "value": 0},
                    "organic_traffic": {"available": True, "value": 0},
                    "referring_domains": {"available": True, "value": 5},
                },
            },
        ],
        "competitor_count": 3,
        "settings": _settings(),
    }
    _write(tmp_path / "raw.json", raw)
    _write(
        tmp_path / "classified.json",
        {"schema_version": "1.0.0", "run_id": "zero-mean", "donors": [], "diagnostics": []},
    )
    result = _run(
        tmp_path,
        domain="c.test",
        competitors=["a.com", "b.com", "d.com"],
        force_from="analyze",
        stop_after="analyze",
    )
    assert result.status is ResultStatus.FAILED
    assert result.failure is FailureSituation.ZERO_COMPETITOR_MEAN
    assert not (tmp_path / "analysis.json").exists()


def test_zero_mean_same_invocation_keeps_classified(tmp_path: Path) -> None:
    import linkscope.pipeline.steps as steps_mod
    from linkscope.modules.analysis import ZeroCompetitorMeanError

    real = steps_mod.analyze

    def _boom(*_args: object, **_kwargs: object):
        raise ZeroCompetitorMeanError("url_traffic", 0.0)

    steps_mod.analyze = _boom
    try:
        result = _run(tmp_path, stop_after="analyze")
    finally:
        steps_mod.analyze = real

    assert result.status is ResultStatus.FAILED
    assert result.failure is FailureSituation.ZERO_COMPETITOR_MEAN
    assert result.ran == ("collect", "classify")
    assert (tmp_path / "classified.json").is_file()
    classified = json.loads((tmp_path / "classified.json").read_text(encoding="utf-8"))
    assert "donors" in classified
    assert not (tmp_path / "analysis.json").exists()
    assert (tmp_path / "run.json").is_file()
    assert (tmp_path / "raw.json").is_file()


def test_forced_zero_mean_removes_all_incomplete_downstream_artifacts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from linkscope.modules.analysis import ZeroCompetitorMeanError

    first = _run(tmp_path)
    assert first.provisional_report_path is not None
    assert first.report_path is None
    raw_before = (tmp_path / "raw.json").read_bytes()
    classified_before = (tmp_path / "classified.json").read_bytes()

    def _boom(*_args: object, **_kwargs: object):
        raise ZeroCompetitorMeanError("url_traffic", 0.0)

    monkeypatch.setattr("linkscope.pipeline.steps.analyze", _boom)
    second = _run(tmp_path, force_from="analyze")

    assert second.status is ResultStatus.FAILED
    assert second.failure is FailureSituation.ZERO_COMPETITOR_MEAN
    assert second.report_path is None
    assert second.provisional_report_path is None
    assert second.ran == ()
    assert second.skipped == ("collect", "classify")
    assert set(second.documents) == {"collect", "classify"}
    assert (tmp_path / "raw.json").read_bytes() == raw_before
    assert (tmp_path / "classified.json").read_bytes() == classified_before
    for name in (
        "analysis.json",
        "tariffs.json",
        "forecast.json",
        "plan.json",
        "report.xlsx",
    ):
        assert not (tmp_path / name).exists()


def test_page_checker_timeout_returns_named_result(tmp_path: Path) -> None:
    class BoomPages:
        def check_pages(self, _urls: object) -> list:
            raise TimeoutError("page timeout")

    result = _run(tmp_path, page_checker=BoomPages())
    assert result.status is not None
    assert isinstance(result.status, ResultStatus)
    assert (tmp_path / "run.json").is_file()
    dumped = json.loads((tmp_path / "run.json").read_text(encoding="utf-8"))
    assert dumped["status"] == result.status.value
    assert (tmp_path / "raw.json").is_file()
    assert (tmp_path / "classified.json").is_file()
    assert (tmp_path / "analysis.json").is_file()


def test_page_transport_timeout_returns_named_result(tmp_path: Path) -> None:
    class BoomTransport:
        def fetch(self, _url: str) -> object:
            raise TimeoutError("fetch timeout")

    result = _run(tmp_path, page_transport=BoomTransport())
    assert (tmp_path / "run.json").is_file()
    assert result.status in {
        ResultStatus.SUCCESS,
        ResultStatus.SUCCESS_WITH_WARNINGS,
        ResultStatus.REQUIRES_REVIEW,
        ResultStatus.FAILED,
    }


def _first_month_rows(plan: dict) -> list[dict]:
    rows: list[dict] = []
    first = plan.get("first_month") or {}
    for block in first.values():
        if isinstance(block, dict):
            rows.extend(block.get("rows") or [])
    return rows


def _plan_check_statuses(tmp_path: Path) -> tuple[list[dict], set[str], set[str]]:
    plan = json.loads((tmp_path / "plan.json").read_text(encoding="utf-8"))
    rows = _first_month_rows(plan)
    statuses = {str(row.get("check_status")) for row in rows}
    urls = {str(row.get("url")) for row in rows}
    return rows, statuses, urls


def test_page_checker_timeout_excludes_pages_not_not_checked(
    tmp_path: Path,
) -> None:
    class BoomPages:
        def check_pages(self, _urls: object) -> list:
            raise TimeoutError("page timeout")

    baseline_dir = tmp_path / "baseline"
    boom_dir = tmp_path / "boom"
    baseline_dir.mkdir()
    boom_dir.mkdir()
    baseline = _run(baseline_dir)
    boom = _run(boom_dir, page_checker=BoomPages())

    assert isinstance(boom.status, ResultStatus)
    assert boom.failure is not FailureSituation.EMPTY_URL
    assert (boom_dir / "run.json").is_file()
    assert (boom_dir / "plan.json").is_file()
    base_rows, base_statuses, _base_urls = _plan_check_statuses(baseline_dir)
    boom_rows, boom_statuses, _boom_urls = _plan_check_statuses(boom_dir)
    assert base_rows
    assert base_statuses == {"not_checked"}
    assert "not_checked" not in boom_statuses
    assert len(boom_rows) < len(base_rows)
    dumped = (boom_dir / "plan.json").read_text(encoding="utf-8")
    assert "page_checks не переданы" not in dumped
    assert baseline.status is not ResultStatus.FAILED
    # All-excluded checks empty first_month; the workbook then fails
    # the existing quantity identity. Same path as explicit all-404.


def test_page_transport_timeout_excludes_pages_not_not_checked(
    tmp_path: Path,
) -> None:
    class BoomTransport:
        def fetch(self, _url: str) -> object:
            raise TimeoutError("fetch timeout")

    baseline_dir = tmp_path / "baseline"
    boom_dir = tmp_path / "boom"
    baseline_dir.mkdir()
    boom_dir.mkdir()
    _run(baseline_dir)
    boom = _run(boom_dir, page_transport=BoomTransport())

    assert isinstance(boom.status, ResultStatus)
    assert (boom_dir / "run.json").is_file()
    base_rows, _base_statuses, _ = _plan_check_statuses(baseline_dir)
    boom_rows, boom_statuses, _ = _plan_check_statuses(boom_dir)
    assert "not_checked" not in boom_statuses
    assert len(boom_rows) < len(base_rows)
    assert "page_checks не переданы" not in (boom_dir / "plan.json").read_text(
        encoding="utf-8"
    )


def test_page_checker_timeout_mid_iteration_keeps_success_excludes_rest(
    tmp_path: Path,
) -> None:
    class PartialThenBoom:
        def check_pages(self, urls: object):
            ordered = [str(item) for item in list(urls)]

            def _gen():
                yield {
                    "url": ordered[0],
                    "response_code": 200,
                    "indexable": True,
                    "has_redirect": False,
                    "checked_at": "2026-08-19T00:00:00Z",
                    "redirect_target": None,
                }
                raise TimeoutError("mid-iteration")

            return _gen()

    baseline_dir = tmp_path / "baseline"
    boom_dir = tmp_path / "boom"
    baseline_dir.mkdir()
    boom_dir.mkdir()
    page_only_settings = _settings(shares={"crowd": 1, "articles": 0, "submits": 0, "regional_directory": 0})
    _run(baseline_dir, settings=page_only_settings)
    result = _run(boom_dir, page_checker=PartialThenBoom(), settings=page_only_settings)

    assert result.status is not ResultStatus.FAILED
    assert (boom_dir / "run.json").is_file()
    base_rows, _, _ = _plan_check_statuses(baseline_dir)
    boom_rows, boom_statuses, boom_urls = _plan_check_statuses(boom_dir)
    assert "https://client.example/" in boom_urls
    assert "https://client.example/widgets" not in boom_urls
    assert "https://client.example/pricing" not in boom_urls
    assert "https://client.example/guide" not in boom_urls
    assert "not_checked" not in boom_statuses
    assert boom_statuses == {"passed"}
    assert 0 < len(boom_rows) < len(base_rows)
    for row in boom_rows:
        if row["url"] == "https://client.example/":
            assert row["check_status"] == "passed"
            assert row["response_code"] == 200


def test_page_checker_empty_list_is_not_absent_checker(tmp_path: Path) -> None:
    class EmptyPages:
        def check_pages(self, _urls: object) -> list:
            return []

    baseline_dir = tmp_path / "baseline"
    empty_dir = tmp_path / "empty"
    baseline_dir.mkdir()
    empty_dir.mkdir()
    _run(baseline_dir)
    result = _run(empty_dir, page_checker=EmptyPages())
    assert isinstance(result.status, ResultStatus)
    assert (empty_dir / "run.json").is_file()
    base_rows, _, _ = _plan_check_statuses(baseline_dir)
    empty_rows, empty_statuses, _ = _plan_check_statuses(empty_dir)
    assert "not_checked" not in empty_statuses
    assert len(empty_rows) < len(base_rows)


def test_configured_page_checker_returning_none_excludes_candidates(
    tmp_path: Path,
) -> None:
    class MissingResult:
        def check_pages(self, _urls: object) -> None:
            return None

    baseline_dir = tmp_path / "baseline"
    missing_dir = tmp_path / "missing"
    baseline_dir.mkdir()
    missing_dir.mkdir()
    _run(baseline_dir)
    result = _run(missing_dir, page_checker=MissingResult())

    assert isinstance(result.status, ResultStatus)
    assert (missing_dir / "plan.json").is_file()
    base_rows, _, _ = _plan_check_statuses(baseline_dir)
    missing_rows, missing_statuses, _ = _plan_check_statuses(missing_dir)
    assert "not_checked" not in missing_statuses
    assert len(missing_rows) < len(base_rows)
    assert "page_checks не переданы" not in (
        missing_dir / "plan.json"
    ).read_text(encoding="utf-8")


def test_page_checker_short_success_list_excludes_omitted(
    tmp_path: Path,
) -> None:
    class OneHomepage:
        def check_pages(self, urls: object) -> list:
            ordered = [str(item) for item in list(urls)]
            return [
                {
                    "url": ordered[0],
                    "response_code": 200,
                    "indexable": True,
                    "has_redirect": False,
                    "checked_at": "2026-08-19T00:00:00Z",
                    "redirect_target": None,
                }
            ]

    baseline_dir = tmp_path / "baseline"
    short_dir = tmp_path / "short"
    baseline_dir.mkdir()
    short_dir.mkdir()
    page_only_settings = _settings(shares={"crowd": 1, "articles": 0, "submits": 0, "regional_directory": 0})
    _run(baseline_dir, settings=page_only_settings)
    result = _run(short_dir, page_checker=OneHomepage(), settings=page_only_settings)

    assert result.status is not ResultStatus.FAILED
    assert (short_dir / "run.json").is_file()
    base_rows, _, _ = _plan_check_statuses(baseline_dir)
    short_rows, short_statuses, short_urls = _plan_check_statuses(short_dir)
    assert "https://client.example/" in short_urls
    assert "https://client.example/widgets" not in short_urls
    assert "https://client.example/pricing" not in short_urls
    assert "https://client.example/guide" not in short_urls
    assert "not_checked" not in short_statuses
    assert short_statuses == {"passed"}
    assert 0 < len(short_rows) < len(base_rows)
    assert "page_checks не переданы" not in (short_dir / "plan.json").read_text(
        encoding="utf-8"
    )


def test_page_checker_slashless_success_keeps_homepage(tmp_path: Path) -> None:
    class SlashlessThenBoom:
        def check_pages(self, _urls: object):
            def _gen():
                yield {
                    "url": "https://client.example",
                    "response_code": 200,
                    "indexable": True,
                    "has_redirect": False,
                    "checked_at": "2026-08-19T00:00:00Z",
                    "redirect_target": None,
                }
                raise TimeoutError("after slashless homepage")

            return _gen()

    baseline_dir = tmp_path / "baseline"
    boom_dir = tmp_path / "boom"
    baseline_dir.mkdir()
    boom_dir.mkdir()
    page_only_settings = _settings(shares={"crowd": 1, "articles": 0, "submits": 0, "regional_directory": 0})
    _run(baseline_dir, settings=page_only_settings)
    result = _run(boom_dir, page_checker=SlashlessThenBoom(), settings=page_only_settings)

    assert result.status is not ResultStatus.FAILED
    assert (boom_dir / "run.json").is_file()
    assert (boom_dir / "plan.json").is_file()
    base_rows, _, _ = _plan_check_statuses(baseline_dir)
    boom_rows, boom_statuses, boom_urls = _plan_check_statuses(boom_dir)
    assert "https://client.example/" in boom_urls
    assert "https://client.example/widgets" not in boom_urls
    assert "not_checked" not in boom_statuses
    assert boom_statuses == {"passed"}
    assert 0 < len(boom_rows) < len(base_rows)
    for row in boom_rows:
        if row["url"] == "https://client.example/":
            assert row["response_code"] == 200
            assert row["check_status"] == "passed"


def test_malformed_checker_row_is_not_passed(tmp_path: Path) -> None:
    class NopePages:
        def check_pages(self, urls: object) -> list:
            return [{"url": str(item), "response_code": "nope"} for item in list(urls)]

    class UrlOnlyPages:
        def check_pages(self, urls: object) -> list:
            return [{"url": str(item)} for item in list(urls)]

    baseline_dir = tmp_path / "baseline"
    nope_dir = tmp_path / "nope"
    free_dir = tmp_path / "free"
    baseline_dir.mkdir()
    nope_dir.mkdir()
    free_dir.mkdir()
    _run(baseline_dir)
    nope = _run(nope_dir, page_checker=NopePages())
    free = _run(free_dir, page_checker=UrlOnlyPages())

    base_rows, _, _ = _plan_check_statuses(baseline_dir)
    nope_rows, nope_statuses, _ = _plan_check_statuses(nope_dir)
    free_rows, free_statuses, _ = _plan_check_statuses(free_dir)
    assert nope.status is not None
    assert free.status is not None
    assert "not_checked" not in nope_statuses
    assert "not_checked" not in free_statuses
    assert "passed" not in nope_statuses
    assert "passed" not in free_statuses
    assert len(nope_rows) < len(base_rows)
    assert len(free_rows) < len(base_rows)
    assert all(row.get("response_code") != "nope" for row in nope_rows)


def test_raw_priority_page_is_checked_with_configured_checker(
    tmp_path: Path,
) -> None:
    extra = "https://client.example/secret-priority"

    class AllOk:
        def __init__(self) -> None:
            self.seen: list[str] = []

        def check_pages(self, urls: object) -> list:
            self.seen = [str(item) for item in list(urls)]
            return [
                {
                    "url": url,
                    "response_code": 200,
                    "indexable": True,
                    "has_redirect": False,
                    "checked_at": "2026-08-19T00:00:00Z",
                    "redirect_target": None,
                }
                for url in self.seen
            ]

    first = _run(tmp_path, stop_after="tariffs")
    assert first.status is not ResultStatus.FAILED
    raw = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    tariffs = json.loads((tmp_path / "tariffs.json").read_text(encoding="utf-8"))
    analysis = json.loads((tmp_path / "analysis.json").read_text(encoding="utf-8"))
    settings = raw.get("settings") if isinstance(raw.get("settings"), dict) else {}
    settings["priority_pages"] = [extra]
    raw["settings"] = settings

    from linkscope.modules.plan import build_plan
    from linkscope.pipeline.steps import maybe_check_pages

    cfg = parse_pipeline_settings(_settings())
    checker = AllOk()
    cfg.page_checker = checker
    live = maybe_check_pages(raw, cfg, tariffs)
    plan = build_plan(
        raw,
        tariffs,
        analysis,
        cfg.collect_mapping(),
        page_checks=live,
    )
    rows = _first_month_rows(plan)
    statuses = {str(row.get("check_status")) for row in rows}
    urls = {str(row.get("url")) for row in rows}
    assert extra in checker.seen
    assert extra in urls
    assert "not_checked" not in statuses
    extra_rows = [row for row in rows if row.get("url") == extra]
    assert extra_rows
    assert {row["check_status"] for row in extra_rows} == {"passed"}
    assert all(row.get("response_code") == 200 for row in extra_rows)


def test_norm_url_is_idempotent_for_repeated_slashes() -> None:
    from linkscope.modules.plan import _norm_url

    samples = (
        "https://client.example///",
        "https://client.example//",
        "https://client.example/",
        "https://client.example",
        "https://client.example/blog///",
        "https://client.example/blog/",
    )
    assert _norm_url("https://client.example///") == "https://client.example/"
    assert _norm_url("https://client.example//") == "https://client.example/"
    assert _norm_url("https://client.example/blog///") == "https://client.example/blog"
    for sample in samples:
        once = _norm_url(sample)
        assert _norm_url(once) == once


def test_repeated_trailing_slashes_share_homepage_identity(
    tmp_path: Path,
) -> None:
    class AllOk:
        def check_pages(self, urls: object) -> list:
            return [
                {
                    "url": str(item),
                    "response_code": 200,
                    "indexable": True,
                    "has_redirect": False,
                    "checked_at": "2026-08-19T00:00:00Z",
                    "redirect_target": None,
                }
                for item in list(urls)
            ]

    first = _run(tmp_path, stop_after="tariffs")
    assert first.status is not ResultStatus.FAILED
    raw = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    tariffs = json.loads((tmp_path / "tariffs.json").read_text(encoding="utf-8"))
    analysis = json.loads((tmp_path / "analysis.json").read_text(encoding="utf-8"))
    settings = raw.get("settings") if isinstance(raw.get("settings"), dict) else {}
    settings["priority_pages"] = [
        "https://client.example///",
        "https://client.example//",
    ]
    raw["settings"] = settings

    from linkscope.modules.plan import build_plan
    from linkscope.pipeline.steps import maybe_check_pages

    cfg = parse_pipeline_settings(_settings())
    cfg.page_checker = AllOk()
    live = maybe_check_pages(raw, cfg, tariffs)
    plan = build_plan(
        raw,
        tariffs,
        analysis,
        cfg.collect_mapping(),
        page_checks=live,
    )
    rows = _first_month_rows(plan)
    statuses = {str(row.get("check_status")) for row in rows}
    urls = {str(row.get("url")) for row in rows}
    assert "https://client.example/" in urls
    assert "https://client.example//" not in urls
    assert "https://client.example///" not in urls
    assert "not_checked" not in statuses
    assert rows


def test_page_checker_without_transport_still_not_checked(tmp_path: Path) -> None:
    from linkscope.modules.pagecheck import PageChecker

    result = _run(tmp_path, page_checker=PageChecker())
    assert result.status is not ResultStatus.FAILED
    rows, statuses, _ = _plan_check_statuses(tmp_path)
    assert rows
    assert statuses == {"not_checked"}
    for row in rows:
        assert row["response_code"] is None


def test_report_error_at_n3_is_not_empty_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(*_args: object, **_kwargs: object):
        raise ReportError("layout contract broken")

    monkeypatch.setattr(
        "linkscope.pipeline.steps.build_workbook_with_diagnostics", _boom
    )
    result = _run(tmp_path)
    assert result.status is ResultStatus.FAILED
    assert result.failure is not FailureSituation.EMPTY_URL
    assert result.failure is None
    assert "layout contract broken" in str(result.error)
    assert (tmp_path / "run.json").is_file()
    dumped = json.loads((tmp_path / "run.json").read_text(encoding="utf-8"))
    assert dumped["failure"] is None
    assert dumped["status"] == ResultStatus.FAILED.value
    assert (tmp_path / "raw.json").is_file()
    assert not (tmp_path / "report.xlsx").exists()


def test_insufficient_competitors_rejected_before_raw(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        competitors=["rival-a.example", "rival-b.example"],
        stop_after="analyze",
    )
    assert result.status is ResultStatus.FAILED
    assert "3..6" in str(result.error)
    assert not (tmp_path / "raw.json").exists()


def test_missing_domain_age_and_indexed_pages(tmp_path: Path) -> None:
    result = _run(tmp_path, stop_after="analyze")
    codes = _codes(result)
    assert DiagnosticCode.MISSING_DOMAIN_AGE.value in codes
    assert DiagnosticCode.MISSING_INDEXED_PAGES.value in codes


def test_tariff_mix_deviates(tmp_path: Path) -> None:
    analysis = min_only_analysis(n_competitors=3)
    # An article-only mix needs an eligible measured own-page query since the
    # 2026-10-16 owner decision; without one the tariffs fail closed instead.
    eligible_query = {
        "keyword": "client service", "best_position": 8,
        "best_position_url": "https://client.example/", "volume": 100,
    }
    _write(tmp_path / "raw.json", {"client": {
        "domain": "client.example", "organic_keywords": [eligible_query],
    }, "competitors": [
        {"domain": "comp0.example"},
        {"domain": "comp1.example"},
        {"domain": "comp2.example"},
    ], "settings": _settings()})
    _write(tmp_path / "classified.json", {"donors": [], "diagnostics": []})
    _write(tmp_path / "analysis.json", analysis)
    result = _run(
        tmp_path,
        settings=_settings(shares={"article": 1}),
        force_from="tariffs",
        stop_after="tariffs",
    )
    assert DiagnosticCode.TARIFF_MIX_DEVIATES.value in _codes(result)
    assert result.status is not ResultStatus.FAILED


def test_budget_below_minimum(tmp_path: Path) -> None:
    analysis = min_only_analysis(n_competitors=3)
    _write(tmp_path / "raw.json", {"client": {"domain": "client.example"}, "competitors": [
        {"domain": "comp0.example"},
        {"domain": "comp1.example"},
        {"domain": "comp2.example"},
    ], "settings": _settings()})
    _write(tmp_path / "classified.json", {"donors": [], "diagnostics": []})
    _write(tmp_path / "analysis.json", analysis)
    result = _run(
        tmp_path,
        settings=_settings(
            client_budget=100,
            tariff_targets={
                "starter": 100, "standard": 200, "growth": 300, "scale": 400,
            },
        ),
        stop_after="tariffs",
    )
    assert result.status is ResultStatus.FAILED
    assert "below geo floor" in str(result.error)
    assert not (tmp_path / "tariffs.json").exists()


def test_horizon_unreachable_client_gaming(tmp_path: Path) -> None:
    analysis = json.loads((FIXTURES / "analysis.json").read_text(encoding="utf-8"))
    _write(tmp_path / "raw.json", json.loads((FIXTURES / "raw.json").read_text(encoding="utf-8")))
    _write(tmp_path / "classified.json", {"donors": [], "diagnostics": []})
    _write(tmp_path / "analysis.json", analysis)
    result = _run(
        tmp_path,
        domain="client-gaming.example",
        competitors=_client_gaming_competitors(),
        settings=_settings(vertical="high_competition", geo="tier1"),
        reference_mode=True,
        force_from="tariffs",
        stop_after="tariffs",
    )
    assert DiagnosticCode.HORIZON_UNREACHABLE.value in _codes(result)


def test_anchor_mix_adjusted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import linkscope.modules.plan as plan_mod

    monkeypatch.setattr(
        plan_mod,
        "ANCHOR_BANDS",
        {
            "unanchored": (Decimal("90"), Decimal("92")),
            "brand": (Decimal("1"), Decimal("2")),
            "exact": (Decimal("1"), Decimal("2")),
            "partial": (Decimal("1"), Decimal("2")),
        },
    )
    assert set(plan_mod.ANCHOR_BANDS) == set(ANCHOR_CLASSES)
    result = _run(tmp_path, stop_after="plan")
    assert DiagnosticCode.ANCHOR_MIX_ADJUSTED.value in _codes(result)


def test_other_share_above_threshold(tmp_path: Path) -> None:
    donors = [
        {
            "subject_domain": "c.test",
            "donor_domain": f"other-{i}.example",
            "primary_category": "other",
        }
        for i in range(5)
    ]
    raw = {
        "client": {
            "domain": "c.test",
            "metrics": {
                "referring_domains": {"available": True, "value": 5},
                "referring_domains_non_spam": {"available": True, "value": 5},
                "url_traffic": {"available": True, "value": 10},
            },
        },
        "competitors": [
            {
                "domain": name,
                "metrics": {
                    "referring_domains": {"available": True, "value": 5},
                    "referring_domains_non_spam": {"available": True, "value": 5},
                    "url_traffic": {"available": True, "value": 20},
                },
            }
            for name in ("a.com", "b.com", "d.com")
        ],
        "competitor_count": 3,
    }
    _write(tmp_path / "raw.json", raw)
    _write(
        tmp_path / "classified.json",
        {"schema_version": "1.0.0", "donors": donors, "diagnostics": []},
    )
    result = _run(
        tmp_path,
        domain="c.test",
        competitors=["a.com", "b.com", "d.com"],
        force_from="analyze",
        stop_after="analyze",
    )
    assert DiagnosticCode.OTHER_SHARE_ABOVE_THRESHOLD.value in _codes(result)


def test_api_partial_data_from_plan(tmp_path: Path) -> None:
    result = _run(tmp_path, stop_after="plan")
    assert DiagnosticCode.API_PARTIAL_DATA.value in _codes(result)


def test_forecast_high_potential_warns_and_keeps_full_series(tmp_path: Path) -> None:
    result = _run(tmp_path, settings=_settings(potential_threshold=0.01))
    assert DiagnosticCode.FORECAST_HIGH_POTENTIAL.value in _codes(result)
    assert DiagnosticCode.FORECAST_POTENTIAL_ONLY.value not in _codes(result)
    assert result.status is ResultStatus.SUCCESS_WITH_WARNINGS
    assert result.generation_passed is True
    forecast = result.documents["forecast"]
    assert forecast["schema_version"] == "3.0.0"
    assert forecast["forecast_mode"] == "full"
    assert forecast["withheld_reason"] is None
    assert forecast["display_policy"]["potential_threshold"] == 0.01
    assert forecast["display_policy"]["high_potential"] is True
    rows = [
        row for block in (forecast["baseline"], *forecast["by_tariff"].values())
        for row in block.values()
    ]
    assert len(rows) == 20
    assert all(len(row["monthly_organic_traffic"]) == 13 for row in rows)
    assert all(row["monthly_organic_traffic"][0] == forecast["current_organic_traffic"]
               for row in rows)
    assert result.report_path is None
    assert result.provisional_report_path == tmp_path / "report.xlsx"
    from linkscope.pipeline.forecast_delivery import client_forecast_delivery_ready

    manifest = json.loads((tmp_path / "run-manifest.json").read_text(encoding="utf-8"))
    assert DiagnosticCode.FORECAST_SCENARIO_ORDER_BROKEN.value in _codes(result)
    assert client_forecast_delivery_ready(forecast, manifest) is False


def test_outside_calibration_n7_client_gaming_reference_only(tmp_path: Path) -> None:
    competitors = _client_gaming_competitors()
    assert len(competitors) == 7
    assert len(competitors) > MAX_COMPETITORS
    _write(tmp_path / "raw.json", json.loads((FIXTURES / "raw.json").read_text(encoding="utf-8")))
    _write(tmp_path / "classified.json", {"donors": [], "diagnostics": []})
    _write(
        tmp_path / "analysis.json",
        json.loads((FIXTURES / "analysis.json").read_text(encoding="utf-8")),
    )
    result = _run(
        tmp_path,
        domain="client-gaming.example",
        competitors=competitors,
        source=FixtureSource.from_manual_example(),
        settings=_settings(vertical="high_competition", geo="tier1"),
        reference_mode=True,
        force_from="tariffs",
    )
    assert DiagnosticCode.OUTSIDE_CALIBRATION_RANGE.value in _codes(result)
    raw = json.loads((tmp_path / "raw.json").read_text(encoding="utf-8"))
    assert raw["competitor_count"] == 7
    assert len(raw["competitors"]) == 7
    assert result.status is not ResultStatus.FAILED
    assert (tmp_path / "tariffs.json").is_file()
    assert (tmp_path / "forecast.json").is_file()
    assert not (tmp_path / "plan.json").exists()
    assert not (tmp_path / "report.xlsx").exists()
    manifest = json.loads((tmp_path / "run-manifest.json").read_text(encoding="utf-8"))
    assert manifest["run_mode"] == "reference_only"
    assert manifest["client_output_eligible"] is False
    assert manifest["client_schema_compatible"] is False


def test_n7_without_reference_mode_stops_before_source(tmp_path: Path) -> None:
    bomb = BombSource()
    competitors = [f"rival-{index}.example" for index in range(7)]
    result = _run(tmp_path, competitors=competitors, source=bomb)
    assert result.status is ResultStatus.FAILED
    assert "reference_mode" in str(result.error)
    assert bomb.calls == 0
    assert not (tmp_path / "raw.json").exists()
    assert not (tmp_path / "run-manifest.json").exists()


def test_missing_nonspam_g_does_not_fall_back_to_all_rd(tmp_path: Path) -> None:
    first = _run(tmp_path, stop_after="analyze")
    assert first.status is not ResultStatus.FAILED
    analysis = json.loads((tmp_path / "analysis.json").read_text(encoding="utf-8"))
    unavailable = {"available": False, "value": None, "absence_reason": "test"}
    analysis["client"]["metrics"]["referring_domains_non_spam"] = unavailable
    for competitor in analysis["competitors"]:
        competitor["metrics"]["referring_domains_non_spam"] = unavailable
    write_json_atomic(tmp_path / "analysis.json", analysis)

    refused = _run(tmp_path, force_from="tariffs", stop_after="tariffs")
    assert refused.status is ResultStatus.FAILED
    assert DiagnosticCode.API_PARTIAL_DATA.value in refused.codes()
    assert "non-spam G is unavailable" in str(refused.error)
    assert "forbids all referring domains fallback" in str(refused.error)
    assert not (tmp_path / "tariffs.json").exists()

    all_rd = _run(
        tmp_path,
        force_from="tariffs",
        stop_after="tariffs",
        g_basis="referring_domains",
    )
    assert all_rd.status is ResultStatus.FAILED
    assert "referring_domains_non_spam" in str(all_rd.error) or "non-spam" in str(all_rd.error)
    assert not (tmp_path / "tariffs.json").exists()


def test_cli_rejects_all_rd_g_basis() -> None:
    from linkscope.pipeline.__main__ import build_parser

    parser = build_parser()
    common = [
        "--domain",
        CLIENT,
        "--outdir",
        "/tmp/not-created-by-parser",
        "--geo",
        "tier1",
        "--vertical",
        "standard",
        "--source",
        "fixture",
        "--g-basis",
    ]
    accepted = parser.parse_args([*common, "referring_domains_non_spam"])
    assert accepted.g_basis == "referring_domains_non_spam"
    with pytest.raises(SystemExit):
        parser.parse_args([*common, "referring_domains"])


def test_failed_stage_does_not_leave_success_file(tmp_path: Path) -> None:
    _run(tmp_path, stop_after="classify")
    assert (tmp_path / "raw.json").is_file()
    raw = {
        "client": {
            "domain": "c.test",
            "metrics": {
                "url_traffic": {"available": True, "value": 1},
                "referring_domains": {"available": True, "value": 1},
            },
        },
        "competitors": [
            {
                "domain": name,
                "metrics": {
                    "url_traffic": {"available": True, "value": 0},
                    "referring_domains": {"available": True, "value": 1},
                },
            }
            for name in ("a.com", "b.com", "d.com")
        ],
    }
    _write(tmp_path / "raw.json", raw)
    _write(tmp_path / "classified.json", {"donors": [], "diagnostics": []})
    _write(tmp_path / "analysis.json", {"client": {"domain": "stale"}, "competitors": []})
    result = _run(
        tmp_path,
        domain="c.test",
        competitors=["a.com", "b.com", "d.com"],
        force_from="analyze",
        stop_after="analyze",
    )
    assert result.status is ResultStatus.FAILED
    assert not (tmp_path / "analysis.json").exists()
    assert not (tmp_path / "analysis.json.tmp").exists()


def test_run_log_has_run_id_and_durations(tmp_path: Path) -> None:
    result = _run(tmp_path, stop_after="classify")
    dumped = json.loads(result.log.dumps())
    assert dumped["run_id"] == result.run_id
    events = dumped["records"]
    starts = [item for item in events if item["event"] == "module_start"]
    finishes = [item for item in events if item["event"] == "module_finish"]
    assert {item["module"] for item in starts} >= {"collection", "classifier"}
    assert all(item["run_id"] == result.run_id for item in events)
    assert all("duration_s" in item for item in finishes)
    assert "AHREFS_API_KEY" not in result.log.dumps()
    assert "api_key" not in result.log.dumps().lower() or "[REDACTED]" in result.log.dumps()


def test_warnings_do_not_sys_exit(tmp_path: Path) -> None:
    result = _run(tmp_path, stop_after="analyze")
    assert result.status in {
        ResultStatus.SUCCESS,
        ResultStatus.SUCCESS_WITH_WARNINGS,
        ResultStatus.REQUIRES_REVIEW,
    }
    assert result.failure is None


def test_ahrefs_without_key_fails_clean(tmp_path: Path) -> None:
    assert os.environ.get("AHREFS_API_KEY") is None
    with pytest.raises(MissingApiKeyError):
        from linkscope.pipeline.runner import resolve_source

        resolve_source("ahrefs")
    result = _run(tmp_path, source="ahrefs", country_code="us")
    assert result.status is ResultStatus.FAILED
    assert result.error
    assert "AHREFS_API_KEY" in result.error
    assert not (tmp_path / "raw.json").exists()
    assert result.ran == ()
    assert result.skipped == ()


def _forbid_source_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail loudly if the runner constructs a source it does not need."""

    def _bomb(source: object) -> object:
        raise AssertionError(f"resolve_source({source!r}) was called")

    monkeypatch.setattr("linkscope.pipeline.runner.resolve_source", _bomb)


def test_downstream_resume_needs_no_source_and_no_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A collect-free rerun over an accepted raw.json never touches a source.

    This is the offline replay of an already paid live collection: the stage
    plan skips collect, so no MetricSource is constructed and AHREFS_API_KEY
    is never consulted.
    """
    assert os.environ.get("AHREFS_API_KEY") is None
    seeded = _run(tmp_path, stop_after="collect")
    assert seeded.status is not ResultStatus.FAILED, seeded.error
    assert is_valid_stage_json(tmp_path / "raw.json", "collect")

    _forbid_source_resolution(monkeypatch)
    result = _run(
        tmp_path,
        source="ahrefs",
        force_from="classify",
        stop_after="analyze",
    )

    assert result.status is not ResultStatus.FAILED, result.error
    assert "collect" in result.skipped
    assert "classify" in result.ran
    assert "analyze" in result.ran
    assert (tmp_path / "analysis.json").is_file()


def test_unusable_saved_collect_still_requires_the_source(
    tmp_path: Path,
) -> None:
    """Collect is planned whenever raw.json cannot be reused, key and all.

    The manifest is also proof of the second half: a launch that runs no
    stage at all must not durably rewrite the accepted run manifest, so the
    explicit force-from rebind may not unbind anything on its way out.
    """
    assert os.environ.get("AHREFS_API_KEY") is None
    seeded = _run(tmp_path, stop_after="collect")
    assert seeded.status is not ResultStatus.FAILED, seeded.error
    (tmp_path / "raw.json").write_bytes(b"{\n")

    cfg = parse_pipeline_settings(_settings())
    write_json_atomic(
        tmp_path / "run-manifest.json",
        build_run_manifest(
            domain=CLIENT,
            competitors=list(RIVALS3),
            source="ahrefs",
            settings=cfg,
            page_checks=None,
            reference_mode=False,
            run_id="test-import",
        ),
    )
    manifest_before = (tmp_path / "run-manifest.json").read_bytes()

    result = run_pipeline(
        CLIENT,
        list(RIVALS3),
        _settings(),
        outdir=tmp_path,
        source="ahrefs",
        force_from="classify",
    )

    assert result.status is ResultStatus.FAILED
    assert "AHREFS_API_KEY" in (result.error or "")
    assert result.ran == ()
    assert result.skipped == ()
    assert (tmp_path / "run-manifest.json").read_bytes() == manifest_before


def test_zero_budget_is_failed_not_empty_url(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        settings=_settings(client_budget=0),
        stop_after="collect",
    )
    assert result.status is ResultStatus.FAILED
    assert result.failure is not FailureSituation.EMPTY_URL
    assert result.failure is None
    assert not (tmp_path / "raw.json").exists()


def test_negative_traffic_forecast_is_failed_not_zero_mean(tmp_path: Path) -> None:
    _write(
        tmp_path / "raw.json",
        {
            "schema_version": "1.0.0",
            "run_id": "neg-traffic",
            "client": {"domain": CLIENT},
            "competitors": [{"domain": name} for name in RIVALS3],
            "competitor_count": 3,
        },
    )
    _write(
        tmp_path / "classified.json",
        {"schema_version": "1.0.0", "run_id": "neg-traffic", "donors": [], "diagnostics": []},
    )
    _write(
        tmp_path / "analysis.json",
        {
            "schema_version": "1.0.0",
            "run_id": "neg-traffic",
            "competitor_count": 3,
            "forecast_inputs": {
                "client_organic_traffic": -1.0,
                "average_competitor_organic_traffic": 100.0,
                "client_donors": 10.0,
                "average_competitor_donors": 20.0,
            },
        },
    )
    _write(
        tmp_path / "tariffs.json",
        {
            "schema_version": "1.0.0",
            "volume": {"k": 0.62, "D": 10, "L": 16, "N": 12, "G": 0},
            "tariffs": {
                "minimum": {"L": 4},
                "basic": {"L": 8},
                "maximum": {"L": 16},
                "real": {"L": 16},
            },
        },
    )
    result = _run(tmp_path, force_from="forecast", stop_after="forecast")
    assert result.status is ResultStatus.FAILED
    assert result.failure is not FailureSituation.ZERO_COMPETITOR_MEAN
    assert result.failure is None
    assert result.generation_passed is False
    assert not (tmp_path / "forecast.json").exists()


def test_cli_usage_and_empty_domain(tmp_path: Path) -> None:
    from linkscope.pipeline.__main__ import build_parser, main

    parser = build_parser()
    help_text = parser.format_help()
    for flag in (
        "--domain",
        "--competitors",
        "--outdir",
        "--geo",
        "--vertical",
        "--source",
        "--force",
        "--k",
        "--gamma",
        "--page-checks",
        "--check-pages",
        "--fetch-structure",
        "--fetch-rdap",
    ):
        assert flag in help_text
    compact = " ".join(help_text.split())
    assert "defaults to 0" in compact
    assert "--tiers-config" in help_text
    assert "HTTP" in help_text
    assert "ahrefs" in help_text
    code = main(
        [
            "--domain",
            "",
            "--competitors",
            "a.com,b.com,c.com",
            "--outdir",
            str(tmp_path),
            "--geo",
            "tier1",
            "--vertical",
            "standard",
            "--source",
            "fixture",
        ]
    )
    assert code == 1


def test_cli_requires_explicit_source() -> None:
    from linkscope.pipeline.__main__ import build_parser

    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(
            [
                "--domain",
                CLIENT,
                "--outdir",
                "/tmp/not-created-by-parser",
                "--geo",
                "tier1",
                "--vertical",
                "standard",
            ]
        )


def test_cli_happy_path_n3(tmp_path: Path) -> None:
    from linkscope.pipeline.__main__ import main

    code = main(
        [
            "--domain",
            CLIENT,
            "--competitors",
            ",".join(RIVALS3),
            "--outdir",
            str(tmp_path),
            "--geo",
            "tier1",
            "--vertical",
            "standard",
            "--source",
            "fixture",
        ]
    )
    assert code == 0
    assert (tmp_path / "report.xlsx").is_file()
    plan = json.loads((tmp_path / "plan.json").read_text(encoding="utf-8"))
    assert plan["first_month"]["standard"]["rows"]
    for row in plan["first_month"]["standard"]["rows"]:
        assert row["check_status"] == "not_checked"
        assert row["response_code"] is None


def test_cli_page_checks_file_filters_rows(tmp_path: Path) -> None:
    from linkscope.pipeline.__main__ import main

    home = "https://client.example/"
    widgets = "https://client.example/widgets"
    pricing = "https://client.example/pricing"
    guide = "https://client.example/guide"
    stamp = "2026-08-18T00:00:00Z"
    checks = [
        {
            "url": home,
            "response_code": 200,
            "indexable": True,
            "has_redirect": False,
            "checked_at": stamp,
        },
        {
            "url": widgets,
            "response_code": 404,
            "indexable": True,
            "has_redirect": False,
            "checked_at": stamp,
        },
        {
            "url": pricing,
            "response_code": 200,
            "indexable": False,
            "has_redirect": False,
            "checked_at": stamp,
        },
        {
            "url": guide,
            "response_code": 200,
            "indexable": True,
            "has_redirect": False,
            "checked_at": stamp,
        },
    ]
    checks_path = tmp_path / "page_checks.json"
    checks_path.write_text(json.dumps(checks), encoding="utf-8")
    out = tmp_path / "out"
    code = main(
        [
            "--domain",
            CLIENT,
            "--competitors",
            ",".join(RIVALS3),
            "--outdir",
            str(out),
            "--geo",
            "tier1",
            "--vertical",
            "standard",
            "--source",
            "fixture",
            "--page-checks",
            str(checks_path),
        ]
    )
    assert code == 0
    plan = json.loads((out / "plan.json").read_text(encoding="utf-8"))
    rows = plan["first_month"]["standard"]["rows"]
    urls = {row["url"] for row in rows}
    assert widgets not in urls
    assert pricing not in urls
    assert home in urls
    assert guide in urls
    for row in rows:
        if row["url"] in {home, guide}:
            assert row["check_status"] == "passed"
            assert row["response_code"] == 200


def test_cli_check_pages_uses_injected_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from linkscope.modules.pagecheck import FakeTransport, PageResponse
    from linkscope.pipeline.__main__ import main

    html_ok = "<html><head><title>ok</title></head><body>hi</body></html>"
    html_noindex = (
        '<html><head><meta name="robots" content="noindex"></head></html>'
    )
    home = "https://client.example/"
    widgets = "https://client.example/widgets"
    pricing = "https://client.example/pricing"
    guide = "https://client.example/guide"
    created: list[object] = []

    class FakeHttpx:
        def __init__(self, *args: object, **kwargs: object) -> None:
            created.append(self)
            self._inner = FakeTransport(
                {
                    home: html_ok,
                    widgets: html_noindex,
                    pricing: PageResponse(
                        status_code=301,
                        headers={"Location": "https://client.example/new"},
                        body="",
                    ),
                    guide: html_ok,
                }
            )

        def fetch(self, url: str) -> PageResponse:
            return self._inner.fetch(url)

        def close(self) -> None:
            return None

    monkeypatch.setattr("linkscope.modules.pagecheck.HttpxPageTransport", FakeHttpx)
    out = tmp_path / "out"
    code = main(
        [
            "--domain",
            CLIENT,
            "--competitors",
            ",".join(RIVALS3),
            "--outdir",
            str(out),
            "--geo",
            "tier1",
            "--vertical",
            "standard",
            "--source",
            "fixture",
            "--check-pages",
        ]
    )
    assert code == 0
    assert created
    plan = json.loads((out / "plan.json").read_text(encoding="utf-8"))
    urls = {row["url"] for row in plan["first_month"]["standard"]["rows"]}
    assert widgets not in urls
    assert pricing not in urls
    assert home in urls
    assert guide in urls
    for row in plan["first_month"]["standard"]["rows"]:
        assert row["check_status"] == "passed"


def test_cli_fetch_structure_and_rdap_flags_use_injected_transports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from linkscope.fetch import FakeTransport, PageResponse
    from linkscope.pipeline.__main__ import main

    host = CLIENT
    sitemap = (
        '<?xml version="1.0"?><urlset>'
        f"<url><loc>https://{host}/guide</loc></url>"
        "</urlset>"
    )
    rdap_bootstrap = "https://data.iana.org/rdap/dns.json"
    rdap_registry = "https://rdap.registry.example/v1"
    rdap_url = f"{rdap_registry}/domain/{host}"
    structure_made: list[object] = []
    rdap_made: list[object] = []

    class FakeStructure:
        def __init__(self, *args: object, **kwargs: object) -> None:
            structure_made.append(self)
            self._inner = FakeTransport(
                {f"https://{host}/sitemap.xml": sitemap}
            )

        def fetch(self, url: str) -> PageResponse:
            return self._inner.fetch(url)

        def close(self) -> None:
            return None

    class FakeRdap:
        def __init__(self, *args: object, **kwargs: object) -> None:
            rdap_made.append(self)
            self._inner = FakeTransport(
                {
                    rdap_bootstrap: {"services": [[ ["example"], [rdap_registry] ]]},
                    rdap_url: {
                        "events": [
                            {
                                "eventAction": "registration",
                                "eventDate": "2018-01-01T00:00:00Z",
                            }
                        ]
                    }
                }
            )

        def fetch(self, url: str) -> PageResponse:
            return self._inner.fetch(url)

        def close(self) -> None:
            return None

    monkeypatch.setattr(
        "linkscope.modules.structure.HttpxStructureTransport", FakeStructure
    )
    monkeypatch.setattr("linkscope.modules.rdap.HttpxRdapTransport", FakeRdap)
    out = tmp_path / "out"
    code = main(
        [
            "--domain",
            CLIENT,
            "--competitors",
            ",".join(RIVALS3),
            "--outdir",
            str(out),
            "--geo",
            "tier1",
            "--vertical",
            "standard",
            "--source",
            "fixture",
            "--fetch-structure",
            "--fetch-rdap",
            "--stop-after",
            "collect",
        ]
    )
    assert code == 0
    assert structure_made
    assert rdap_made
    raw = json.loads((out / "raw.json").read_text(encoding="utf-8"))
    structure = raw["client"]["site_structure"]
    assert structure["source"] == "sitemap"
    assert structure["available"] is True
    age = raw["client"]["domain_age"]
    assert age["available"] is True
    assert age["source"] == "rdap"
    assert age["registration_date"] == "2018-01-01"


@pytest.mark.parametrize("name", list(REQUIRED_RAISE_SITES))
def test_required_raise_site_has_a_dedicated_path(name: str) -> None:
    """Every code in brief 2.8 must be reachable; tests above prove the facts."""
    assert name in REQUIRED_RAISE_SITES
    if name in DiagnosticCode.__members__:
        assert DiagnosticCode[name] is DiagnosticCode(name)
    else:
        assert name in ResultStatus.__members__


def test_pipeline_records_exactly_one_preflight_event_in_run_json(tmp_path: Path) -> None:
    out = tmp_path / "run_preflight_test"
    result = run_pipeline(
        domain=CLIENT,
        competitors=RIVALS3,
        outdir=out,
        settings={"geo": "tier1", "vertical": "standard", "currency": "USD"},
        source=FixtureSource(),
        stop_after="collect",
    )
    assert result.status is not ResultStatus.FAILED
    run_doc = json.loads((out / "run.json").read_text(encoding="utf-8"))
    records = run_doc.get("log", {}).get("records", [])
    preflight_records = [r for r in records if r.get("event") == "preflight"]
    assert len(preflight_records) == 1
    p = preflight_records[0]
    assert p["allowed"] is True
    assert p["reason"] == "ok"
    assert p["effective_remaining"] is not None
    assert p["estimated_needed_units"] is not None
    # Ensure no external_call record was logged for preflight
    external_calls = [r for r in records if r.get("event") == "external_call"]
    assert not any(c.get("endpoint") == "preflight" for c in external_calls)


def test_pipeline_refusal_persists_exactly_one_preflight_event_in_run_json_e2e(tmp_path: Path) -> None:
    out = tmp_path / "run_preflight_refusal_test"
    result = run_pipeline(
        domain=CLIENT,
        competitors=RIVALS3,
        outdir=out,
        settings={"geo": "tier1", "vertical": "standard", "currency": "USD", "remaining_units": 1000},
        source=FixtureSource(),
        stop_after="collect",
    )
    assert result.status is ResultStatus.FAILED
    assert "preflight" in str(result.error) or "insufficient" in str(result.error) or result.ran == ()
    run_doc = json.loads((out / "run.json").read_text(encoding="utf-8"))
    records = run_doc.get("log", {}).get("records", [])
    preflight_records = [r for r in records if r.get("event") == "preflight"]
    assert len(preflight_records) == 1
    p = preflight_records[0]
    assert p["allowed"] is False
    assert p["reason"] == "insufficient_after_dept"
    assert p["operator_ceiling"] == 1000
    assert p["effective_remaining"] == 1000
    assert p["estimated_needed_units"] == 6650


def test_pipeline_run_telemetry_isolation_and_redaction(tmp_path: Path) -> None:
    """E4: verify pipeline execution strips forbidden headers and persists allowlisted vendor headers."""
    from datetime import date
    from linkscope.sources.ahrefs import AhrefsSource
    from tests.offline_ahrefs import DUMMY_API_KEY, FakeTransport

    transport = FakeTransport.for_case("healthy")
    transport.override(
        "GET",
        "/v3/site-explorer/domain-rating",
        body={"domain_rating": {"domain_rating": 42.0}},
        headers={
            "X-Api-Units-Cost-Total-Actual": "50",
            "X-Api-Units-Cost-Total": "50",
            "X-Api-Rows": "1",
            "X-Api-Cache": "hit",
            "Authorization": "Bearer secret-leaked",
            "X-Custom-Header": "custom-val",
        },
    )
    source = AhrefsSource(
        transport=transport,
        api_key=DUMMY_API_KEY,
        retries=0,
        sleep=lambda _s: None,
        today=date(2026, 8, 17),
    )
    settings = _settings(preflight_unknown="skip")

    result = _run(
        tmp_path / "run_telemetry_test",
        source=source,
        settings=settings,
        stop_after="collect",
    )
    assert result.status is not ResultStatus.FAILED

    run_doc = json.loads((tmp_path / "run_telemetry_test" / "run.json").read_text(encoding="utf-8"))
    records = run_doc.get("log", {}).get("records", [])
    ext_calls = [r for r in records if r.get("event") == "external_call"]
    assert len(ext_calls) > 0

    allowlisted = frozenset({
        "x-api-units-cost-total-actual",
        "x-api-units-cost-total",
        "x-api-rows",
        "x-api-cache",
    })

    # Discriminator: at least one external_call must actually carry a
    # non-empty allowlisted vendor header mapping, including the cache hit.
    # If header capture were removed from production code this would fail.
    calls_with_headers = [call for call in ext_calls if call.get("headers")]
    assert len(calls_with_headers) > 0
    assert any(
        call["headers"].get("x-api-cache") == "hit" for call in calls_with_headers
    )

    numeric_headers = {
        "x-api-units-cost-total-actual",
        "x-api-units-cost-total",
        "x-api-rows",
    }

    for call in ext_calls:
        h = call.get("headers", {})
        assert "Authorization" not in h
        assert "authorization" not in h
        assert "X-Custom-Header" not in h
        assert "x-custom-header" not in h
        if h:
            assert set(h.keys()).issubset(allowlisted)
            for key, val in h.items():
                if key in numeric_headers:
                    assert isinstance(val, int) and not isinstance(val, bool)
                    assert val >= 0
                elif key == "x-api-cache":
                    assert val in {"hit", "miss", "no_cache"}


# --- exact non-spam row budget: launch identity and source wiring ----------

def test_exact_nonspam_budget_absent_leaves_manifest_identity_untouched(
    tmp_path: Path,
) -> None:
    """Disabled is the default and must not perturb an existing run identity."""
    cfg = parse_pipeline_settings(_settings())
    assert cfg.exact_nonspam_row_budget == 0
    assert "exact_nonspam_row_budget" not in cfg.collect_mapping()
    baseline = build_run_manifest(
        domain=CLIENT,
        competitors=list(RIVALS3),
        source="ahrefs",
        settings=cfg,
        page_checks=None,
        reference_mode=False,
        run_id="identity",
    )
    explicit_zero = build_run_manifest(
        domain=CLIENT,
        competitors=list(RIVALS3),
        source="ahrefs",
        settings=parse_pipeline_settings(_settings(exact_nonspam_row_budget=0)),
        page_checks=None,
        reference_mode=False,
        run_id="identity",
    )
    assert explicit_zero["fingerprint"] == baseline["fingerprint"]


def test_exact_nonspam_budget_is_bound_into_manifest_identity() -> None:
    cfg = parse_pipeline_settings(_settings(exact_nonspam_row_budget=12000))
    assert cfg.collect_mapping()["exact_nonspam_row_budget"] == 12000
    manifest = build_run_manifest(
        domain=CLIENT,
        competitors=list(RIVALS3),
        source="ahrefs",
        settings=cfg,
        page_checks=None,
        reference_mode=False,
        run_id="identity",
    )
    collect_settings = manifest["input"]["settings"]["collect"]
    assert collect_settings["exact_nonspam_row_budget"] == 12000
    disabled = build_run_manifest(
        domain=CLIENT,
        competitors=list(RIVALS3),
        source="ahrefs",
        settings=parse_pipeline_settings(_settings()),
        page_checks=None,
        reference_mode=False,
        run_id="identity",
    )
    # A different acquisition scope is a different run, not a resumable one.
    assert manifest["fingerprint"] != disabled["fingerprint"]


def test_exact_nonspam_budget_reaches_live_source_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from linkscope.pipeline import runner as runner_module

    built: list[dict[str, object]] = []

    class _Spy:
        def __init__(self, *_args: object, **kwargs: object) -> None:
            built.append(dict(kwargs))

    monkeypatch.setattr("linkscope.sources.ahrefs.AhrefsSource", _Spy)
    runner_module.resolve_source("ahrefs", exact_nonspam_row_budget=12000)
    runner_module.resolve_source("ahrefs")
    enabled, disabled = built
    assert enabled == {"exact_nonspam_row_budget": 12000}
    # Disabled constructs the source exactly as it always has: no kwargs, so
    # the request graph, estimate and identity of an ordinary run are intact.
    assert disabled == {}


def test_exact_nonspam_budget_rejects_a_negative_value() -> None:
    with pytest.raises(PipelineError):
        parse_pipeline_settings(_settings(exact_nonspam_row_budget=-1))


@pytest.mark.parametrize("value", [1.5, "1.5", float("nan"), float("inf")])
def test_exact_nonspam_budget_rejects_non_integral_values(value: object) -> None:
    with pytest.raises(PipelineError, match="must be an integer"):
        parse_pipeline_settings(_settings(exact_nonspam_row_budget=value))


def test_cli_exposes_the_exact_nonspam_row_budget() -> None:
    from linkscope.pipeline.__main__ import build_parser

    args = build_parser().parse_args(
        [
            "--domain", CLIENT,
            "--outdir", "/tmp/unused",
            "--geo", "tier1",
            "--vertical", "standard",
            "--source", "ahrefs",
            "--exact-nonspam-row-budget", "12000",
        ]
    )
    assert args.exact_nonspam_row_budget == 12000
    default = build_parser().parse_args(
        [
            "--domain", CLIENT,
            "--outdir", "/tmp/unused",
            "--geo", "tier1",
            "--vertical", "standard",
            "--source", "fixture",
        ]
    )
    assert default.exact_nonspam_row_budget is None
