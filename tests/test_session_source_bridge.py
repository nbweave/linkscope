"""Private RAM factory keeps canonical source identity and source-free suffixes."""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

from linkscope.pipeline import _admission, runner
from linkscope.pipeline._run_start import read_run_start, write_run_start
from linkscope.pipeline._session_runtime import active_session_clock, active_session_source, session_runtime
from linkscope.pipeline._vendor_classification_policy import descriptor as policy_descriptor
from linkscope.pipeline.io import write_json_atomic
from linkscope.pipeline.manifest import settings_descriptor, source_descriptor
from linkscope.pipeline.settings import PipelineSettings
from linkscope.sources.base import SourceError
from linkscope.sources.fixture import FixtureSource


def test_canonical_factory_has_explicit_constructor_controls_and_injected_sources_keep_identity():
    calls = []
    source = object()
    def factory(**kwargs):
        calls.append(kwargs)
        return source
    with session_runtime(source_factory=factory):
        assert runner.resolve_source(" AHREFS ", exact_nonspam_row_budget=120,
                                     classification_profile="vendor-context-v1") is source
        assert runner.resolve_source("live") is source
        assert runner.resolve_source(source) is source
        assert isinstance(runner.resolve_source("fixture"), FixtureSource)
        assert isinstance(runner.resolve_source(None), FixtureSource)
    assert calls == [
        {"exact_nonspam_row_budget": 120, "classification_profile": "vendor-context-v1"},
        {"exact_nonspam_row_budget": 0, "classification_profile": None},
    ]
    assert source_descriptor(" AHREFS ") == {"kind": "ahrefs"}
    assert source_descriptor("live") == {"kind": "ahrefs"}
    assert source_descriptor(source)["kind"] == "builtins.object"
    assert active_session_source() is None


def test_factory_returning_none_refuses_instead_of_falling_back_to_real_source():
    with session_runtime(source_factory=lambda **_kwargs: None):
        with pytest.raises(SourceError, match="did not return"):
            runner.resolve_source("ahrefs")


def test_session_is_copied_nested_reset_thread_isolated_and_exception_safe(tmp_path):
    original = write_run_start(tmp_path, 1000.0)
    pristine = dict(original)
    outer_source, inner_source = object(), object()
    seen = []
    with session_runtime(source_factory=lambda **_kwargs: outer_source, run_start=original):
        original["invocation_id"] = "b" * 32
        returned = active_session_clock()
        assert returned == pristine
        returned["started_unix"] = 999.0
        assert active_session_clock() == pristine
        thread = threading.Thread(target=lambda: seen.append((active_session_clock(), active_session_source())))
        thread.start()
        thread.join()
        assert seen == [(None, None)]
        with pytest.raises(RuntimeError, match="synthetic"):
            with session_runtime(source_factory=lambda **_kwargs: inner_source):
                assert active_session_clock() is None
                assert active_session_source() is inner_source
                raise RuntimeError("synthetic")
        assert active_session_clock() == pristine
        assert active_session_source() is outer_source
    assert active_session_clock() is None and active_session_source() is None


@pytest.mark.parametrize("route", ["saved", "continuation", "classify", "narrative", "report"])
def test_source_free_routes_never_construct_a_source(route):
    def bomb(**_kwargs):
        pytest.fail("source-free suffix called the source factory")
    controls = SimpleNamespace(rebuild_saved=route == "saved", continue_classification=route == "continuation")
    calls = SimpleNamespace(stages=lambda: SimpleNamespace(collect="collect"), resolve_source=bomb)
    cfg = PipelineSettings(geo="tier1", vertical="standard", classification_mode="host")
    with session_runtime(source_factory=bomb):
        assert _admission._resolve_admitted_source(
            SimpleNamespace(source="ahrefs"), cfg, controls,
            {"collect": route in {"saved", "continuation"}}, calls,
        ) is None


def test_real_admission_preserves_canonical_manifest_clock_and_saved_classify_is_source_free(tmp_path, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    original = write_run_start(tmp_path / "clock", now[0])
    acquired = []
    stages = []
    synthetic_ram_marker = "synthetic-session-only-not-a-key"
    def factory(**kwargs):
        assert synthetic_ram_marker
        acquired.append(kwargs)
        return object()
    def collect(**kwargs):
        assert read_run_start(kwargs["dest"].parent) == original
        stages.append(kwargs["source"])
        payload = {"schema_version": "1.0", "run_id": kwargs["run_id"],
                   "client": {"domain": kwargs["domain"]},
                   "competitors": [{"domain": host} for host in ("a.test", "b.test", "c.test")],
                   "diagnostics": []}
        write_json_atomic(kwargs["dest"], payload)
        return payload, None
    def classify(raw, **kwargs):
        payload = {"schema_version": "1.0", "run_id": kwargs["run_id"], "donors": []}
        write_json_atomic(kwargs["dest"], payload)
        return payload
    monkeypatch.setattr(runner, "run_collect", collect)
    monkeypatch.setattr(runner, "run_classify", classify)
    settings = {"geo": "tier1", "vertical": "standard", "country_code": "US"}
    with session_runtime(source_factory=factory, run_start=original):
        for phase, elapsed in (("discovery", 0), ("collection", 900)):
            now[0] = original["started_unix"] + elapsed
            result = runner.run_pipeline("client.example", ["a.test", "b.test", "c.test"], settings,
                                         source="ahrefs", outdir=tmp_path / phase, stop_after="collect")
            assert result.error is None, result.error
            manifest = json.loads((tmp_path / phase / "run-manifest.json").read_text())
            assert manifest["input"]["source"] == {"kind": "ahrefs"}
            assert read_run_start(tmp_path / phase) == original
        saved = runner.run_pipeline("client.example", ["a.test", "b.test", "c.test"], settings,
                                    source="ahrefs", outdir=tmp_path / "collection",
                                    rebuild_saved=True, force_from="classify", stop_after="classify")
        assert saved.error is None, saved.error
        assert saved.ran == ("classify",)
        assert read_run_start(tmp_path / "collection") == original
    assert len(acquired) == 2 and len(stages) == 2
    for path in tmp_path.rglob("*.json"):
        assert synthetic_ram_marker not in path.read_text()


def test_manifest_policy_comes_from_current_policy_owner_without_changing_off_descriptor():
    off = PipelineSettings(geo="tier1", vertical="standard")
    host = PipelineSettings(geo="tier1", vertical="standard", classification_mode="host")
    off_descriptor = settings_descriptor(off)
    host_descriptor = settings_descriptor(host)
    assert "classification" not in off_descriptor
    assert host_descriptor["classification"]["merge_policy"] == policy_descriptor()["id"]
    assert policy_descriptor()["id"] == "vendor-host-evidence-v3"
    assert policy_descriptor()["version"] == 3
    assert {key: value for key, value in host_descriptor.items() if key != "classification"} == off_descriptor
