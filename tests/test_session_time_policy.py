"""Versioned invocation clocks and explicit operation limits, entirely offline."""

from __future__ import annotations

import json
import math
import sys
from types import SimpleNamespace

import pytest

from linkscope.pipeline import _admission, deadline as deadline_module, runner
from linkscope.pipeline._run_start import (
    RunStartError, _valid_start, read_run_start, require_run_start,
    run_start_matches, write_run_start,
)
from linkscope.pipeline._run_state import _RunControls, _RunRejected
from linkscope.pipeline._session_runtime import active_session_clock, session_runtime
from linkscope.pipeline.deadline import DeadlineExceeded, RunDeadline
from linkscope.pipeline.io import write_json_atomic
from linkscope.pipeline.settings import PipelineSettings
from linkscope.pipeline.tariff_delivery import _provisional_run_start_valid
from linkscope.pipeline.time_policy import deadline_expired, remaining_deadline


def clock(version="2.0.0", *, start=1000.0, token="a" * 32):
    return {"version": version, "invocation_id": token, "started_unix": start,
            "deadline_unix": None if version == "2.0.0" else start + 300.0}


def prepare_clock(outdir, deadline, *, fresh=True, narrative="off", continuation=False):
    journal = SimpleNamespace(paths={"report": outdir / "report.xlsx"})
    controls = _RunControls(force=False, force_from_idx=None, stop_idx=None,
                            continue_classification=continuation)
    _admission._prepare_run_clock(
        {"collect": fresh, "report": True}, journal,
        PipelineSettings(geo="tier1", vertical="standard", narrative_mode=narrative),
        controls, deadline, runner._admission_calls(),
    )


@pytest.mark.parametrize("elapsed", [301.0, 900.0])
def test_fresh_default_clock_keeps_original_identity_after_elapsed_time(tmp_path, monkeypatch, elapsed):
    now = {"wall": 1000.0, "mono": 50.0}
    monkeypatch.setattr(deadline_module.time, "time", lambda: now["wall"])
    original = write_run_start(tmp_path / "origin", now["wall"])
    assert original["version"] == "2.0.0" and original["deadline_unix"] is None
    assert set(original) == {"version", "invocation_id", "started_unix", "deadline_unix"}
    with session_runtime(run_start=original):
        initial = RunDeadline(clock=lambda: now["mono"])
        prepare_clock(tmp_path / "discovery", initial)
        now["wall"] += elapsed
        now["mono"] += elapsed
        initial.check("after-discovery")
        assert initial.duration is None and math.isinf(initial.remaining())
        resumed = RunDeadline(clock=lambda: now["mono"])
        prepare_clock(tmp_path / "collection", resumed)
        prepare_clock(tmp_path / "collection", resumed, fresh=False, continuation=True)
        prepare_clock(tmp_path / "collection", resumed, fresh=False, narrative="host")
        assert active_session_clock() == original
    for phase in ("origin", "discovery", "collection"):
        persisted = read_run_start(tmp_path / phase)
        assert persisted == original
        encoded = (tmp_path / phase / "run-start.json").read_text()
        assert "Infinity" not in encoded and json.loads(encoded)["deadline_unix"] is None


@pytest.mark.parametrize("elapsed", [301.0, 900.0])
def test_default_runner_accepts_stage_completion_after_old_limit(tmp_path, monkeypatch, elapsed):
    now = {"wall": 1000.0, "mono": 0.0}
    monkeypatch.setattr(deadline_module.time, "time", lambda: now["wall"])
    monkeypatch.setattr(deadline_module.time, "monotonic", lambda: now["mono"])
    admitted = []
    def slow_collect(**kwargs):
        admitted.append(read_run_start(tmp_path))
        payload = {"schema_version": "1.0", "run_id": kwargs["run_id"],
                   "client": {"domain": kwargs["domain"]},
                   "competitors": [{"domain": host} for host in ("a.test", "b.test", "c.test")],
                   "diagnostics": []}
        write_json_atomic(kwargs["dest"], payload)
        now["wall"] += elapsed
        now["mono"] += elapsed
        return payload, None
    monkeypatch.setattr(runner, "run_collect", slow_collect)
    result = runner.run_pipeline(
        "client.example", ["a.test", "b.test", "c.test"],
        {"geo": "tier1", "vertical": "standard"}, source="fixture", outdir=tmp_path,
        stop_after="collect",
    )
    assert result.error is None and result.ran == ("collect",)
    assert (tmp_path / "raw.json").exists()
    assert read_run_start(tmp_path) == admitted[0]
    assert admitted[0]["started_unix"] == 1000.0 and admitted[0]["deadline_unix"] is None


