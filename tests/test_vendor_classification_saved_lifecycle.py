"""Independent historical-host wrapper falsifier against the asserted candidate.

Only synthetic source/host entry points are injected. Real launcher, runner,
manifest, snapshot and classification owners make every lifecycle decision.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from linkscope.launch import runtime, security, spec
from linkscope.launch.inputs import LaunchError
from linkscope.pipeline import runner, vendor_classification as vendor
from linkscope.pipeline import _admission
from tests.test_narrative_protocol import _write_legacy_start
from tests.donor_read_fakes import write_author_response
from tests.offline_ahrefs import block_sockets
from tests.test_portable_launch_vendor_classification import seed, through_plan
from tests.test_vendor_classification_continuation import bomb, predicted
from tests.test_vendor_context_collection import complete, read

PRODUCTION_ROOT = Path(runtime.__file__).resolve().parents[2]
TEST_ROOT = Path(__file__).resolve().parents[1]
PROTECTED_TESTS = (
    "tests/test_vendor_context_collection.py",
    "tests/test_vendor_classification_continuation.py",
    "tests/test_portable_launch_vendor_classification.py",
    "tests/test_donor_read_admission.py",
)
PROTECTED_PRODUCTION = (
    "linkscope/launch/runtime.py", "linkscope/launch/spec.py", "linkscope/launch/cli.py",
    "linkscope/pipeline/vendor_classification.py", "linkscope/pipeline/_vendor_classification_context.py",
    "linkscope/pipeline/_vendor_classification_merge.py", "linkscope/pipeline/_vendor_classification_response.py",
    "linkscope/pipeline/_admission.py", "linkscope/pipeline/_execution.py", "linkscope/pipeline/_run_state.py",
    "linkscope/pipeline/runner.py", "linkscope/pipeline/settings.py", "linkscope/pipeline/manifest.py",
    "linkscope/pipeline/_run_start.py", "linkscope/pipeline/deadline.py", "linkscope/pipeline/tariff_delivery.py",
    "linkscope/pipeline/__main__.py", "linkscope/pipeline/_cli_arguments.py",
    "linkscope/sources/ahrefs.py", "linkscope/sources/classification_profiles.py",
    "linkscope/sources/vendor_link_context.py", "linkscope/budget/gate.py", "linkscope/collect/_subjects.py",
    "design/schemas/vendor-classification-response.schema.json",
    "docs/contracts/vendor-classification-prompt-v1.xml",
)


def hashes():
    paths = [PRODUCTION_ROOT / name for name in PROTECTED_PRODUCTION]
    paths += [root / name for root in (PRODUCTION_ROOT, TEST_ROOT) for name in PROTECTED_TESTS]
    return {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}


@pytest.fixture(autouse=True)
def exact_candidate_and_offline(monkeypatch):
    for module in (runtime, runner, vendor):
        assert Path(module.__file__).resolve().is_relative_to(PRODUCTION_ROOT), module.__file__
    before = hashes()
    # These historical-expiry tests deliberately produce v1 before any
    # handoff is bound. Ordinary fresh producers retain their v2 default.
    monkeypatch.setattr(_admission, "write_run_start", lambda outdir, started:
                        _write_legacy_start(outdir, started, invocation_id=uuid4().hex))
    with block_sockets():
        yield
    assert hashes() == before, "candidate or frozen existing tests changed during the falsifier"


def closed_origin(tmp_path, monkeypatch, *, dom):
    """Establish a successful actual prefix/classification/narrative/report first."""
    if dom:
        run, outdir, handoff, narrative, observations = through_plan(tmp_path, monkeypatch, no_budget=True)
    else:
        from tests.test_portable_launch_vendor_classification import install_children

        observations = install_children(monkeypatch, reads=False)
        value = seed(no_budget=True)
        value["donor_reads"] = False
        run = spec.save(value, tmp_path / "origin")
        started = runtime.start(run)
        assert started["status"] == "AWAITING_CLASSIFICATION_RESPONSE", started
        outdir, handoff = run / "pipeline", Path(started["handoff"])
        complete(handoff, predictions=predicted)
        continued = runtime.continue_classification(run)
        assert continued["status"] == "AWAITING_HOST_RESPONSE", continued
        narrative = outdir / ".narrative-handoff"
    write_author_response(narrative)
    finished = runtime.finish(run)
    assert finished["status"] != "FAILED", finished
    assert finished.get("report") is None and finished.get("provisional_report")
    assert (outdir / "report.xlsx").is_file() and (outdir / "report-binding.json").is_file()
    assert vendor.cached_classification_valid(outdir, cfg=SimpleNamespace(classification_handoff=None))
    assert not (run / "tariff-targets.json").exists()
    return run, outdir, observations


def prohibit_reauthoring_and_source(monkeypatch):
    monkeypatch.setattr(runner, "resolve_source", bomb)
    monkeypatch.setattr(security, "authorize", bomb)
    monkeypatch.setattr(vendor, "prepare_handoff", bomb)
    monkeypatch.setattr(vendor, "apply_handoff", bomb)
    calls = []
    original = runtime.invoke

    def invoke(args, **kwargs):
        calls.append(list(args))
        assert args[2] != "linkscope.pipeline.vendor_classification", "historical data is not fresh host authoring"
        assert "--continue-classification" not in args
        return original(args, **kwargs)

    monkeypatch.setattr(runtime, "invoke", invoke)
    return calls


def saved_input(origin):
    value = seed(no_budget=True)
    value["saved_from"] = str(origin)
    # No donor_reads=True: that would request fresh page reads on a saved
    # source. Its existing historical policy must be inherited as identity.
    return value


def assert_historical_plan(run, origin, old_clock, child_calls):
    outdir = run / "pipeline"
    for name in ("raw.json", "classified.json", "vendor-context.json", "classification-baseline.json",
                 "vendor-classification.json", "vendor-classification-seal.json", "classification-prefix.json"):
        assert (outdir / name).read_bytes() == (origin / name).read_bytes(), name
    original_manifest = read(origin / "run-manifest.json")
    fresh_manifest = read(outdir / "run-manifest.json")
    assert fresh_manifest["input"] == original_manifest["input"]
    assert fresh_manifest["hashes"] == original_manifest["hashes"]
    clock = read(outdir / "run-start.json")
    assert clock["invocation_id"] != old_clock["invocation_id"]
    assert clock["started_unix"] > old_clock["deadline_unix"]
    assert clock["deadline_unix"] == clock["started_unix"] + 300
    assert read(outdir / "analysis.json")["run_id"] != read(origin / "analysis.json")["run_id"]
    assert not (run / "classification-state.json").exists()
    assert not (run / "classification-prefix-result.json").exists()
    assert (run / "host-state.json").is_file() and (run / "pipeline-result.json").is_file()
    first = child_calls[0]
    assert "--rebuild-saved" in first and "--stop-after=classify" not in first
    assert any(arg == "--stop-after=plan" for arg in first)
    assert vendor.cached_classification_valid(outdir, cfg=SimpleNamespace(classification_handoff=None))


def test_closed_historical_snapshot_is_valid_without_an_active_clock(tmp_path, monkeypatch):
    _, origin, _ = closed_origin(tmp_path, monkeypatch, dom=True)
    old_clock = read(origin / "run-start.json")
    monkeypatch.setattr(time, "time", lambda: old_clock["deadline_unix"] + 10)
    target = tmp_path / "snapshot"
    target.mkdir()
    prohibit_reauthoring_and_source(monkeypatch)
    runtime.copy_saved(origin, target)
    assert not (target / "run-start.json").exists()
    assert vendor.cached_classification_valid(target, cfg=SimpleNamespace(classification_handoff=None))
    assert read(target / "run-manifest.json")["input"]["settings"]["donor_reads"] == \
        read(origin / "run-manifest.json")["input"]["settings"]["donor_reads"]
    assert (target / "classified.json").read_bytes() == (origin / "classified.json").read_bytes()


def test_saved_dom_off_host_data_goes_directly_to_fresh_narrative_plan(tmp_path, monkeypatch):
    _, origin, observations = closed_origin(tmp_path, monkeypatch, dom=False)
    old_clock = read(origin / "run-start.json")
    monkeypatch.setattr(time, "time", lambda: old_clock["deadline_unix"] + 10)
    child_calls = prohibit_reauthoring_and_source(monkeypatch)
    run = spec.save(saved_input(origin), tmp_path / "saved")
    started = runtime.start(run)
    assert started["status"] == "AWAITING_HOST_RESPONSE", (started["status"], started.get("error"))
    assert_historical_plan(run, origin, old_clock, child_calls)
    assert len(observations[2]) == 1


def test_saved_ordinary_dom_on_host_data_preserves_policy_without_new_reads(tmp_path, monkeypatch):
    _, origin, observations = closed_origin(tmp_path, monkeypatch, dom=True)
    old_clock = read(origin / "run-start.json")
    record, book = observations[-1]
    original_reads = (len(record.constructions), len(book.factory_calls))
    monkeypatch.setattr(time, "time", lambda: old_clock["deadline_unix"] + 10)
    child_calls = prohibit_reauthoring_and_source(monkeypatch)
    run = spec.save(saved_input(origin), tmp_path / "saved")
    started = runtime.start(run)
    assert started["status"] == "AWAITING_HOST_RESPONSE", (started["status"], started.get("error"))
    assert_historical_plan(run, origin, old_clock, child_calls)
    assert original_reads == (len(record.constructions), len(book.factory_calls))
    assert (run / "pipeline" / "donor-reads.json").read_bytes() == (origin / "donor-reads.json").read_bytes()
    original_policy = read(origin / "run-manifest.json")["input"]["settings"]["donor_reads"]
    assert any(arg == "--donor-reads=" + original_policy["policy_id"] for arg in child_calls[0])


def test_changed_and_incomplete_historical_chains_refuse_before_saved_children(tmp_path, monkeypatch):
    _, origin, _ = closed_origin(tmp_path, monkeypatch, dom=False)
    original_bytes = {name: (origin / name).read_bytes() for name in ("raw.json", "classified.json", "run-start.json")}
    for kind in ("changed-context", "missing-response"):
        snapshot = tmp_path / kind
        snapshot.mkdir()
        runtime.copy_saved(origin, snapshot)
        assert vendor.cached_classification_valid(snapshot, cfg=SimpleNamespace(classification_handoff=None))
        if kind == "changed-context":
            path = snapshot / "vendor-context.json"
            path.write_bytes(path.read_bytes() + b" ")
        else:
            (snapshot / vendor.HANDOFF_NAME / "response.json").unlink()
        assert not vendor.cached_classification_valid(snapshot, cfg=SimpleNamespace(classification_handoff=None))
        run = spec.save(saved_input(snapshot), tmp_path / (kind + "-saved"))
        with monkeypatch.context() as current:
            current.setattr(runtime, "invoke", bomb)
            current.setattr(runner, "resolve_source", bomb)
            current.setattr(security, "authorize", bomb)
            with pytest.raises(LaunchError, match="classification chain is incomplete or changed"):
                runtime.start(run)
        assert not (run / "pipeline" / "raw.json").exists()
        assert not (run / "pipeline" / "run-start.json").exists()
    assert original_bytes == {name: (origin / name).read_bytes() for name in original_bytes}
