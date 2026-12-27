# -*- coding: utf-8 -*-
"""Fresh narrative clocks and legacy expiry using offline scripted prose only."""

from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
from types import MethodType
from typing import Any

import pytest

from linkscope.narrative import protocol, timing
from linkscope.narrative.constants import REQUIRED_BLOCKS
from linkscope.narrative.errors import NarrativeDeadlineExceeded, NarrativeError, StaleNarrativeError
from linkscope.narrative.evidence import facts_by_id
from linkscope.narrative.providers import FakeNarrativeProvider, HostAgentProvider
from linkscope.pipeline._run_start import RUN_START_NAME, write_run_start
from tests.test_narrative_protocol import _Clock, _write_stages


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _prepare(tmp_path: Path, *, version: str = "2.0.0", provider: str = "host") -> tuple[Path, Path]:
    outdir, handoff = tmp_path / "out", tmp_path / "handoff"
    _write_stages(outdir)
    if version == "2.0.0":
        start = write_run_start(outdir, 1000.0)
        assert start["version"] == version and start["deadline_unix"] is None
    else:
        _write(outdir / RUN_START_NAME, {
            "version": "1.0.0", "invocation_id": "a" * 32,
            "started_unix": 1000.0, "deadline_unix": 1300.0,
        })
    protocol.prepare_handoff(outdir, handoff, run_id="test", provider=provider, clock=_Clock(1005))
    return outdir, handoff


def _response(handoff: Path, *, mtime: float = 1020.0) -> None:
    # A scripted fixture supplies valid clauses; no model inference is claimed.
    response = FakeNarrativeProvider().generate(_load(handoff / "evidence.json"), _load(handoff / "identity.json"))
    _write(handoff / "response.json", response)
    os.utime(handoff / "response.json", (mtime, mtime))


def _operate(operation: str, outdir: Path, handoff: Path, at: float = 2200.0) -> None:
    if operation == "prepare":
        protocol.prepare_handoff(outdir, handoff, run_id="test", provider="host", clock=_Clock(at))
    elif operation == "generate":
        protocol.generate_handoff(handoff, provider="host", clock=_Clock(at))
    elif operation == "validate":
        protocol.validate_handoff(handoff, clock=_Clock(at))
    else:
        protocol.finalize_handoff(outdir, handoff, clock=_Clock(at))


def test_fresh_host_full_cycle_after_1200_seconds_preserves_original_basis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    outdir, handoff = _prepare(tmp_path)
    protected = [outdir / RUN_START_NAME, *[outdir / name for name in (
        "analysis.json", "tariffs.json", "forecast.json", "plan.json",
    )], *[handoff / name for name in ("identity.json", "evidence.json", "prompt.xml", "response.schema.json")]]
    before = {path: (path.read_bytes(), hashlib.sha256(path.read_bytes()).hexdigest()) for path in protected}
    identity = _load(handoff / "identity.json")
    assert identity["clock_version"] == "2.0.0"
    assert identity["duration_seconds"] is None and identity["deadline_unix"] is None
    assert identity["started_unix"] == 1000.0
    assert len(facts_by_id(_load(handoff / "evidence.json"))) == 20
    _response(handoff, mtime=2200.0)
    protocol.generate_handoff(handoff, provider="host", clock=_Clock(2200))
    os.utime(handoff / "response.json", (2200.0, 2200.0))
    protocol.validate_handoff(handoff, clock=_Clock(2201))

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("source or upstream work is forbidden during narrative finish")

    # Exercise the actual source-free narrative suffix with source constructors
    # and upstream stage entrypoints made fatal, rather than simulating a model.
    from linkscope.pipeline import runner
    monkeypatch.setattr(runner, "resolve_source", forbidden)
    monkeypatch.setattr("linkscope.sources.ahrefs.AhrefsSource.__init__", forbidden)
    for name in ("run_collect", "run_classify", "run_analyze", "run_tariffs", "run_forecast_stage", "run_plan"):
        monkeypatch.setattr(runner, name, forbidden)
    result = protocol.finalize_handoff(outdir, handoff, clock=_Clock(2202))
    assert set(_load(result)["blocks"]) == set(REQUIRED_BLOCKS)
    assert all((path.read_bytes(), hashlib.sha256(path.read_bytes()).hexdigest()) == original for path, original in before.items())
    bound = protocol._load_identity(handoff)
    assert math.isinf(protocol.remaining_deadline(bound, now=2203.0))
    summary = timing.authoring_summary(handoff, identity)
    assert summary["accepted"] is True and summary["within_allowance"] == "false"
    assert summary["authoring_seconds"] == 1195.0