def test_explicit_finite_and_local_limits_remain_operational(monkeypatch):
    mono = [10.0]
    monkeypatch.setattr(deadline_module.time, "time", lambda: 1000.0)
    finite = RunDeadline(duration=300, clock=lambda: mono[0])
    finite.constrain_to_unix(None)
    assert finite.duration == 300.0
    mono[0] += 299
    finite.check("last-second")
    finite.constrain_to_unix(None)
    mono[0] += 1
    with pytest.raises(DeadlineExceeded, match="run deadline"):
        finite.check("boundary")
    unbounded = RunDeadline(clock=lambda: mono[0])
    unbounded.start_local("http")
    mono[0] += 20
    with pytest.raises(DeadlineExceeded) as caught:
        unbounded.check("http:boundary", local_name="http", local_duration=20)
    assert caught.value.scope == "http" and caught.value.global_expired is False
    unbounded.constrain_to_unix(1005.0)
    assert unbounded.duration == 25.0
    unbounded.constrain_to_unix(None)
    mono[0] += 5
    with pytest.raises(DeadlineExceeded):
        unbounded.check("explicit-expiry")


@pytest.mark.parametrize("bad", [True, False, math.inf, -math.inf, math.nan, "300"])
def test_run_duration_refuses_invalid_explicit_controls(bad):
    if isinstance(bad, str):
        # Historical numeric text duration remains an explicit finite control.
        assert RunDeadline(duration=bad).duration == 300.0
    else:
        with pytest.raises(ValueError):
            RunDeadline(duration=bad)


def test_shared_deadline_helpers_exact_boundary_and_nullable_policy():
    assert remaining_deadline(1300.0, now=1299.0) == 1.0
    assert remaining_deadline(1300.0, now=1300.0) == 0.0
    assert remaining_deadline(1300.0, now=1900.0) == 0.0
    assert not deadline_expired(1300.0, now=1299.0)
    assert deadline_expired(1300.0, now=1300.0)
    assert math.isinf(remaining_deadline(None, now=1900.0))
    assert not deadline_expired(None, now=1900.0)


@pytest.mark.parametrize("expiry,current", [
    (1e308, -1e308), (sys.float_info.max, -sys.float_info.max),
])
def test_extreme_remaining_deadline_refuses_positive_subtraction_overflow(expiry, current):
    with pytest.raises(ValueError, match="finite"):
        remaining_deadline(expiry, now=current)
    assert not deadline_expired(expiry, now=current)


@pytest.mark.parametrize("expiry,current,expected", [
    (1e308, 0.0, 1e308), (0.0, -1e308, 1e308),
    (8e307, -8e307, 1.6e308), (sys.float_info.max, 0.0, sys.float_info.max),
    (1e308, 1e308, 0.0), (-1e308, -1e308, 0.0),
    (sys.float_info.max, sys.float_info.max, 0.0),
    (-1e308, 1e308, 0.0), (-sys.float_info.max, sys.float_info.max, 0.0),
])
def test_extreme_remaining_deadline_preserves_finite_equality_and_expired_controls(expiry, current, expected):
    remaining = remaining_deadline(expiry, now=current)
    assert remaining == expected and math.isfinite(remaining)
    assert deadline_expired(expiry, now=current) is (expiry <= current)


@pytest.mark.parametrize("current", [-sys.float_info.max, sys.float_info.max])
def test_extreme_remaining_deadline_none_is_the_only_unbounded_result(current):
    assert remaining_deadline(None, now=current) == math.inf
    assert not deadline_expired(None, now=current)


@pytest.mark.parametrize("bad", [True, False, math.inf, -math.inf, math.nan, "1300", {}, 10 ** 400])
@pytest.mark.parametrize("helper", [remaining_deadline, deadline_expired])
def test_helpers_refuse_invalid_expiry_and_now(helper, bad):
    with pytest.raises(ValueError):
        helper(bad, now=1000.0)
    with pytest.raises(ValueError):
        helper(None, now=bad)


