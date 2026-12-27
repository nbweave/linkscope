"""Bound budget-only host report suffixes preserve computed finance and identity."""

import json
from copy import copy, deepcopy
from decimal import Decimal
from pathlib import Path

import pytest

from linkscope.launch import runtime, session, session_protocol as protocol, spec
from linkscope.launch.inputs import LaunchError
from linkscope.narrative.providers import FakeNarrativeProvider
from linkscope.pipeline import runner
from linkscope.pipeline.io import write_json_atomic
from linkscope.pipeline.settings import PipelineSettings
from tests.test_automatic_launch_session import RIVALS, scan_secret

UPSTREAM = ("raw.json", "classified.json", "analysis.json", "tariffs.json", "forecast.json", "plan.json")


@pytest.fixture
def guarded_children(monkeypatch):
    original = runtime.invoke
    calls = []
    bootstrap = (
        "import runpy,sys;from tools.offline_tests import _deny_network;"
        "sys.addaudithook(_deny_network);sys.argv=sys.argv[1:];"
        "runpy.run_module(sys.argv[0],run_name='__main__')"
    )
    def invoke(args, **kwargs):
        assert "AHREFS_API_KEY" not in kwargs["env"]
        calls.append(tuple(args))
        return original([args[0], "-c", bootstrap, *args[2:]], **kwargs)
    monkeypatch.setattr(runtime, "invoke", invoke)
    return calls


def seed(**changes):
    return {"domain":"client.example", "geo":"tier1", "vertical":"standard", "country_code":"US",
            "source":"fixture", "output":"host", "classification":"off", "competitors":list(RIVALS),
            "client_budget":"500.00", **changes}


def pending(tmp_path, *, no_budget=False, **changes):
    run = tmp_path / "run"
    def host(state):
        if state["status"] == "AWAITING_HOST_RESPONSE":
            protocol.send(run, "close")
    value = seed(**changes)
    if no_budget:
        value.pop("client_budget")
    result = session.automatic(value, run,
                               key_reader=lambda: pytest.fail("offline key input"), emit=host)
    assert result["status"] == "CANCELLED", result
    outdir, handoff = run / "pipeline", run / "pipeline" / ".narrative-handoff"
    identity = json.loads((handoff / "identity.json").read_text())
    packet = json.loads((handoff / "evidence.json").read_text())
    write_json_atomic(handoff / "response.json", FakeNarrativeProvider().generate(packet, identity))
    return run, outdir, handoff


def identity(outdir):
    document = json.loads((outdir / "run-manifest.json").read_text())
    return {name:document[name] for name in ("fingerprint", "hashes", "input", "created_by_run_id")}


@pytest.mark.parametrize("changes", [
    {}, {"client_budget":"550.55"}, {"client_budget":"580.00"},
    {"geo":"tier2", "country_code":"DE", "currency":"EUR", "client_budget":"400.00"},
    {"geo":"emerging", "country_code":"BR", "currency":"USD", "client_budget":"250.00"},
])
def test_budget_host_actual_child_report_preserves_original_computed_finance(tmp_path, guarded_children, changes):
    run, outdir, handoff = pending(tmp_path, **changes)
    before = {name:(outdir / name).read_bytes() for name in UPSTREAM}
    before_clock = (outdir / "run-start.json").read_bytes()
    before_input = (run / "launch-input.json").read_bytes()
    before_manifest = identity(outdir)
    result = runtime.finish(run)
    assert result["status"] != "FAILED", result
    assert result["provisional_report"] == str(outdir / "report.xlsx")
    assert result["client_approved"] is False
    assert before == {name:(outdir / name).read_bytes() for name in UPSTREAM}
    assert before_clock == (outdir / "run-start.json").read_bytes()
    assert before_input == (run / "launch-input.json").read_bytes()
    assert before_manifest == identity(outdir)
    assert not (run / "tariff-targets.json").exists()
    tariffs = json.loads((outdir / "tariffs.json").read_text())
    assert tariffs["target_mapping"]["mode"] == "competitor_proposal"
    assert tariffs["target_mapping"]["complete"] is False
    assert tariffs["target_mapping"]["delivery_authority"] is False
    assert tariffs["target_mapping"]["target_input_sha256"] is None
    assert Decimal(str(tariffs["tariffs"]["starter"]["target_amount"])) == Decimal(changes.get("client_budget", "500.00"))
    assert guarded_children[-1][2] == "linkscope.pipeline"
    assert "--force-from=report" in guarded_children[-1]
    assert all(not item.startswith("--tariff-targets=") for item in guarded_children[-1])