def test_raw_v2_identity_never_certifies_an_unbounded_run(tmp_path: Path) -> None:
    _, handoff = _prepare(tmp_path)
    identity = _load(handoff / "identity.json")
    with pytest.raises(StaleNarrativeError, match="validated run-start binding"):
        protocol.remaining_deadline(identity, now=2200.0)
    assert math.isinf(protocol.remaining_deadline(protocol._load_identity(handoff), now=2200.0))


def test_fresh_pipeline_report_only_finish_after_1200_seconds_is_source_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from linkscope.pipeline.__main__ import main as pipeline_main
    from linkscope.pipeline.report_binding import UPSTREAM_JSON_NAMES, is_valid_bound_report
    from tests.test_narrative_completion_lifecycle import _args, _forbid_upstream_work, _install_clock

    clock = _install_clock(monkeypatch)
    started = clock.wall
    handoff = tmp_path / "handoff"
    args = _args(tmp_path, handoff)
    assert pipeline_main([*args, "--stop-after", "plan"]) == 0
    capsys.readouterr()
    clock.advance(1200.0)
    protocol.prepare_handoff(tmp_path, handoff, run_id="", provider="host")
    _response(handoff, mtime=clock.wall)
    protocol.generate_handoff(handoff, provider="host")
    protocol.validate_handoff(handoff)
    protected = [tmp_path / RUN_START_NAME, *[tmp_path / name for name in UPSTREAM_JSON_NAMES],
                 handoff / "identity.json", handoff / "evidence.json"]
    before = {path: (path.read_bytes(), hashlib.sha256(path.read_bytes()).hexdigest()) for path in protected}
    identity = _load(handoff / "identity.json")
    assert identity["started_unix"] == started and identity["deadline_unix"] is None
    _forbid_upstream_work(monkeypatch)
    assert pipeline_main([*args, "--rebuild-saved", "--force-from", "report", "--narrative", "host"]) == 0
    result = json.loads(capsys.readouterr().out.splitlines()[0])
    assert result["ran"] == ["report"] and result["error"] is None
    assert is_valid_bound_report(tmp_path / "report.xlsx")
    assert all((path.read_bytes(), hashlib.sha256(path.read_bytes()).hexdigest()) == original for path, original in before.items())


def test_reprepare_preserves_clock_identity_and_handoff_bytes(tmp_path: Path) -> None:
    outdir, handoff = _prepare(tmp_path)
    paths = [outdir / RUN_START_NAME, *[handoff / name for name in (
        "identity.json", "evidence.json", "prompt.xml", "response.schema.json", timing.AUTHORING_START_NAME,
    )]]
    before = {path: (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns) for path in paths}
    protocol.prepare_handoff(outdir, handoff, run_id="test", provider="host", run_started_unix=2200.0, clock=_Clock(2200))
    assert all((path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns) == original for path, original in before.items())


@pytest.mark.parametrize("version", ["1.0.0", "2.0.0"])
@pytest.mark.parametrize("operation", ["prepare", "generate", "validate", "finalize"])
def test_changed_or_missing_original_clock_refuses_every_operation(
    tmp_path: Path, version: str, operation: str,
) -> None:
    outdir, handoff = _prepare(tmp_path, version=version)
    _response(handoff)
    protocol.validate_handoff(handoff, clock=_Clock(1021))
    original = (outdir / RUN_START_NAME).read_bytes()
    (outdir / RUN_START_NAME).write_bytes(original + b" ")
    with pytest.raises(StaleNarrativeError, match="bytes changed"):
        _operate(operation, outdir, handoff, 1022.0)
    (outdir / RUN_START_NAME).unlink()
    with pytest.raises(StaleNarrativeError, match="missing or unreadable"):
        _operate(operation, outdir, handoff, 1022.0)
    assert not (outdir / RUN_START_NAME).exists()
    assert not (outdir / "narrative.json").exists()


