"""Independent actual-child launcher tests for both host authoring phases.

No child process, environment, live provider or credential is used. Canonical
CLI entrypoints execute in-process over the real synthetic source/DOM fakes.
"""

from __future__ import annotations

from contextlib import contextmanager, redirect_stderr, redirect_stdout
import importlib
import io
import json
from pathlib import Path
import time

import openpyxl
import pytest

from linkscope.launch import cli, runtime, security, spec
from linkscope.launch.inputs import LaunchError
from linkscope.pipeline import runner
from linkscope.pipeline.deadline import GLOBAL_DEADLINE_SECONDS
from tests.donor_read_fakes import TARGETS, write_author_response
from tests.offline_ahrefs import block_sockets
from tests.test_vendor_context_collection import (
    CLIENT, RIVALS, complete, install_dom, owner, read, source,
)
from tests.test_vendor_classification_continuation import bomb, predicted

UPSTREAMS = ("raw.json", "classified.json", "analysis.json", "tariffs.json", "forecast.json", "plan.json")


@pytest.fixture(autouse=True)
def offline():
    with block_sockets():
        yield


def seed(*, classification=True, no_budget=False):
    value = dict(
        version=1, domain=CLIENT, competitors=list(RIVALS), geo="tier1", vertical="standard",
        currency="USD", country_code="AE", source="ahrefs", output="host",
        backlink_sample_limit=100, top_pages_limit=25, organic_keywords_limit=25,
        exact_nonspam_row_budget=10,
    )
    if classification:
        value["classification"] = "host"
    if not no_budget:
        value["tariff_targets"] = dict(TARGETS)
    return value


def install_children(monkeypatch, *, context=True, reads=True):
    calls, scopes, factories, environments = [], [], [], []

    def authorize(scope):
        scopes.append(scope)
        return security.Permit(spec.fingerprint(scope), time.monotonic())

    @contextmanager
    def child_environment(*, live=False, **_kwargs):
        environments.append(live)
        yield {}, lambda text: text

    def factory(selected, **kwargs):
        factories.append((selected, dict(kwargs)))
        return source(context=context)

    def invoke(args, *, env=None, redact=None, timeout=GLOBAL_DEADLINE_SECONDS):
        assert env == {} and (timeout is None or 0 < timeout <= GLOBAL_DEADLINE_SECONDS)
        calls.append(list(args))
        module, arguments = args[2], list(args[3:])
        if module == "linkscope.pipeline":
            entry = importlib.import_module("linkscope.pipeline.__main__").main
        elif module == "linkscope.narrative":
            entry = importlib.import_module("linkscope.narrative.cli").main
        elif module == "linkscope.pipeline.vendor_classification":
            entry = owner().main
        else:
            raise AssertionError(f"Unexpected canonical child {module}")
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            try:
                code = entry(arguments)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return runtime.InvokeResult(int(code or 0), output.getvalue(), errors.getvalue())

    monkeypatch.setattr(security, "authorize", authorize)
    monkeypatch.setattr(security, "child_environment", child_environment)
    monkeypatch.setattr(security, "hidden_key", bomb)
    monkeypatch.setattr(runtime, "invoke", invoke)
    monkeypatch.setattr(runner, "resolve_source", factory)
    dom = install_dom(monkeypatch) if reads else None
    return calls, scopes, factories, environments, dom


def start_host(tmp_path, monkeypatch, *, no_budget=False):
    owner()
    observations = install_children(monkeypatch)
    run = spec.save(seed(no_budget=no_budget), tmp_path / "run")
    started = runtime.start(run)
    assert started["status"] == "AWAITING_CLASSIFICATION_RESPONSE", started
    outdir = run / "pipeline"
    handoff = Path(started["handoff"])
    assert handoff.is_dir()
    assert (outdir / "classification-baseline.json").is_file()
    assert not (outdir / "analysis.json").exists()
    assert (run / "classification-prefix-result.json").is_file()
    assert not (run / "pipeline-result.json").exists()
    return run, outdir, handoff, started, observations


def through_plan(tmp_path, monkeypatch, *, no_budget=False):
    run, outdir, handoff, started, observations = start_host(tmp_path, monkeypatch, no_budget=no_budget)
    complete(handoff, predictions=predicted)
    continued = runtime.continue_classification(run)
    assert continued["status"] == "AWAITING_HOST_RESPONSE", continued
    narrative = outdir / ".narrative-handoff"
    assert (narrative / "identity.json").is_file()
    assert (outdir / "analysis.json").is_file()
    return run, outdir, handoff, narrative, observations


def test_legacy_saved_launch_input_without_classification_stays_off(tmp_path):
    run = spec.save(seed(classification=False), tmp_path / "legacy")
    stored = read(run / "launch-input.json")
    assert "classification" not in stored or stored["classification"] == "off"
    assert spec.load(run).get("classification", "off") == "off"