@pytest.mark.parametrize("name", ["raw.json", "classified.json", "analysis.json", "tariffs.json", "forecast.json", "plan.json", "run-start.json"])
def test_budget_host_changed_original_artifact_refuses_before_children(tmp_path, guarded_children, name):
    run, outdir, _handoff = pending(tmp_path)
    path = outdir / name
    if name == "run-start.json":
        clock = json.loads(path.read_text())
        clock["invocation_id"] = "0" * 32
        write_json_atomic(path, clock)
    else:
        path.write_bytes(path.read_bytes() + b" ")
    before = len(guarded_children)
    with pytest.raises(LaunchError):
        runtime.finish(run)
    assert len(guarded_children) == before
    assert not (outdir / "report.xlsx").exists()
    assert not (run / "finish-result.json").exists()


def test_generic_fresh_core_budget_host_still_refuses(tmp_path):
    cfg = PipelineSettings(geo="tier1", vertical="standard", client_budget=500, narrative_mode="host")
    with pytest.raises(runner.PipelineError, match="budget-only requires"):
        cfg.collect_mapping()
    result = runner.run_pipeline("client.example", RIVALS, source="fixture", outdir=tmp_path,
                                 geo="tier1", vertical="standard", client_budget=500, narrative_mode="host")
    assert result.error and "budget-only requires" in result.error
    assert not (tmp_path / "raw.json").exists()


def test_legacy_wrapper_and_fresh_fake_budget_shape_refuse():
    with pytest.raises(LaunchError, match="explicit starter"):
        spec.normalize(seed(version=1))
    with pytest.raises(LaunchError):
        spec.normalize_automatic(seed(output="fake"))


def test_fresh_fake_budget_refuses_before_key_source_or_run(monkeypatch, tmp_path):
    from linkscope.sources import ahrefs
    monkeypatch.setattr(ahrefs, "AhrefsSource", lambda **kwargs:pytest.fail("unsupported fake source"))
    with pytest.raises(LaunchError):
        session.automatic(seed(source="ahrefs", output="fake", donor_reads=False), tmp_path / "run",
                          key_reader=lambda:pytest.fail("unsupported fake key"))
    assert not (tmp_path / "run").exists()


def test_caller_supplied_truthy_flag_cannot_bypass_generic_guard():
    cfg = PipelineSettings(geo="tier1", vertical="standard", client_budget=500, narrative_mode="host")
    cfg._budget_host_report_admission = True
    with pytest.raises(runner.PipelineError, match="budget-only requires"):
        cfg.collect_mapping()


@pytest.mark.parametrize("budget", ["499.99", "638.51"])
def test_existing_invalid_budget_ranges_do_not_reach_host_authoring(tmp_path, guarded_children, budget):
    states = []
    result = session.automatic(seed(client_budget=budget), tmp_path / "run", emit=lambda state:states.append(state["status"]))
    assert result["status"] == "FAILED"
    assert "AWAITING_HOST_RESPONSE" not in states
    assert not (tmp_path / "run" / "pipeline" / "report.xlsx").exists()
    assert guarded_children == []