@pytest.mark.parametrize("field,value", [
    ("clock_version", ["2.0.0"]), ("clock_version", True), ("clock_version", "3.0.0"),
    ("started_unix", True), ("started_unix", math.nan), ("started_unix", math.inf),
    ("deadline_unix", True), ("deadline_unix", math.nan), ("deadline_unix", math.inf),
    ("duration_seconds", False), ("duration_seconds", 300), ("invocation_id", "b" * 32),
])
def test_tampered_v2_identity_is_refused_before_provider(
    tmp_path: Path, field: str, value: Any,
) -> None:
    _, handoff = _prepare(tmp_path)
    identity = _load(handoff / "identity.json")
    identity[field] = value
    _write(handoff / "identity.json", identity)
    with pytest.raises(StaleNarrativeError):
        protocol.generate_handoff(handoff, provider="host", clock=_Clock(2200))
    assert _load(handoff / "usage.json")["attempts"] == 0


@pytest.mark.parametrize("field", ["clock_version", "started_unix", "deadline_unix", "invocation_id", "duration_seconds", "run_start_binding"])
def test_v2_identity_requires_every_clock_and_binding_field(tmp_path: Path, field: str) -> None:
    _, handoff = _prepare(tmp_path)
    identity = _load(handoff / "identity.json")
    del identity[field]
    _write(handoff / "identity.json", identity)
    with pytest.raises(StaleNarrativeError):
        protocol.validate_handoff(handoff, clock=_Clock(2200))


@pytest.mark.parametrize("field,value", [
    ("version", ["2.0.0"]), ("version", False), ("started_unix", True),
    ("started_unix", math.nan), ("started_unix", math.inf), ("deadline_unix", False),
    ("deadline_unix", math.nan), ("deadline_unix", math.inf), ("deadline_unix", 1300.0),
])
def test_invalid_original_clock_is_never_recreated_at_prepare(tmp_path: Path, field: str, value: Any) -> None:
    outdir = tmp_path / "out"
    _write_stages(outdir)
    start = write_run_start(outdir, 1000.0)
    start[field] = value
    _write(outdir / RUN_START_NAME, start)
    before = (outdir / RUN_START_NAME).read_bytes()
    with pytest.raises(NarrativeError, match="malformed"):
        protocol.prepare_handoff(outdir, tmp_path / "handoff", run_id="test", provider="host", run_started_unix=2200.0)
    assert (outdir / RUN_START_NAME).read_bytes() == before


@pytest.mark.parametrize("field,value", [
    ("root_relative_path", "/tmp"), ("root_relative_path", "C:/tmp"),
    ("root_relative_path", "../other"), ("root_relative_path", "../..//.."),
    ("record_relative_path", "../run-start.json"), ("record_relative_path", "out/./run-start.json"),
    ("record_relative_path", "/tmp/run-start.json"), ("record_relative_path", "C:/out/run-start.json"),
    ("record_relative_path", "\\\\server\\share\\run-start.json"), ("record_relative_path", "out/other.json"),
    ("record_relative_path", "out/"), ("sha256", "broken"),
])
def test_invalid_binding_paths_refuse_before_reading_target(tmp_path: Path, field: str, value: str) -> None:
    _, handoff = _prepare(tmp_path)
    identity = _load(handoff / "identity.json")
    identity["run_start_binding"][field] = value
    _write(handoff / "identity.json", identity)
    with pytest.raises(StaleNarrativeError, match="binding"):
        protocol.validate_handoff(handoff, clock=_Clock(2200))


def test_bound_clock_must_not_be_replaced_by_a_symlink(tmp_path: Path) -> None:
    outdir, handoff = _prepare(tmp_path)
    target = tmp_path / "other-clock.json"
    (outdir / RUN_START_NAME).rename(target)
    (outdir / RUN_START_NAME).symlink_to(target)
    with pytest.raises(StaleNarrativeError, match="symlinks"):
        protocol.generate_handoff(handoff, provider="host", clock=_Clock(2200))