def test_explicit_legacy_finite_clock_still_bounds_the_child_timeout(tmp_path):
    start = time.time() - 25
    path = tmp_path / "run-start.json"
    path.write_text(json.dumps({"version": "1.0.0", "invocation_id": "a" * 32,
                               "started_unix": start, "deadline_unix": start + GLOBAL_DEADLINE_SECONDS}))
    remaining = runtime.remaining_time(tmp_path)
    assert 0 < remaining <= GLOBAL_DEADLINE_SECONDS - 25
    before = path.read_bytes()
    assert runtime.remaining_time(tmp_path) <= remaining
    assert path.read_bytes() == before


def test_supplied_budget_without_exact_targets_positive_control_still_refuses():
    value = seed(classification=False, no_budget=True)
    value["client_budget"] = "500"
    with pytest.raises(LaunchError):
        spec.normalize(value)


def test_off_legacy_host_narrative_positive_control_keeps_upstreams(tmp_path, monkeypatch):
    observations = install_children(monkeypatch, context=False, reads=False)
    value = seed(classification=False)
    value["donor_reads"] = False
    run = spec.save(value, tmp_path / "old-host")
    started = runtime.start(run)
    assert started["status"] == "AWAITING_HOST_RESPONSE", started
    outdir = run / "pipeline"
    upstreams = {name: (outdir / name).read_bytes() for name in UPSTREAMS}
    clock = (outdir / "run-start.json").read_bytes()
    write_author_response(outdir / ".narrative-handoff")
    monkeypatch.setattr(runner, "resolve_source", bomb)
    finished = runtime.finish(run)
    assert finished["status"] != "FAILED", finished
    assert (outdir / "report.xlsx").is_file()
    assert upstreams == {name: (outdir / name).read_bytes() for name in UPSTREAMS}
    assert (outdir / "run-start.json").read_bytes() == clock
    assert len(observations[2]) == 1


@pytest.mark.parametrize("monotonic_origin", [None, 100.0, 10000.0],
                         ids=["system-clock", "fresh-machine", "long-running-machine"])
def test_wrapper_selects_profile_once_keeps_dom_default_and_yields_before_analysis(
    tmp_path, monkeypatch, monotonic_origin,
):
    if monotonic_origin is not None:
        deadline_type = runner.RunDeadline
        monkeypatch.setattr(runner, "RunDeadline", lambda: deadline_type(clock=lambda: monotonic_origin))
    run, outdir, handoff, started, observations = start_host(tmp_path, monkeypatch)
    calls, scopes, factories, _environments, dom = observations
    assert len(factories) == len(scopes) == 1
    assert "classification_profile" in factories[0][1]
    selected = factories[0][1]["classification_profile"]
    assert getattr(selected, "id", selected) == "vendor-context-v1"
    assert "donor_reads" in scopes[0]
    assert scopes[0]["subjects"] == [CLIENT, *RIVALS]
    assert "--stop-after=classify" in calls[0]
    assert "--classification=host" in calls[0]
    record, book = dom
    assert record.calls("start") and record.calls("join") and record.calls("close")
    assert book.reader_calls > 0
    assert not (outdir / "report.xlsx").exists() and not (outdir / ".narrative-handoff").exists()
    assert started.get("report") is None and started.get("provisional_report") is None
    assert read(handoff / "packet.json")["unique_donors"] == 20
    assert spec.load(run)["classification"] == "host"


def test_two_host_phases_are_source_free_and_share_one_clock(tmp_path, monkeypatch):
    run, outdir, handoff, _, observations = start_host(tmp_path, monkeypatch)
    calls, scopes, factories, _environments, dom = observations
    record, book = dom
    original_clock = (outdir / "run-start.json").read_bytes()
    raw = (outdir / "raw.json").read_bytes()
    prefix_result = (run / "classification-prefix-result.json").read_bytes()
    attempt = (run / "pipeline-attempt.json").read_bytes()
    dom_count = (len(record.constructions), len(book.factory_calls))
    complete(handoff, predictions=predicted)
    monkeypatch.setattr(runner, "resolve_source", bomb)
    monkeypatch.setattr(security, "authorize", bomb)
    continued = runtime.continue_classification(run)
    assert continued["status"] == "AWAITING_HOST_RESPONSE", continued
    assert (run / "classification-prefix-result.json").read_bytes() == prefix_result
    assert (run / "pipeline-attempt.json").read_bytes() == attempt
    pipeline_result = (run / "pipeline-result.json").read_bytes()
    assert spec.fingerprint(read(run / "host-state.json")) in list(_walk(read(run / "pipeline-result.json")))
    assert len(factories) == len(scopes) == 1
    assert dom_count == (len(record.constructions), len(book.factory_calls))
    assert (outdir / "run-start.json").read_bytes() == original_clock
    assert (outdir / "raw.json").read_bytes() == raw
    assert any("--continue-classification" in call for call in calls)
    assert any(row["method"] == "llm" for row in read(outdir / "classified.json")["donors"])
    upstreams = {name: (outdir / name).read_bytes() for name in UPSTREAMS}
    write_author_response(outdir / ".narrative-handoff")
    finished = runtime.finish(run)
    assert finished["status"] != "FAILED", finished
    assert finished.get("report") is None and finished.get("provisional_report")
    assert upstreams == {name: (outdir / name).read_bytes() for name in UPSTREAMS}
    assert (outdir / "run-start.json").read_bytes() == original_clock
    assert (run / "pipeline-result.json").read_bytes() == pipeline_result
    assert len(factories) == 1 and dom_count == (len(record.constructions), len(book.factory_calls))
    book_file = openpyxl.load_workbook(outdir / "report.xlsx", data_only=False)
    try:
        assert book_file.sheetnames and (outdir / "report-binding.json").is_file()
    finally:
        book_file.close()