def test_original_budget_input_and_manifest_tampering_refuse(tmp_path, guarded_children):
    run, outdir, _handoff = pending(tmp_path)
    original = (run / "launch-input.json").read_bytes()
    request = json.loads(original)
    request["client_budget"] = "550.00"
    write_json_atomic(run / "launch-input.json", request)
    before = len(guarded_children)
    with pytest.raises(LaunchError):
        runtime.finish(run)
    assert len(guarded_children) == before
    (run / "launch-input.json").write_bytes(original)
    manifest = json.loads((outdir / "run-manifest.json").read_text())
    manifest["input"]["settings"]["tariff"]["client_budget"]["amount"] = 550
    write_json_atomic(outdir / "run-manifest.json", manifest)
    with pytest.raises(LaunchError):
        runtime.finish(run)
    assert not (outdir / "report.xlsx").exists()


@pytest.mark.parametrize("no_budget", [False, True])
@pytest.mark.parametrize("field", ["created_by_run_id", "input", "hashes", "fingerprint", "manifest_version", "run_mode", "client_output_eligible"])
def test_frozen_host_manifest_identity_refuses_before_children(tmp_path, guarded_children, no_budget, field):
    run, outdir, _handoff = pending(tmp_path, no_budget=no_budget)
    path = outdir / "run-manifest.json"
    document = json.loads(path.read_text())
    if field == "input":
        document[field]["domain"] = "foreign.example"
    elif field == "hashes":
        document[field]["domain_sha256"] = "a" * 64
    else:
        document[field] = {"created_by_run_id":"foreign-run", "fingerprint":"a" * 64,
                           "manifest_version":"2.0.0", "run_mode":"reference_only", "client_output_eligible":True}[field]
    write_json_atomic(path, document)
    before = len(guarded_children)
    with pytest.raises(LaunchError):
        runtime.finish(run)
    assert len(guarded_children) == before
    assert not (outdir / "report.xlsx").exists()
    assert not (run / "finish-result.json").exists()


@pytest.mark.parametrize("no_budget", [False, True])
def test_manifest_changed_during_prepare_never_becomes_original_checkpoint(monkeypatch, tmp_path, guarded_children, no_budget):
    original = runtime.offline_invoke
    def invoke(args, **kwargs):
        result = original(args, **kwargs)
        if args[2:4] == ["linkscope.narrative", "prepare"]:
            path = tmp_path / "run" / "pipeline" / "run-manifest.json"
            manifest = json.loads(path.read_text())
            manifest["created_by_run_id"] = "changed-during-prepare"
            write_json_atomic(path, manifest)
        return result
    monkeypatch.setattr(runtime, "offline_invoke", invoke)
    value = seed()
    if no_budget:
        value.pop("client_budget")
    result = session.automatic(value, tmp_path / "run")
    assert result["status"] == "FAILED"
    assert not (tmp_path / "run" / "host-state.json").exists()


def test_manifest_changed_during_report_aborts_only_fresh_report(monkeypatch, tmp_path, guarded_children):
    run, outdir, _handoff = pending(tmp_path)
    before = {name:(outdir / name).read_bytes() for name in UPSTREAM}
    original = runtime.offline_invoke
    def invoke(args, **kwargs):
        result = original(args, **kwargs)
        if args[2] == "linkscope.pipeline":
            assert (outdir / "report.xlsx").exists()
            path = outdir / "run-manifest.json"
            manifest = json.loads(path.read_text())
            manifest["created_by_run_id"] = "changed-during-report"
            write_json_atomic(path, manifest)
        return result
    monkeypatch.setattr(runtime, "offline_invoke", invoke)
    with pytest.raises(LaunchError, match="fresh publication aborted"):
        runtime.finish(run)
    assert before == {name:(outdir / name).read_bytes() for name in UPSTREAM}
    assert not (outdir / "report.xlsx").exists()
    assert not (outdir / "report-binding.json").exists()
    assert not (run / "finish-result.json").exists()


