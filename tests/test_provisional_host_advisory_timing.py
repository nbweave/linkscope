"""Accepted fresh local HOST reads retain frozen tariffs beyond advisory timing."""

import json
from types import SimpleNamespace
import time

import pytest

from linkscope.launch import runtime
from linkscope.narrative.protocol import generate_handoff, prepare_handoff, validate_handoff
from linkscope.narrative.providers import FakeNarrativeProvider, HostAgentProvider
from linkscope.pipeline import runner, tariff_delivery
from linkscope.pipeline.io import write_json_atomic
from tests.test_automatic_budget_host_continuation import pending, UPSTREAM
from tests.test_automatic_suffix_cancellation import _offline
from tests.test_historical_offline_import_boundaries import _create_valid_provisional_continuation_bundle


@pytest.mark.parametrize("no_budget", [False, True])
@pytest.mark.parametrize("elapsed", [0, 59, 60, 90, 1200])
def test_real_fresh_host_report_reuses_unchanged_calculations(monkeypatch, tmp_path, no_budget, elapsed):
    monkeypatch.setattr(runtime, "offline_invoke", _offline)
    run, outdir, handoff = pending(tmp_path, no_budget=no_budget)
    protected = [*(outdir / name for name in UPSTREAM), outdir / "run-start.json",
                 handoff / "identity.json", handoff / "evidence.json", run / "launch-input.json"]
    before = {path: path.read_bytes() for path in protected}
    current = time.time()
    ticks = iter([current, current + elapsed, current + elapsed])
    generate_handoff(handoff, provider="host", clock=lambda: next(ticks, current + elapsed))
    validate_handoff(handoff)
    assert json.loads((handoff / "usage.json").read_text())["elapsed_seconds"] == elapsed

    def forbidden(*_args, **_kwargs):
        pytest.fail("advisory HOST completion attempted source or financial recomputation")

    for name in ("resolve_source", "run_collect", "run_classify", "run_analyze", "run_tariffs",
                 "run_forecast_stage", "run_plan"):
        monkeypatch.setattr(runner, name, forbidden)
    result = runtime.finish(run)
    assert result["status"] != "FAILED", result
    assert result["provisional_report"] == str(outdir / "report.xlsx")
    assert result["client_approved"] is False
    assert all(path.read_bytes() == data for path, data in before.items())


def _usage(tmp_path, elapsed):
    (tmp_path / "usage.json").write_text(json.dumps({"elapsed_seconds": elapsed}))
    return tmp_path


@pytest.mark.parametrize("elapsed", [60, 90])
@pytest.mark.parametrize("version,provider,mode", [
    ("1.0.0", "host", "host"), ("2.0.0", "fake", "fake"),
    ("2.0.0", "fake", "host"), ("2.0.0", "host", "fake"),
])
def test_legacy_fake_and_mismatched_modes_keep_operational_limit(tmp_path, elapsed, version, provider, mode):
    identity = {"clock_version": version, "provider": provider}
    assert not tariff_delivery._provisional_budget_valid(
        _usage(tmp_path, elapsed), identity=identity, settings=SimpleNamespace(narrative_mode=mode),
    )


@pytest.mark.parametrize("elapsed", [True, False, -1, float("nan"), float("inf"), -float("inf"), [], {}])
def test_invalid_usage_never_receives_the_advisory_exception(tmp_path, elapsed):
    # Empty container values historically coerce to zero; they are malformed
    # measurements rather than real observed zero duration.
    assert not tariff_delivery._provisional_budget_valid(
        _usage(tmp_path, elapsed), identity={"clock_version": "2.0.0", "provider": "host"},
        settings={"narrative_mode": "host"},
    )


def test_overridden_host_generation_does_not_receive_a_reuse_exception(monkeypatch, tmp_path):
    monkeypatch.setattr(HostAgentProvider, "generate", lambda *_args, **_kwargs: {})
    assert not tariff_delivery._provisional_budget_valid(
        _usage(tmp_path, 90), identity={"clock_version": "2.0.0", "provider": "host"},
        settings={"narrative_mode": "host"},
    )


def test_naked_fresh_clock_labels_do_not_grant_a_reuse_exception(tmp_path):
    assert not tariff_delivery._provisional_budget_valid(
        _usage(tmp_path, 90), identity={"clock_version": "2.0.0", "provider": "host"},
        settings={"narrative_mode": "host"},
    )


@pytest.mark.parametrize("change", [
    "missing_binding", "wrong_hash", "wrong_duration", "changed_clock", "copied_clock_other_outdir",
])
def test_full_cached_gate_refuses_unverified_fresh_host_identity(tmp_path, change):
    tariffs, settings = _create_valid_provisional_continuation_bundle(tmp_path)
    handoff = tmp_path / ".narrative-handoff"
    identity = json.loads((handoff / "identity.json").read_text())
    packet = json.loads((handoff / "evidence.json").read_text())
    write_json_atomic(handoff / "response.json", FakeNarrativeProvider().generate(packet, identity))
    current = time.time()
    ticks = iter([current, current + 90, current + 90])
    generate_handoff(handoff, provider="host", clock=lambda: next(ticks, current + 90))
    validate_handoff(handoff)
    assert tariff_delivery.cached_tariffs_match_settings(tariffs, settings)
    if change == "missing_binding":
        del identity["run_start_binding"]
    elif change == "wrong_hash":
        identity["run_start_binding"]["sha256"] = "0" * 64
    elif change == "wrong_duration":
        identity["duration_seconds"] = 300
    elif change == "copied_clock_other_outdir":
        copied = tmp_path / "other" / "run-start.json"
        copied.parent.mkdir()
        copied.write_bytes((tmp_path / "run-start.json").read_bytes())
        identity["run_start_binding"]["record_relative_path"] = "other/run-start.json"
    else:
        clock = tmp_path / "run-start.json"
        clock.write_bytes(clock.read_bytes() + b" ")
    write_json_atomic(handoff / "identity.json", identity)
    assert not tariff_delivery.cached_tariffs_match_settings(tariffs, settings)


@pytest.mark.parametrize("version,provider", [("1.0.0", "host"), ("2.0.0", "fake")])
def test_full_cached_gate_preserves_authentic_legacy_and_fake_time_limit(tmp_path, version, provider):
    tariffs, settings = _create_valid_provisional_continuation_bundle(tmp_path)
    if version == "1.0.0":
        # Construct a separate synthetic legacy handoff. This never migrates a
        # user run or refreshes its token/start; both original values survive.
        path = tmp_path / "run-start.json"
        start = json.loads(path.read_text())
        start.update(version=version, deadline_unix=start["started_unix"] + 300)
        write_json_atomic(path, start)
    handoff = tmp_path / "operational-handoff"
    prepare_handoff(tmp_path, handoff, run_id=json.loads(tariffs.read_text())["run_id"], provider=provider)
    settings.narrative_handoff = handoff
    settings.narrative_mode = provider
    for elapsed, expected in ((59, True), (60, False), (65, False)):
        _usage(handoff, elapsed)
        assert tariff_delivery.cached_tariffs_match_settings(tariffs, settings) is expected