@pytest.mark.parametrize("artifact", ["raw.json", "vendor-context.json", "classification-baseline.json", "run-start.json"])
def test_wrapper_classification_continuation_refuses_drift_before_source_or_analysis(tmp_path, monkeypatch, artifact):
    run, outdir, handoff, _, observations = start_host(tmp_path, monkeypatch)
    complete(handoff)
    path = outdir / artifact
    path.write_bytes(path.read_bytes() + b" ")
    before = {name: (outdir / name).read_bytes() for name in ("raw.json", "classified.json", "run-start.json")}
    monkeypatch.setattr(runner, "resolve_source", bomb)
    monkeypatch.setattr(security, "authorize", bomb)
    with pytest.raises(LaunchError):
        runtime.continue_classification(run)
    assert not (outdir / "analysis.json").exists()
    assert before == {name: (outdir / name).read_bytes() for name in before}
    assert len(observations[2]) == 1


def test_retrying_start_cannot_repeat_collection_while_host_is_pending(tmp_path, monkeypatch):
    run, outdir, _, _, observations = start_host(tmp_path, monkeypatch)
    raw = (outdir / "raw.json").read_bytes()
    monkeypatch.setattr(runtime, "invoke", bomb)
    with pytest.raises(LaunchError):
        runtime.start(run)
    assert len(observations[2]) == 1 and (outdir / "raw.json").read_bytes() == raw


def test_same_count_competitor_swap_is_a_new_scope_not_a_continuation(tmp_path, monkeypatch):
    run, outdir, handoff, _, _ = start_host(tmp_path, monkeypatch)
    complete(handoff)
    launch = read(run / "launch-input.json")
    launch["competitors"][0] = "different-peer.example"
    (run / "launch-input.json").write_text(json.dumps(launch), encoding="utf-8")
    monkeypatch.setattr(runtime, "invoke", bomb)
    with pytest.raises(LaunchError):
        runtime.continue_classification(run)
    assert not (outdir / "analysis.json").exists()


def test_no_budget_two_phase_host_uses_automatic_proposal_without_invented_targets(tmp_path, monkeypatch):
    run, outdir, _, narrative, _ = through_plan(tmp_path, monkeypatch, no_budget=True)
    assert not (run / "tariff-targets.json").exists()
    assert spec.fingerprint(read(run / "host-state.json")) in list(_walk(read(run / "pipeline-result.json")))
    tariffs = read(outdir / "tariffs.json")
    text = json.dumps(tariffs)
    assert "competitor_proposal" in text and "operator_exact" not in text
    assert any(isinstance(item, dict) and item.get("complete") is False
               for item in _walk(tariffs))
    upstreams = {name: (outdir / name).read_bytes() for name in UPSTREAMS}
    write_author_response(narrative)
    monkeypatch.setattr(runner, "resolve_source", bomb)
    finished = runtime.finish(run)
    assert finished["status"] != "FAILED", finished
    assert finished.get("report") is None and finished.get("provisional_report")
    assert upstreams == {name: (outdir / name).read_bytes() for name in UPSTREAMS}


def _walk(value):
    yield value
    if isinstance(value, dict):
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


@pytest.mark.parametrize("name", UPSTREAMS)
def test_no_budget_finish_rechecks_all_six_upstream_bytes_before_narrative(tmp_path, monkeypatch, name):
    run, outdir, _, narrative, _ = through_plan(tmp_path, monkeypatch, no_budget=True)
    write_author_response(narrative)
    path = outdir / name
    path.write_bytes(path.read_bytes() + b" ")
    before = {key: (outdir / key).read_bytes() for key in UPSTREAMS}
    monkeypatch.setattr(runtime, "invoke", bomb)
    with pytest.raises(LaunchError):
        runtime.finish(run)
    assert before == {key: (outdir / key).read_bytes() for key in UPSTREAMS}
    assert not (outdir / "report.xlsx").exists()