@pytest.mark.parametrize("operation", ["generate", "validate", "finalize"])
def test_bound_identity_is_rechecked_after_clock_changed(tmp_path: Path, operation: str, monkeypatch: pytest.MonkeyPatch) -> None:
    outdir, handoff = _prepare(tmp_path)
    _response(handoff)
    protocol.validate_handoff(handoff, clock=_Clock(1021))
    bound = protocol._load_identity(handoff)
    monkeypatch.setattr(protocol, "_load_identity", lambda _path: bound)
    _write(outdir / RUN_START_NAME, {**_load(outdir / RUN_START_NAME), "invocation_id": "b" * 32})
    with pytest.raises(StaleNarrativeError):
        _operate(operation, outdir, handoff)


@pytest.mark.parametrize("operation", ["generate", "validate", "finalize"])
def test_stale_evidence_remains_refused_with_unbounded_clock(tmp_path: Path, operation: str) -> None:
    outdir, handoff = _prepare(tmp_path)
    _response(handoff)
    protocol.validate_handoff(handoff, clock=_Clock(1021))
    (handoff / "evidence.json").write_bytes((handoff / "evidence.json").read_bytes() + b" ")
    with pytest.raises(StaleNarrativeError, match="evidence_sha256"):
        _operate(operation, outdir, handoff)
    assert not (outdir / "narrative.json").exists()


def test_stale_response_and_plan_still_refuse_fresh_finish(tmp_path: Path) -> None:
    outdir, handoff = _prepare(tmp_path)
    _response(handoff)
    response = _load(handoff / "response.json")
    response["run_id"] = "another"
    _write(handoff / "response.json", response)
    with pytest.raises(StaleNarrativeError, match="run_id"):
        protocol.validate_handoff(handoff, clock=_Clock(2200))
    _response(handoff)
    protocol.validate_handoff(handoff, clock=_Clock(2201))
    plan = _load(outdir / "plan.json")
    plan["first_month"]["starter"]["rows"][0]["anchor"] = "changed anchor"
    _write(outdir / "plan.json", plan)
    with pytest.raises(StaleNarrativeError, match="evidence or plan anchors"):
        protocol.finalize_handoff(outdir, handoff, clock=_Clock(2202))
    assert not (outdir / "narrative.json").exists()


@pytest.mark.parametrize("at", [1299.999, 1300.0, 1300.001])
@pytest.mark.parametrize("historical_identity", [False, True])
def test_original_legacy_expiry_accepts_only_before_exact_boundary(tmp_path: Path, at: float, historical_identity: bool) -> None:
    outdir, handoff = _prepare(tmp_path, version="1.0.0")
    if historical_identity:
        identity = _load(handoff / "identity.json")
        del identity["clock_version"]
        del identity["run_start_binding"]
        _write(handoff / "identity.json", identity)
    _response(handoff)
    protocol.validate_handoff(handoff, clock=_Clock(1021))
    before = (outdir / RUN_START_NAME).read_bytes()
    identity = _load(handoff / "identity.json")
    assert protocol.remaining_deadline(identity, now=at) == max(0.0, 1300.0 - at)
    if at < 1300.0:
        protocol.generate_handoff(handoff, provider="host", clock=_Clock(at))
        protocol.validate_handoff(handoff, clock=_Clock(at))
        protocol.finalize_handoff(outdir, handoff, clock=_Clock(at))
    else:
        for operation in ("generate", "validate", "finalize"):
            with pytest.raises(NarrativeDeadlineExceeded):
                _operate(operation, outdir, handoff, at)
        assert not (outdir / "narrative.json").exists()
    assert (outdir / RUN_START_NAME).read_bytes() == before


@pytest.mark.parametrize("authoring_seconds", [25.0, 25.001, 60.0, 60.001])
def test_host_authoring_allowance_is_advisory_measurement(tmp_path: Path, authoring_seconds: float) -> None:
    outdir, handoff = _prepare(tmp_path)
    _response(handoff, mtime=1005.0 + authoring_seconds)
    protocol.validate_handoff(handoff, clock=_Clock(2200))
    protocol.finalize_handoff(outdir, handoff, clock=_Clock(2201))
    summary = timing.authoring_summary(handoff, _load(handoff / "identity.json"))
    assert summary["authoring_seconds"] == authoring_seconds
    assert summary["within_allowance"] == ("true" if authoring_seconds <= 25 else "false")
    assert not any("300 s deadline" in note for note in summary["notes"])