def test_private_fact_is_not_copyable_and_settings_changes_invalidate_it(tmp_path, guarded_children):
    from linkscope.pipeline import _budget_host_continuation as capability
    _run, outdir, _handoff = pending(tmp_path)
    cfg = PipelineSettings(geo="tier1", vertical="standard", currency="USD", client_budget=Decimal("500.00"),
                           client_budget_currency="USD", country_code="US", narrative_mode="host", delivery_level="demo",
                           exact_nonspam_row_budget=10000, extra={"preflight_unknown":"warn"})
    assert capability.admit(cfg, outdir)
    assert capability.admitted(cfg)
    assert not capability.admitted(copy(cfg))
    assert not capability.admitted(deepcopy(cfg))
    cfg.currency = "EUR"
    assert not capability.admitted(cfg)
    cfg.currency = "USD"
    assert capability.admitted(cfg)
    assert not capability.admit(cfg, tmp_path / "foreign")
    assert not capability.admitted(cfg)


@pytest.mark.parametrize("classification", ["off", "host"])
def test_live_fixture_budget_continuation_has_no_source_replay(monkeypatch, tmp_path, guarded_children, classification):
    from datetime import date
    from linkscope.pipeline import _vendor_classification_jobs as jobs
    from linkscope.sources import ahrefs
    from tests.offline_ahrefs import DUMMY_API_KEY
    from tests.test_vendor_context_collection import ContextTransport

    original_source = ahrefs.AhrefsSource
    sources = []
    def factory(**kwargs):
        source = original_source(transport=ContextTransport(), retries=0, today=date(2026, 9, 15), **kwargs)
        sources.append(source)
        return source
    monkeypatch.setattr(ahrefs, "AhrefsSource", factory)
    run = tmp_path / "run"
    snapshots = []
    def host(state):
        if state["status"] == "AWAITING_CLASSIFICATION_RESPONSE":
            queue = run / "pipeline" / ".classification-jobs"
            jobs.capability(queue, adapter_id="synthetic-budget-continuation", model_subagents=True,
                            capacity=10, available_workers=10)
            index = 0
            while True:
                worker = "synthetic-worker-%s" % index
                claim = jobs.claim(queue, worker_id=worker)
                if claim is None:
                    break
                index += 1
                args = {"job_id":claim["job_id"], "lease_id":claim["lease_id"], "worker_id":worker}
                jobs.started(queue, **args, observation_kind="host_turn_started")
                packet = json.loads(Path(claim["packet_path"]).read_text())
                results = [{"donor_id":donor["donor_id"], "category":"other", "confidence":"low",
                            "reason":"Synthetic offline abstention.", "evidence_refs":[], "network_refs":[]}
                           for donor in packet["donors"]]
                response = {"contract":jobs.SHARD_CONTRACT,
                            **{name:claim[name] for name in ("session_sha256", "job_id", "lease_id", "attempt", "packet_sha256")},
                            "results":results}
                write_json_atomic(Path(claim["response_path"]), response)
                jobs.ended(queue, **args, observation_kind="host_turn_ended")
                jobs.complete(queue, **args)
            protocol.send(run, "continue")
        elif state["status"] == "AWAITING_HOST_RESPONSE":
            outdir = run / "pipeline"
            snapshots.append({name:(outdir / name).read_bytes() for name in UPSTREAM})
            handoff = Path(state["result"]["handoff"])
            identity = json.loads((handoff / "identity.json").read_text())
            packet = json.loads((handoff / "evidence.json").read_text())
            write_json_atomic(handoff / "response.json", FakeNarrativeProvider().generate(packet, identity))
            protocol.send(run, "continue")
    result = session.automatic(seed(source="ahrefs", classification=classification, donor_reads=False), run,
                               key_reader=lambda:DUMMY_API_KEY, emit=host)
    assert result["status"] == "FINISHED", result
    assert len(sources) == 1
    assert snapshots == [{name:(run / "pipeline" / name).read_bytes() for name in UPSTREAM}]
    assert result["result"]["provisional_report"] and result["result"]["client_approved"] is False
    assert all("AHREFS_API_KEY" not in item for call in guarded_children for item in call)
    assert not (run / "tariff-targets.json").exists()
    scan_secret(run, [result])