def test_continue_classification_cli_routes_to_the_bound_wrapper(tmp_path, monkeypatch, capsys):
    method = runtime.continue_classification
    assert callable(method)
    seen = []
    monkeypatch.setattr(runtime, "continue_classification", lambda run: seen.append(run) or {
        "status": "AWAITING_HOST_RESPONSE", "report": None,
    })
    assert cli.main(["continue-classification", "--run", str(tmp_path)]) == 0
    assert seen == [tmp_path]
    assert json.loads(capsys.readouterr().out)["status"] == "AWAITING_HOST_RESPONSE"


@pytest.mark.parametrize("crash_record", ["host-state.json", "pipeline-result.json"])
@pytest.mark.parametrize("no_budget", [False, True])
def test_complete_suffix_checkpoint_resumes_without_reapply_recalculation_or_new_clock(
    tmp_path, monkeypatch, crash_record, no_budget,
):
    run, outdir, handoff, _, observations = start_host(tmp_path, monkeypatch, no_budget=no_budget)
    complete(handoff, predictions=predicted)
    original_write = runtime.write_new_json

    def interrupted_write(path, value):
        if path.name == crash_record:
            raise LaunchError("Simulated interruption after complete through-plan checkpoint.")
        original_write(path, value)

    monkeypatch.setattr(runtime, "write_new_json", interrupted_write)
    with pytest.raises(LaunchError, match="Simulated interruption"):
        runtime.continue_classification(run)
    assert (run / "classification-suffix-result.json").is_file()
    assert not (run / "pipeline-result.json").exists()
    protected = [outdir / name for name in (*UPSTREAMS, "run-start.json", "vendor-classification.json",
                                          "vendor-classification-seal.json")]
    protected.extend([run / "classification-suffix-result.json",
                      outdir / ".narrative-handoff" / "identity.json",
                      outdir / ".narrative-handoff" / "authoring-start.json"])
    if (run / "host-state.json").exists():
        protected.append(run / "host-state.json")
    before = {path: path.read_bytes() for path in protected}
    original_invoke = runtime.invoke
    resumed_children = []

    def only_narrative_prepare(args, **kwargs):
        assert args[2:4] == ["linkscope.narrative", "prepare"]
        resumed_children.append(list(args))
        return original_invoke(args, **kwargs)

    monkeypatch.setattr(runtime, "write_new_json", original_write)
    monkeypatch.setattr(runtime, "invoke", only_narrative_prepare)
    monkeypatch.setattr(runner, "resolve_source", bomb)
    monkeypatch.setattr(security, "authorize", bomb)
    monkeypatch.setattr(owner(), "_apply_handoff_under_claim", bomb)
    resumed = runtime.continue_classification(run)
    assert resumed["status"] == "AWAITING_HOST_RESPONSE"
    assert len(resumed_children) == 1
    assert before == {path: path.read_bytes() for path in protected}
    assert len(observations[2]) == 1
    assert (run / "pipeline-result.json").is_file()


@pytest.mark.parametrize("changed", ["analysis", "checkpoint"])
def test_complete_suffix_checkpoint_drift_refuses_before_any_child(tmp_path, monkeypatch, changed):
    run, outdir, handoff, _, _ = start_host(tmp_path, monkeypatch)
    complete(handoff, predictions=predicted)
    original_write = runtime.write_new_json

    def interrupted_write(path, value):
        if path.name == "pipeline-result.json":
            raise LaunchError("Simulated interruption.")
        original_write(path, value)

    monkeypatch.setattr(runtime, "write_new_json", interrupted_write)
    with pytest.raises(LaunchError, match="Simulated interruption"):
        runtime.continue_classification(run)
    if changed == "analysis":
        path = outdir / "analysis.json"
        path.write_bytes(path.read_bytes() + b" ")
    else:
        path = run / "classification-suffix-result.json"
        value = read(path)
        value["result"]["codes"] = ["INVENTED_RESULT"]
        path.write_text(json.dumps(value), encoding="utf-8")
    before = {name: (outdir / name).read_bytes() for name in (*UPSTREAMS, "run-start.json")}
    monkeypatch.setattr(runtime, "write_new_json", original_write)
    monkeypatch.setattr(runtime, "invoke", bomb)
    monkeypatch.setattr(runner, "resolve_source", bomb)
    with pytest.raises(LaunchError, match="through-plan checkpoint changed"):
        runtime.continue_classification(run)
    assert before == {name: (outdir / name).read_bytes() for name in before}
    assert not (run / "pipeline-result.json").exists()
