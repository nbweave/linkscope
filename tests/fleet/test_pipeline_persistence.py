"""Failure-path tests for pipeline persistence boundaries."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from linkscope.pipeline.io import (
    cleanup_tmp_files,
    is_failed_envelope,
    is_valid_json_file,
    is_valid_stage_json,
    is_valid_xlsx_file,
    write_json_atomic,
)
from linkscope.pipeline.logging import RunLog
from linkscope.pipeline.manifest import ManifestMismatchError, ensure_run_manifest


def test_write_json_atomic_replacement_failure_preserves_target_and_cleans_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "run.json"
    target.write_text('{"version": "old"}\n', encoding="utf-8")

    original_replace = Path.replace

    def fail_replacement(self: Path, destination: Path) -> Path:
        if self == target.with_name(target.name + ".tmp"):
            raise OSError("injected replacement failure")
        return original_replace(self, destination)

    monkeypatch.setattr(Path, "replace", fail_replacement)

    with pytest.raises(OSError, match="injected replacement failure"):
        write_json_atomic(target, {"version": "new"})

    assert json.loads(target.read_text(encoding="utf-8")) == {"version": "old"}
    assert not target.with_name(target.name + ".tmp").exists()


@pytest.mark.parametrize(
    "hashes", [pytest.param(None, id="absent"), pytest.param([], id="non_mapping")]
)
def test_ensure_run_manifest_fails_closed_for_mismatched_fingerprint_hashes(
    tmp_path: Path, hashes: object
) -> None:
    existing: dict[str, object] = {"fingerprint": "old-fingerprint"}
    if hashes is not None:
        existing["hashes"] = hashes
    manifest = tmp_path / "run-manifest.json"
    manifest.write_text(json.dumps(existing), encoding="utf-8")

    expected = {"fingerprint": "new-fingerprint", "hashes": {"code_sha256": "new"}}
    with pytest.raises(ManifestMismatchError, match="run manifest mismatch"):
        ensure_run_manifest(tmp_path, expected, force=False)

    assert json.loads(manifest.read_text(encoding="utf-8")) == existing


def test_run_log_module_finish_without_start_uses_zero_baseline() -> None:
    log = RunLog(
        run_id="run-1",
        clock=lambda: 42.0,
        now=lambda: "2026-08-21T00:00:00+00:00",
    )

    finish = log.module_finish("analysis", objects_processed=3)

    assert finish["duration_s"] == 0.0
    assert finish["units"] == 0


def test_is_failed_envelope_fail_closed() -> None:
    """Any mapping with status FAILED is a failed envelope, including extra fields."""
    assert is_failed_envelope("not-a-dict") is False
    assert is_failed_envelope(["FAILED"]) is False
    assert is_failed_envelope({"status": "SUCCESS"}) is False
    assert is_failed_envelope({"status": "FAILED"}) is True
    assert is_failed_envelope({"status": "FAILED", "client": {}}) is True


def test_collect_shaped_failed_envelope_is_not_a_successful_stage(
    tmp_path: Path,
) -> None:
    """A collect-shaped FAILED document must not resume as raw.json."""
    failed_collect = {
        "status": "FAILED",
        "error": "collection failed",
        "run_id": "run-1",
        "client": {"domain": "client.example"},
        "competitors": ["rival.example"],
        "diagnostics": [{"code": "API_PARTIAL_DATA"}],
    }
    successful_collect = {
        "client": {"domain": "client.example"},
        "competitors": ["rival.example"],
    }

    assert is_failed_envelope(failed_collect) is True
    failed_path = tmp_path / "failed-raw.json"
    write_json_atomic(failed_path, failed_collect)
    assert is_valid_json_file(failed_path) is False
    assert is_valid_stage_json(failed_path, "collect") is False

    success_path = tmp_path / "raw.json"
    write_json_atomic(success_path, successful_collect)
    assert is_valid_json_file(success_path) is True
    assert is_valid_stage_json(success_path, "collect") is True


def test_is_valid_json_file_fail_closed(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    assert is_valid_json_file(missing) is False

    empty = tmp_path / "empty.json"
    empty.write_text("", encoding="utf-8")
    assert is_valid_json_file(empty) is False

    malformed = tmp_path / "malformed.json"
    malformed.write_text("{", encoding="utf-8")
    assert is_valid_json_file(malformed) is False

    array_file = tmp_path / "array.json"
    array_file.write_text("[1, 2]\n", encoding="utf-8")
    assert is_valid_json_file(array_file) is False

    failed = tmp_path / "failed.json"
    failed.write_text(json.dumps({"status": "FAILED"}), encoding="utf-8")
    assert is_valid_json_file(failed) is False


def test_is_valid_xlsx_file_rejects_non_zip_bytes(tmp_path: Path) -> None:
    fake = tmp_path / "not-a-workbook.xlsx"
    fake.write_bytes(b"x" * 40)
    assert is_valid_xlsx_file(fake) is False


def test_cleanup_tmp_files_non_directory_does_not_raise(tmp_path: Path) -> None:
    not_a_dir = tmp_path / "plain-file.txt"
    not_a_dir.write_text("content\n", encoding="utf-8")
    cleanup_tmp_files(not_a_dir)
    assert not_a_dir.is_file()
    assert not_a_dir.read_text(encoding="utf-8") == "content\n"


def test_preflight_evidence_is_persisted_in_run_log() -> None:
    log = RunLog(run_id="test-run")
    log.record_preflight(
        allowed=True,
        reason="ok",
        observed_workspace_remaining=500000,
        observed_api_key_remaining=45000,
        effective_remaining=45000,
        estimated_needed_units=6650,
        dept_daily_use=0.0,
        gate_message="Preflight approved",
    )
    records = log.records()
    preflight_records = [r for r in records if r.get("event") == "preflight"]
    assert len(preflight_records) == 1
    p = preflight_records[0]
    assert p["allowed"] is True
    assert p["reason"] == "ok"
    assert p["effective_remaining"] == 45000
    assert p["estimated_needed_units"] == 6650
    assert p["message"] == "Preflight approved"


def test_run_collect_translates_call_log_preflight_and_failed_http_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from typing import Any
    from linkscope.collect.models import CollectResult
    from linkscope.pipeline.logging import RunLog
    from linkscope.pipeline.settings import PipelineSettings
    from linkscope.pipeline.diagnostics import DiagnosticCollector
    from linkscope.pipeline.status import ResultStatus
    from linkscope.pipeline.steps import run_collect

    log = RunLog(run_id="test-run")
    collector = DiagnosticCollector()
    dest = tmp_path / "raw.json"

    class FakeLedgerEntry:
        def to_dict(self) -> dict:
            return {"endpoint": "domain-rating", "measured_units": 25}

    class FakeSource:
        def __init__(self) -> None:
            self.ledger: list[Any] = []

    src = FakeSource()

    fake_result = CollectResult(
        status=ResultStatus.SUCCESS_WITH_WARNINGS,
        document={"client": {"domain": "client.example"}, "competitors": []},
        diagnostics=[],
        call_log=[
            {
                "kind": "preflight",
                "allowed": True,
                "reason": "ok",
                "message": "Approved",
                "operator_ceiling": 50000,
                "measured": 44900,
                "effective": 44900,
                "needed": 6650,
                "dept_daily_use": 0.0,
                "unknown": False,
                "skipped": False,
            },
            {
                "subject": "client.example",
                "call": "anchors",
                "status_code": 400,
                "units": 0,
                "error": "Bad request",
            },
        ],
    )

    def mock_collect(*_args: Any, **_kwargs: Any) -> CollectResult:
        src.ledger.append(FakeLedgerEntry())
        return fake_result

    monkeypatch.setattr("linkscope.pipeline.steps.collect", mock_collect)

    run_collect(
        domain="client.example",
        competitors=None,
        cfg=PipelineSettings(geo="tier1", vertical="standard", currency="USD"),
        source=src,
        dest=dest,
        log=log,
        collector=collector,
        run_id="test-run",
    )

    records = log.records()
    preflight_records = [r for r in records if r.get("event") == "preflight"]
    assert len(preflight_records) == 1
    assert preflight_records[0]["effective_remaining"] == 44900
    assert preflight_records[0]["estimated_needed_units"] == 6650

    external_calls = [r for r in records if r.get("event") == "external_call"]
    assert len(external_calls) == 2
    # 1. charged domain-rating call from ledger
    assert external_calls[0]["endpoint"] == "domain-rating"
    assert external_calls[0]["units"] == 25
    # 2. uncharged failed anchors 400 call from call_log
    assert external_calls[1]["endpoint"] == "anchors"
    assert external_calls[1]["status_code"] == 400
    assert external_calls[1]["units"] == 0
    assert "Bad request" in str(external_calls[1]["error"])
    assert log.units_spent == 25


def test_explicit_unknown_effective_is_not_replaced_by_remaining_after_dept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typing import Any

    from linkscope.collect.models import CollectResult
    from linkscope.pipeline.diagnostics import DiagnosticCollector
    from linkscope.pipeline.logging import RunLog
    from linkscope.pipeline.settings import PipelineSettings
    from linkscope.pipeline.status import ResultStatus
    from linkscope.pipeline.steps import run_collect

    result = CollectResult(
        status=ResultStatus.SUCCESS,
        document={"client": {"domain": "client.example"}, "competitors": []},
        call_log=[
            {
                "kind": "preflight",
                "allowed": True,
                "reason": "ok",
                "effective": None,
                "remaining_after_dept": 44_800,
            }
        ],
    )

    def fake_collect(*_args: Any, **_kwargs: Any) -> CollectResult:
        return result

    monkeypatch.setattr("linkscope.pipeline.steps.collect", fake_collect)
    log = RunLog(run_id="test-run")
    run_collect(
        domain="client.example",
        competitors=None,
        cfg=PipelineSettings(geo="tier1", vertical="standard", currency="USD"),
        source=object(),
        dest=tmp_path / "raw.json",
        run_id="test-run",
        log=log,
        collector=DiagnosticCollector(),
    )

    rows = [row for row in log.records() if row.get("event") == "preflight"]
    assert len(rows) == 1
    assert rows[0]["effective_remaining"] is None


def test_pipeline_persistence_external_call_headers_allowlist(
    tmp_path: Path,
) -> None:
    from typing import Any
    from linkscope.pipeline.diagnostics import DiagnosticCollector
    from linkscope.pipeline.steps import run_collect
    from linkscope.sources.ahrefs import AhrefsSource
    from tests.offline_ahrefs import DUMMY_API_KEY, FakeTransport

    allowlisted = frozenset({
        "x-api-units-cost-total-actual",
        "x-api-units-cost-total",
        "x-api-rows",
        "x-api-cache",
    })

    class HeaderInjectingTransport:
        supports_concurrent_requests = True

        def __init__(self) -> None:
            self.inner = FakeTransport.for_case("healthy")

        def request(self, method: str, path: str, **kwargs: Any) -> Any:
            resp = self.inner.request(method, path, **kwargs)
            resp.headers.update({
                "X-Api-Units-Cost-Total-Actual": "50",
                "X-Api-Units-Cost-Total": "50",
                "X-Api-Rows": "1",
                "X-Api-Cache": "hit",
                "Authorization": "Bearer sensitive-token-xyz",
                "Set-Cookie": "session=secret",
                "Server": "cloudflare",
                "CF-RAY": "123456",
                "X-Debug-Key": "leak-test",
            })
            return resp

    from datetime import date

    src = AhrefsSource(
        transport=HeaderInjectingTransport(),
        api_key=DUMMY_API_KEY,
        today=date(2026, 8, 17),
        sleep=lambda _s: None,
    )
    log = RunLog(run_id="persistence-test")
    dest = tmp_path / "raw.json"
    collector = DiagnosticCollector()

    from linkscope.pipeline.settings import parse_pipeline_settings

    cfg = parse_pipeline_settings({
        "geo": "tier1",
        "vertical": "standard",
        "currency": "USD",
        "country_code": "US",
        "backlink_sample_limit": 100,
        "top_pages_limit": 25,
        "organic_keywords_limit": 25,
        "preflight_unknown": "skip",
    })

    run_collect(
        domain="client.example",
        competitors=["rival-a.example", "rival-b.example", "rival-c.example"],
        cfg=cfg,
        source=src,
        dest=dest,
        log=log,
        collector=collector,
        run_id="persistence-test",
    )

    records = log.records()
    ext_calls = [r for r in records if r.get("event") == "external_call"]
    assert len(ext_calls) > 0

    # Discriminator: at least one external_call must actually carry a
    # non-empty allowlisted vendor header mapping. If header capture were
    # removed from production code this would fail.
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
        call_headers = call.get("headers", {})
        if not call_headers:
            continue
        lower_keys = {k.lower() for k in call_headers}
        # 1. No leaked sensitive or arbitrary headers
        assert not any(
            forbidden in lower_keys
            for forbidden in {
                "authorization",
                "bearer",
                "cookie",
                "set-cookie",
                "x-debug-key",
                "server",
                "cf-ray",
            }
        )
        # 2. Strict subset of allowlist
        assert lower_keys.issubset(allowlisted), f"Unexpected headers persisted: {lower_keys - allowlisted}"
        # 3. Numeric headers are non-negative integers; cache is the enum
        for key, val in call_headers.items():
            if key in numeric_headers:
                assert isinstance(val, int) and not isinstance(val, bool)
                assert val >= 0
            elif key == "x-api-cache":
                assert val in {"hit", "miss", "no_cache"}