def test_legacy_clock_stays_readable_and_expired_resume_refuses(tmp_path, monkeypatch):
    legacy = clock("1.0.0")
    write_json_atomic(tmp_path / "run-start.json", legacy)
    monkeypatch.setattr(deadline_module.time, "time", lambda: 1900.0)
    assert require_run_start(tmp_path) == legacy
    before = (tmp_path / "run-start.json").read_bytes()
    with pytest.raises(_RunRejected, match="deadline exceeded"):
        prepare_clock(tmp_path, RunDeadline(), fresh=False, narrative="host")
    with pytest.raises(RunStartError, match="not active"):
        with session_runtime(run_start=legacy):
            pytest.fail("expired legacy session was admitted")
    assert (tmp_path / "run-start.json").read_bytes() == before


@pytest.mark.parametrize("change", [
    {"version": "3.0.0"}, {"version": []}, {"started_unix": True},
    {"started_unix": math.inf}, {"started_unix": math.nan},
    {"deadline_unix": 10 ** 400}, {"deadline_unix": True},
    {"deadline_unix": math.inf}, {"deadline_unix": math.nan},
    {"deadline_unix": 1300.0}, {"extra": "forbidden"},
    {"invocation_id": "A" * 32},
])
def test_v2_malformed_clocks_refuse_without_regeneration(tmp_path, change):
    payload = dict(clock(), **change)
    assert not _valid_start(payload)
    write_json_atomic(tmp_path / "run-start.json", payload)
    before = (tmp_path / "run-start.json").read_bytes()
    with pytest.raises(RunStartError):
        read_run_start(tmp_path)
    assert (tmp_path / "run-start.json").read_bytes() == before


def test_missing_and_null_legacy_do_not_regenerate(tmp_path):
    assert read_run_start(tmp_path) is None
    with pytest.raises(RunStartError):
        require_run_start(tmp_path)
    assert not (tmp_path / "run-start.json").exists()
    bad = dict(clock("1.0.0"), deadline_unix=None)
    assert not _valid_start(bad)
    write_json_atomic(tmp_path / "run-start.json", bad)
    with pytest.raises(RunStartError):
        read_run_start(tmp_path)


def test_future_and_mixed_session_identities_refuse_without_clock_reset(tmp_path, monkeypatch):
    monkeypatch.setattr(deadline_module.time, "time", lambda: 1000.0)
    with pytest.raises(RunStartError):
        with session_runtime(run_start=clock(start=1001.0)):
            pytest.fail("future session admitted")
    original = clock()
    write_json_atomic(tmp_path / "run-start.json", clock(token="b" * 32))
    before = (tmp_path / "run-start.json").read_bytes()
    with session_runtime(run_start=original):
        with pytest.raises(_RunRejected, match="differs"):
            prepare_clock(tmp_path, RunDeadline())
    assert (tmp_path / "run-start.json").read_bytes() == before
    assert run_start_matches(original, dict(original))
    for bad_identity in (
        dict(original, deadline_unix=1300.0), dict(original, started_unix=True),
        dict(original, invocation_id="b" * 32),
        {key: value for key, value in original.items() if key != "deadline_unix"},
    ):
        assert not run_start_matches(original, bad_identity)
    assert not run_start_matches(dict(original, version="1.0.0"), original)


def test_active_admission_refuses_future_start_after_session_entry_and_on_resume(tmp_path, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(deadline_module.time, "time", lambda: now[0])
    original = clock()
    with session_runtime(run_start=original):
        now[0] = 999.0
        with pytest.raises(_RunRejected, match="future"):
            prepare_clock(tmp_path, RunDeadline())
    assert not (tmp_path / "run-start.json").exists()
    write_json_atomic(tmp_path / "run-start.json", original)
    assert read_run_start(tmp_path) == original
    with pytest.raises(_RunRejected, match="future"):
        prepare_clock(tmp_path, RunDeadline(), fresh=False, narrative="host")
    assert read_run_start(tmp_path) == original


def test_nullable_tariff_clock_requires_valid_versioned_record(tmp_path, monkeypatch):
    monkeypatch.setattr(deadline_module.time, "time", lambda: 1900.0)
    write_json_atomic(tmp_path / "run-start.json", clock())
    assert _provisional_run_start_valid(tmp_path) == clock()
    write_json_atomic(tmp_path / "run-start.json", dict(clock("1.0.0"), deadline_unix=None))
    assert _provisional_run_start_valid(tmp_path) is None
    write_json_atomic(tmp_path / "run-start.json", clock("1.0.0"))
    assert _provisional_run_start_valid(tmp_path) is None
