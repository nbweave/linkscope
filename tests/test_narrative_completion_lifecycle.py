# -*- coding: utf-8 -*-
"""Wave13 completion lifecycle regressions. Authored, not executed in cloud.

All source fixtures are offline. The integration cases deliberately drive the
CLI and generate workbooks only when local Codex / the independent reviewer
executes this file. Degradation enters through collection, never edited derived
analysis/forecast documents. The shared socket guard blocks network access.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any, Iterator

import openpyxl
import pytest

from linkscope.narrative.cli import main as narrative_main
from linkscope.narrative.errors import (
    NarrativeDeadlineExceeded,
    NarrativeError,
    StaleNarrativeError,
)
from linkscope.narrative.evidence import facts_by_id
from linkscope.narrative.protocol import (
    finalize_handoff,
    generate_handoff,
    prepare_handoff,
    remaining_deadline,
    validate_handoff,
)
from linkscope.narrative.providers import FakeNarrativeProvider
from linkscope.pipeline import runner
from linkscope.pipeline.__main__ import main as pipeline_main
from linkscope.pipeline._run_start import RUN_START_NAME, require_run_start, write_run_start
from linkscope.pipeline.deadline import RunDeadline
from linkscope.pipeline.diagnostics import FAILED_OPERATOR_MESSAGE
from linkscope.pipeline.report_binding import UPSTREAM_JSON_NAMES, is_valid_bound_report
from linkscope.sources.base import OrganicMetrics
from linkscope.sources.fixture import FixtureSource
from tests.offline_ahrefs.socket_block import block_sockets
from tests.test_narrative_protocol import _Clock, _write_legacy_start, _write_stages


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _dump(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _args(outdir: Path, handoff: Path | None) -> list[str]:
    # Explicit synthetic operator input, not amounts extracted from tariffs.json.
    targets = outdir / "operator-targets.json"
    _dump(targets, {
        "starter": "500", "standard": "550.00", "growth": "600.00", "scale": "638.50",
    })
    args = [
        "--domain", "client.example",
        "--geo", "tier1",
        "--vertical", "standard",
        "--source", "fixture",
        "--outdir", str(outdir),
        "--competitors", "rival-a.example,rival-b.example,rival-c.example",
        "--tariff-targets", str(targets),
    ]
    if handoff is not None:
        args += ["--narrative-handoff", str(handoff)]
    return args


def _no_source(*_args: object, **_kwargs: object) -> Any:
    raise AssertionError("source construction is forbidden during saved continuation")


def _no_upstream_work(*_args: object, **_kwargs: object) -> Any:
    raise AssertionError("upstream execution is forbidden after narrative generation")


def _forbid_upstream_work(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "resolve_source", _no_source)
    monkeypatch.setattr("linkscope.sources.ahrefs.AhrefsSource.__init__", _no_source)
    for name in (
        "run_collect", "run_classify", "run_analyze", "run_tariffs",
        "run_forecast_stage", "run_plan",
    ):
        monkeypatch.setattr(runner, name, _no_upstream_work)


def test_standalone_prepare_does_not_guess_start_from_stage_timestamps(tmp_path: Path) -> None:
    _write_stages(tmp_path)
    with pytest.raises(NarrativeError, match="missing run-start.json"):
        prepare_handoff(tmp_path, tmp_path / "handoff", run_id="test", provider="fake")
    assert not (tmp_path / RUN_START_NAME).exists()


def test_persisted_start_wins_over_explicit_reprepare_time(tmp_path: Path) -> None:
    _write_stages(tmp_path)
    start = _write_legacy_start(tmp_path)
    handoff = tmp_path / "handoff"
    prepare_handoff(
        tmp_path, handoff, run_id="test", provider="fake", run_started_unix=1280.0
    )
    identity = _load(handoff / "identity.json")
    assert identity["invocation_id"] == start["invocation_id"]
    assert identity["deadline_source"] == "run_start_record"
    assert identity["started_unix"] == 1000.0
    assert remaining_deadline(identity, now=1280.0) == 20.0


def test_fresh_invocation_cannot_refresh_old_handoff_even_with_same_run_id(
    tmp_path: Path,
) -> None:
    _write_stages(tmp_path)
    handoff = tmp_path / "old-handoff"
    prepare_handoff(
        tmp_path, handoff, run_id="test", provider="fake", run_started_unix=1000.0
    )
    generate_handoff(handoff, provider="fake", clock=_Clock(1001))
    original_identity = (handoff / "identity.json").read_bytes()
    original_usage = (handoff / "usage.json").read_bytes()
    fresh_start = write_run_start(tmp_path, 2000.0)
    with pytest.raises(StaleNarrativeError, match="invocation"):
        prepare_handoff(
            tmp_path, handoff, run_id="test", provider="fake", run_started_unix=2000.0
        )
    with pytest.raises(StaleNarrativeError, match="invocation"):
        finalize_handoff(tmp_path, handoff, clock=_Clock(1002))
    assert (handoff / "identity.json").read_bytes() == original_identity
    assert (handoff / "usage.json").read_bytes() == original_usage
    new_handoff = tmp_path / "fresh-handoff"
    prepare_handoff(tmp_path, new_handoff, run_id="test", provider="fake")
    fresh_identity = _load(new_handoff / "identity.json")
    assert fresh_identity["clock_version"] == "2.0.0"
    assert fresh_identity["deadline_unix"] is None
    assert fresh_identity["started_unix"] == 2000.0
    assert fresh_identity["invocation_id"] == fresh_start["invocation_id"]
    assert not (tmp_path / "narrative.json").exists()


@pytest.mark.parametrize("operation", [validate_handoff, finalize_handoff])
def test_expired_acceptance_refuses_without_resetting_identity_or_usage(
    tmp_path: Path, operation: Any
) -> None:
    _write_stages(tmp_path)
    _write_legacy_start(tmp_path)
    handoff = tmp_path / "handoff"
    prepare_handoff(
        tmp_path, handoff, run_id="test", provider="fake", run_started_unix=1000.0
    )
    generate_handoff(handoff, provider="fake", clock=_Clock(1001))
    before = {name: (handoff / name).read_bytes() for name in ("identity.json", "usage.json")}
    with pytest.raises(NarrativeDeadlineExceeded):
        if operation is finalize_handoff:
            operation(tmp_path, handoff, clock=_Clock(1300))
        else:
            operation(handoff, clock=_Clock(1300))
    assert all((handoff / name).read_bytes() == value for name, value in before.items())
    assert not (tmp_path / "narrative.json").exists()


def test_corrupt_clock_record_has_no_now_fallback(tmp_path: Path) -> None:
    _write_stages(tmp_path)
    path = tmp_path / RUN_START_NAME
    path.write_text('{"started_unix": 1000}', encoding="utf-8")
    with pytest.raises(NarrativeError, match="malformed"):
        prepare_handoff(
            tmp_path, tmp_path / "handoff", run_id="test", provider="fake",
            run_started_unix=2000.0,
        )
    assert path.read_text(encoding="utf-8") == '{"started_unix": 1000}'


def test_failed_provider_calls_exhaust_shared_attempt_budget(tmp_path: Path) -> None:
    class RefusingProvider:
        model = "offline-refusal"
        calls = 0

        def generate(self, *_args: Any, **_kwargs: Any) -> Any:
            self.calls += 1
            raise NarrativeError("refused")

    _write_stages(tmp_path)
    handoff = tmp_path / "handoff"
    prepare_handoff(
        tmp_path, handoff, run_id="test", provider="fake", run_started_unix=1000.0
    )
    provider = RefusingProvider()
    with pytest.raises(NarrativeError, match="refused"):
        generate_handoff(handoff, provider=provider, clock=_Clock(1001))
    assert provider.calls == 2
    assert _load(handoff / "usage.json")["attempts"] == 2
    assert _load(handoff / "usage.json")["elapsed_seconds"] == 8.0
    with pytest.raises(NarrativeError):
        generate_handoff(handoff, provider=provider, clock=_Clock(1002))
    assert provider.calls == 2


class _InvocationClock:
    # The positive continuation writes XLSX: keep its ZIP timestamps representable.
    wall = 1_700_000_000.0
    mono = 0.0

    def advance(self, seconds: float) -> None:
        self.wall += seconds
        self.mono += seconds


def _install_clock(monkeypatch: pytest.MonkeyPatch, *, legacy: bool = False) -> _InvocationClock:
    clock = _InvocationClock()
    monkeypatch.setattr(time, "time", lambda: clock.wall)
    monkeypatch.setattr(runner, "RunDeadline", lambda: RunDeadline(clock=lambda: clock.mono, duration=300.0 if legacy else None))
    return clock


@pytest.mark.parametrize("expire", [False, True], ids=["valid-continuation", "deadline-expired"])
def test_collection_and_classification_time_remains_charged_across_cli_processes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    expire: bool,
) -> None:
    clock = _install_clock(monkeypatch, legacy=True)
    from linkscope.pipeline import _admission
    actual_write_start = _admission.write_run_start

    def legacy_test_start(outdir: Path, started_unix: float) -> dict[str, Any]:
        actual = actual_write_start(outdir, started_unix)
        return _write_legacy_start(outdir, actual["started_unix"], invocation_id=actual["invocation_id"])

    # Only this historical CLI control supplies v1 before admission consumes it.
    monkeypatch.setattr(_admission, "write_run_start", legacy_test_start)
    started = clock.wall
    collect = runner.run_collect
    classify = runner.run_classify

    def slow_collect(**kwargs: Any) -> Any:
        # This record must already exist BEFORE collection even begins.
        assert require_run_start(tmp_path)["started_unix"] == started
        result = collect(**kwargs)
        clock.advance(260.0)
        return result

    def slow_classify(**kwargs: Any) -> Any:
        result = classify(**kwargs)
        clock.advance(20.0)
        return result

    monkeypatch.setattr(runner, "run_collect", slow_collect)
    monkeypatch.setattr(runner, "run_classify", slow_classify)
    handoff = tmp_path / "custom-handoff"
    args = _args(tmp_path, handoff)
    assert pipeline_main([*args, "--stop-after", "plan"]) == 0
    capsys.readouterr()
    assert narrative_main(
        ["prepare", "--outdir", str(tmp_path), "--handoff", str(handoff), "--provider", "fake"]
    ) == 0
    identity = _load(handoff / "identity.json")
    assert clock.wall == started + 280.0
    assert identity["started_unix"] == started
    assert remaining_deadline(identity, now=clock.wall) == 20.0
    assert narrative_main(["generate", "--handoff", str(handoff), "--provider", "fake"]) == 0
    before = (tmp_path / RUN_START_NAME).read_bytes()
    upstreams = {name: (tmp_path / name).read_bytes() for name in UPSTREAM_JSON_NAMES}
    handoff_before = {
        name: (handoff / name).read_bytes() for name in ("identity.json", "usage.json")
    }
    report_remaining: list[float] = []
    report = runner.run_report

    def observe_report(**kwargs: Any) -> Any:
        active = runner.current_deadline()
        assert active is not None
        report_remaining.append(active.remaining())
        return report(**kwargs)

    _forbid_upstream_work(monkeypatch)
    monkeypatch.setattr(runner, "run_report", observe_report)
    if expire:
        clock.advance(20.0)
    capsys.readouterr()
    code = pipeline_main(
        [*args, "--rebuild-saved", "--force-from", "report", "--narrative", "fake"]
    )
    lines = capsys.readouterr().out.splitlines()
    # A failed PipelineResult has a JSON result line AND an operator diagnostic.
    payload = json.loads(lines[0])
    assert (tmp_path / RUN_START_NAME).read_bytes() == before
    assert all((tmp_path / name).read_bytes() == data for name, data in upstreams.items())
    assert (handoff / "identity.json").read_bytes() == handoff_before["identity.json"]
    if expire:
        assert code == 1
        assert payload["status"] == "FAILED"
        assert payload["error"] == "run deadline exceeded at narrative:before-resume"
        assert payload["ran"] == []
        assert report_remaining == []
        assert lines[1:] == [FAILED_OPERATOR_MESSAGE]
        assert (handoff / "usage.json").read_bytes() == handoff_before["usage.json"]
        assert not (tmp_path / "narrative.json").exists()
        assert not (tmp_path / "report.xlsx").exists()
        assert not (tmp_path / "report-binding.json").exists()
    else:
        # Identical valid targets and artifacts reach report with only 20s left.
        # An unrelated tariff/admission failure cannot satisfy the expiry test.
        assert code == 0
        assert payload["error"] is None
        assert payload["ran"] == ["report"]
        assert report_remaining == [pytest.approx(20.0)]
        assert "narrative" in _load(tmp_path / "report-binding.json")
        assert is_valid_bound_report(tmp_path / "report.xlsx")


def test_fresh_saved_rebuild_uses_new_start_but_rejects_old_handoff(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _install_clock(monkeypatch)
    old_handoff = tmp_path / "old-handoff"
    args = _args(tmp_path, old_handoff)
    assert pipeline_main([*args, "--stop-after", "plan"]) == 0
    capsys.readouterr()
    prepare_handoff(tmp_path, old_handoff, run_id="", provider="fake")
    raw_before = (tmp_path / "raw.json").read_bytes()
    old_start = require_run_start(tmp_path)
    old_identity = (old_handoff / "identity.json").read_bytes()
    clock.advance(5000.0)
    monkeypatch.setattr(runner, "resolve_source", _no_source)
    assert pipeline_main([*args, "--rebuild-saved", "--stop-after", "plan"]) == 0
    capsys.readouterr()
    new_start = require_run_start(tmp_path)
    assert new_start["started_unix"] == old_start["started_unix"] + 5000.0
    assert new_start["invocation_id"] != old_start["invocation_id"]
    assert (tmp_path / "raw.json").read_bytes() == raw_before
    # Fresh stage identities may be rejected before the invocation-token check.
    with pytest.raises(
        StaleNarrativeError,
        match="stale run_id on prepare|stale evidence_sha256 on prepare|handoff invocation",
    ):
        prepare_handoff(tmp_path, old_handoff, run_id="", provider="fake")
    assert (old_handoff / "identity.json").read_bytes() == old_identity
    new_handoff = tmp_path / "new-handoff"
    prepare_handoff(tmp_path, new_handoff, run_id="", provider="fake")
    fresh_identity = _load(new_handoff / "identity.json")
    assert fresh_identity["clock_version"] == "2.0.0"
    assert fresh_identity["deadline_unix"] is None
    assert fresh_identity["started_unix"] == new_start["started_unix"]
    assert fresh_identity["invocation_id"] == new_start["invocation_id"]


class _ZeroTrafficFixture(FixtureSource):
    """Coherent degraded raw input: observed zero, not a forged derived ratio."""

    def organic_metrics(
        self, target: str, *, on: date | str | None = None
    ) -> OrganicMetrics:
        result = super().organic_metrics(target, on=on)
        return replace(result, org_traffic=0) if result.target == "client.example" else result


def _numeric_workbook(path: Path) -> tuple[list[str], dict[tuple[str, str], Any]]:
    workbook = openpyxl.load_workbook(path, data_only=False)
    try:
        cells = {
            (sheet.title, cell.coordinate): (cell.data_type, cell.value)
            for sheet in workbook
            for row in sheet.iter_rows()
            for cell in row
            if cell.data_type == "f" or (
                isinstance(cell.value, (int, float)) and not isinstance(cell.value, bool)
            )
        }
        return workbook.sheetnames, cells
    finally:
        workbook.close()


@pytest.mark.parametrize("degraded", [False, True], ids=["normal", "zero-traffic"])
@pytest.mark.parametrize("custom_handoff", [False, True], ids=["default-folder", "custom-folder"])
@pytest.mark.parametrize("provider", ["fake", "host"])
def test_cli_handoff_preserves_numeric_workbook_and_six_upstreams(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    degraded: bool, custom_handoff: bool, provider: str,
) -> None:
    handoff = tmp_path / ("editorial" if custom_handoff else ".narrative-handoff")
    args = _args(tmp_path, handoff if custom_handoff else None)
    if degraded:
        monkeypatch.setattr(runner, "resolve_source", lambda *_a, **_k: _ZeroTrafficFixture())
    assert pipeline_main([*args, "--stop-after", "plan"]) == 0
    capsys.readouterr()
    assert _load(tmp_path / "tariffs.json")["target_mapping"]["mode"] == "operator_exact"
    _forbid_upstream_work(monkeypatch)
    upstream_bytes = {name: (tmp_path / name).read_bytes() for name in UPSTREAM_JSON_NAMES}
    start_bytes = (tmp_path / RUN_START_NAME).read_bytes()
    assert narrative_main(
        ["prepare", "--outdir", str(tmp_path), "--handoff", str(handoff), "--provider", provider]
    ) == 0
    packet = _load(handoff / "evidence.json")
    identity = _load(handoff / "identity.json")
    if degraded:
        assert facts_by_id(packet)["client_traffic"]["availability"] == "zero"
        assert facts_by_id(packet)["client_traffic"]["value"] == 0
        assert facts_by_id(packet)["potential_ratio"]["availability"] == "unavailable"
    if provider == "host":
        # Simulate a host response offline; do not call any model or live API.
        _dump(handoff / "response.json", FakeNarrativeProvider().generate(packet, identity))
    else:
        assert narrative_main(["generate", "--handoff", str(handoff), "--provider", "fake"]) == 0
    assert narrative_main(["validate", "--handoff", str(handoff)]) == 0
    assert narrative_main(["finalize", "--outdir", str(tmp_path), "--handoff", str(handoff)]) == 0
    capsys.readouterr()

    # The documented sequence must bind XLSX directly, with no intervening
    # deterministic render or upstream repair after the response was generated.
    assert pipeline_main([
        *args, "--rebuild-saved", "--force-from", "report", "--narrative", provider,
        "--narrative-response", str(handoff / "response.json"),
    ]) == 0
    payload = json.loads(capsys.readouterr().out.splitlines()[0])
    assert payload["status"] != "FAILED"
    assert payload["error"] is None
    assert payload["ran"] == ["report"]
    assert payload["skipped"] == ["collect", "classify", "analyze", "tariffs", "forecast", "plan"]
    assert payload["report"] is None  # Exact targets do not grant client delivery.
    assert payload["provisional_report"] == str(tmp_path / "report.xlsx")
    assert not set(payload["codes"]) & {
        "NARRATIVE_STALE", "NARRATIVE_UNAVAILABLE", "NARRATIVE_VALIDATION_FAILED",
    }
    assert (tmp_path / RUN_START_NAME).read_bytes() == start_bytes
    assert all((tmp_path / name).read_bytes() == data for name, data in upstream_bytes.items())
    marker = _load(tmp_path / "report-binding.json")
    assert set(marker["upstream_sha256"]) == set(UPSTREAM_JSON_NAMES)
    assert marker["upstream_sha256"] == {
        name: hashlib.sha256(data).hexdigest() for name, data in upstream_bytes.items()
    }
    assert marker["narrative"]["provider"] == provider
    assert is_valid_bound_report(tmp_path / "report.xlsx")
    enriched = _numeric_workbook(tmp_path / "report.xlsx")

    # A later deterministic control uses the exact same upstream bytes. It is
    # comparison only, never a prerequisite for the successful narrative CLI.
    assert pipeline_main([*args, "--rebuild-saved", "--force-from", "report"]) == 0
    baseline_payload = json.loads(capsys.readouterr().out.splitlines()[0])
    assert baseline_payload["ran"] == ["report"]
    assert _numeric_workbook(tmp_path / "report.xlsx") == enriched
    assert (tmp_path / RUN_START_NAME).read_bytes() == start_bytes
    assert all((tmp_path / name).read_bytes() == data for name, data in upstream_bytes.items())
    assert is_valid_bound_report(tmp_path / "report.xlsx")
    # m9 remains unsigned provenance: a deterministic rerender may legitimately
    # retain the old narrative sidecar without using it in its binding marker.


@pytest.mark.parametrize("change", ["omitted", "different"])
def test_cli_continuation_rejects_missing_or_changed_exact_targets(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    _install_clock(monkeypatch)
    handoff = tmp_path / "handoff"
    args = _args(tmp_path, handoff)
    assert pipeline_main([*args, "--stop-after", "plan"]) == 0
    capsys.readouterr()
    prepare_handoff(tmp_path, handoff, run_id="", provider="fake")
    generate_handoff(handoff, provider="fake")
    before = {
        name: (tmp_path / name).read_bytes()
        for name in (*UPSTREAM_JSON_NAMES, RUN_START_NAME, "run-manifest.json")
    }
    identity = (handoff / "identity.json").read_bytes()
    usage = (handoff / "usage.json").read_bytes()
    index = args.index("--tariff-targets")
    if change == "omitted":
        del args[index:index + 2]
    else:
        targets = _load(Path(args[index + 1]))
        targets["scale"] = "639.00"
        _dump(Path(args[index + 1]), targets)
    _forbid_upstream_work(monkeypatch)
    monkeypatch.setattr(runner, "run_report", _no_upstream_work)
    assert pipeline_main([
        *args, "--rebuild-saved", "--force-from", "report", "--narrative", "fake",
    ]) == 1
    lines = capsys.readouterr().out.splitlines()
    payload = json.loads(lines[0])
    assert payload["status"] == "FAILED"
    assert "run manifest mismatch" in payload["error"]
    assert "settings" in payload["error"]
    assert payload["ran"] == []
    assert lines[1:] == [FAILED_OPERATOR_MESSAGE]
    assert all((tmp_path / name).read_bytes() == data for name, data in before.items())
    assert (handoff / "identity.json").read_bytes() == identity
    assert (handoff / "usage.json").read_bytes() == usage
    assert not (tmp_path / "report.xlsx").exists()
    assert not (tmp_path / "narrative.json").exists()