def test_fresh_host_local_read_does_not_spend_authoring_allowance(tmp_path: Path) -> None:
    _, handoff = _prepare(tmp_path)
    _response(handoff)
    _write(handoff / "usage.json", {"attempts": 0, "elapsed_seconds": 61.0})
    readings = iter((2200.0, 2226.0, 2226.0))
    protocol.generate_handoff(handoff, provider=HostAgentProvider(), clock=lambda: next(readings))
    assert _load(handoff / "validation.json")["ok"] is True
    assert _load(handoff / "usage.json")["attempts"] == 1


@pytest.mark.parametrize("override", ["subclass", "instance", "class"])
@pytest.mark.parametrize("limit", ["call", "total"])
def test_host_generation_overrides_keep_operational_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, override: str, limit: str,
) -> None:
    _, handoff = _prepare(tmp_path)

    def scripted_generate(self: Any, packet: Any, identity: Any, **_kwargs: Any) -> Any:
        self.calls += 1
        return FakeNarrativeProvider().generate(packet, identity)

    if override == "subclass":
        class InjectedHost(HostAgentProvider):
            generate = scripted_generate

        adapter = InjectedHost()
    else:
        adapter = HostAgentProvider()
        if override == "instance":
            monkeypatch.setattr(adapter, "generate", MethodType(scripted_generate, adapter))
        else:
            monkeypatch.setattr(HostAgentProvider, "generate", scripted_generate)
    adapter.calls = 0
    if limit == "total":
        _write(handoff / "usage.json", {"attempts": 0, "elapsed_seconds": 60.0})
    readings = iter((2200.0, 2226.0, 2226.0))
    with pytest.raises(NarrativeDeadlineExceeded):
        protocol.generate_handoff(handoff, provider=adapter, clock=lambda: next(readings))
    assert adapter.calls == (1 if limit == "call" else 0)
    assert _load(handoff / "usage.json")["attempts"] == (1 if limit == "call" else 0)
    assert not (handoff / "response.json").exists()


@pytest.mark.parametrize("version", ["1.0.0", "2.0.0"])
@pytest.mark.parametrize("elapsed", [25.0, 25.001])
def test_generation_adapter_retains_per_call_control(tmp_path: Path, version: str, elapsed: float) -> None:
    _, handoff = _prepare(tmp_path, version=version, provider="fake")
    readings = iter((1005.0, 1005.0 + elapsed, 1005.0 + elapsed))
    if elapsed <= 25.0:
        protocol.generate_handoff(handoff, provider="fake", clock=lambda: next(readings))
        assert _load(handoff / "validation.json")["ok"] is True
    else:
        with pytest.raises(NarrativeDeadlineExceeded):
            protocol.generate_handoff(handoff, provider="fake", clock=lambda: next(readings))
        assert not (handoff / "response.json").exists()


def test_fresh_provider_attempts_and_total_budget_are_still_bounded(tmp_path: Path) -> None:
    _, handoff = _prepare(tmp_path, provider="fake")
    _write(handoff / "usage.json", {"attempts": 0, "elapsed_seconds": 60.0})
    with pytest.raises(NarrativeDeadlineExceeded):
        protocol.generate_handoff(handoff, provider="fake", clock=_Clock(2200))
    _write(handoff / "usage.json", {"attempts": 0, "elapsed_seconds": 0.0})

    class Refusal(FakeNarrativeProvider):
        calls = 0

        def generate(self, *_args: Any, **_kwargs: Any) -> Any:
            self.calls += 1
            raise NarrativeError("offline scripted refusal")

    provider = Refusal()
    with pytest.raises(NarrativeError, match="scripted refusal"):
        protocol.generate_handoff(handoff, provider=provider, clock=_Clock(2200))
    assert provider.calls == 2 and _load(handoff / "usage.json")["attempts"] == 2


def test_fresh_cancelled_provider_attempt_stays_charged(tmp_path: Path) -> None:
    _, handoff = _prepare(tmp_path, provider="fake")

    class Cancelled(FakeNarrativeProvider):
        def generate(self, *_args: Any, **_kwargs: Any) -> Any:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        protocol.generate_handoff(handoff, provider=Cancelled(), clock=_Clock(2200))
    assert _load(handoff / "usage.json")["attempts"] == 1
    assert not (handoff / "response.json").exists()
