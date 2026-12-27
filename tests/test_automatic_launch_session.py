"""Synthetic automatic sessions exercise the real canonical source factory seam.

Run with the assembled core dependency, or an explicit read-only pipeline module
path harness. Missing core/session integration is a failure, never simulated green.
"""

from datetime import date
import json
import os
from pathlib import Path
import time
import threading

import pytest

from linkscope.launch import runtime, security, session, session_protocol as protocol, spec
from linkscope.launch.inputs import LaunchError, domain
from linkscope.pipeline import runner
from linkscope.sources import ahrefs
from linkscope.sources.ahrefs import HttpResponse, PATHS
from tests.donor_read_fakes import RecordingTransport
from tests.offline_ahrefs import DUMMY_API_KEY

RIVALS = ["rival-a.example", "rival-b.example", "rival-c.example"]


def seed(**changes):
    return {"domain": "client.example", "geo": "tier1", "vertical": "standard", "country_code": "US",
            "classification": "off", "output": "deterministic", "donor_reads": False, **changes}


def recommend(pool):
    return {"client_domain": "client.example", "country_code": "US", "pool_sha256": spec.fingerprint(pool),
            "recommendations": [{"domain": host, "business_model_fit": True, "market_fit": True,
                                 "rationale": "Same service in the intended market.",
                                 "evidence": [{"kind": "public_evidence", "reference": "https://" + host + "/services",
                                               "observation": "Explicit US service offering."}]} for host in RIVALS]}


def scan_secret(run, states):
    assert DUMMY_API_KEY not in json.dumps(states)
    for path in run.rglob("*"):
        if path.is_file():
            assert DUMMY_API_KEY.encode() not in path.read_bytes(), path


def install_source(monkeypatch, *, fail=None, quota=None):
    real_source = ahrefs.AhrefsSource
    constructions, transports = [], []
    def factory(*, api_key, **kwargs):
        assert api_key == DUMMY_API_KEY
        constructions.append(dict(kwargs))
        transport = RecordingTransport(failure=fail)
        if quota is not None:
            original = transport.request
            def request(method, path, **arguments):
                if path == PATHS["limits-and-usage"]:
                    transport.calls.append((path, dict(arguments.get("params") or {})))
                    return HttpResponse(status_code=200, body=quota)
                return original(method, path, **arguments)
            transport.request = request
        transports.append(transport)
        return real_source(transport=transport, api_key=api_key, today=date(2026, 9, 15),
                           retries=0, sleep=lambda _seconds: None, **kwargs)
    monkeypatch.setattr(ahrefs, "AhrefsSource", factory)
    return constructions, transports


def collect_only(monkeypatch):
    """Keep this slice's paid-phase experiment independent of report/lifecycle owners."""
    original = runtime._build_stage_arguments
    def arguments(*args, **kwargs):
        result = original(*args, **kwargs)
        return [item for item in result if not item.startswith("--stop-after=")] + ["--stop-after=collect"]
    monkeypatch.setattr(runtime, "_build_stage_arguments", arguments)
    monkeypatch.setattr(runtime, "_handle_pipeline_result", lambda run, value, rivals, outdir, handoff, res: runtime.projection(res.stdout, outdir, res.returncode, res.stderr))


@pytest.mark.parametrize("elapsed", [301, 900])
def test_one_hidden_input_actual_discovery_collection_exact_budget_and_original_clock(monkeypatch, tmp_path, elapsed):
    constructions, transports = install_source(monkeypatch)
    collect_only(monkeypatch)
    prompts, states = [], []
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(security, "terminal_available", lambda: True)
    monkeypatch.setattr(security.getpass, "getpass", lambda prompt: prompts.append(prompt) or DUMMY_API_KEY)
    monkeypatch.setenv("AHREFS_API_KEY", "unrelated-environment-value-do-not-read")
    monkeypatch.setattr(security, "authorize", lambda *_: pytest.fail("old nonce authorization"))
    def host(state):
        states.append(state)
        if state["status"] == "WAITING_PEER_SELECTION":
            clock[0] += elapsed
            pool = protocol.strict_json(Path(state["candidate_checkpoint"]), max_bytes=4_194_304)
            protocol.send(tmp_path / "run", "select-peers", recommend(pool))
    result = session.automatic(seed(), tmp_path / "run", emit=host)
    assert result["status"] == "FINISHED", result
    assert len(prompts) == 1 and len(constructions) == 2
    assert constructions == [{"exact_nonspam_row_budget": 10_000, "classification_profile": None}] * 2
    assert transports[0].calls == [(PATHS["limits-and-usage"], {}),
                                   (PATHS["organic-competitors"], transports[0].calls[1][1])]
    assert transports[0].calls[1][1]["target"] == "client.example"
    assert transports[1].calls[0][0] == PATHS["limits-and-usage"]
    targets = {domain(parameters["target"]) for _path, parameters in transports[1].calls if "target" in parameters}
    assert targets == {"client.example", *RIVALS}
    clocks = [protocol.strict_json(tmp_path / "run" / name / "run-start.json") for name in ("discovery", "pipeline")]
    assert clocks[0] == clocks[1] == protocol.strict_json(tmp_path / "run" / "session-start.json")
    assert clocks[0]["started_unix"] == 1000 and clocks[0]["deadline_unix"] is None
    for name in ("discovery", "pipeline"):
        manifest = protocol.strict_json(tmp_path / "run" / name / "run-manifest.json")
        assert manifest["input"]["source"] == {"kind": "ahrefs"}
    raw = protocol.strict_json(tmp_path / "run" / "pipeline" / "raw.json", max_bytes=4_194_304)
    assert len(raw["competitors"]) == 3
    assert os.environ["AHREFS_API_KEY"] == "unrelated-environment-value-do-not-read"
    assert all("AHREFS_API_KEY" not in argv for state in states for argv in state.get("worker_protocol_argv", []))
    scan_secret(tmp_path / "run", states)
    with pytest.raises(LaunchError, match="already started"):
        session.serve_prepared(tmp_path / "run", key_reader=lambda: pytest.fail("second prompt"))
    assert len(constructions) == 2


@pytest.mark.parametrize("count", [3, 4, 5, 6])
def test_supplied_six_peers_never_discover_or_expand(monkeypatch, tmp_path, count):
    constructions, transports = install_source(monkeypatch)
    collect_only(monkeypatch)
    peers = (RIVALS + ["rival-d.example", "rival-e.example", "rival-f.example"])[:count]
    states = []
    result = session.automatic(seed(competitors=peers, exact_nonspam_row_budget=0, top_pages_limit=7), tmp_path / "run",
                               key_reader=lambda: DUMMY_API_KEY, emit=states.append)
    assert result["status"] == "FINISHED"
    assert len(constructions) == 1 and constructions[0]["exact_nonspam_row_budget"] == 0
    assert all(path != PATHS["organic-competitors"] for path, _ in transports[0].calls)
    assert {domain(params["target"]) for _path, params in transports[0].calls if "target" in params} == {"client.example", *peers}
    assert "WAITING_PEER_SELECTION" not in [state["status"] for state in states]


def test_researched_peers_use_original_discovery_and_ordinary_collection_preflight(monkeypatch, tmp_path):
    from tests.test_peer_research import NAMES, prepare
    from linkscope.launch import peer_research

    constructions, transports = install_source(monkeypatch)
    collect_only(monkeypatch)
    run, before = tmp_path / "run", []

    def host(state):
        if state["status"] == "WAITING_PEER_SELECTION":
            path = Path(state["candidate_checkpoint"])
            before.append(path.read_bytes())
            pool = protocol.strict_json(path, max_bytes=4_194_304)
            _, _, payload = prepare(run, spec.load(run), pool)
            protocol.send(run, "select-peers", payload)

    result = session.automatic(seed(), run, key_reader=lambda: DUMMY_API_KEY, emit=host)
    assert result["status"] == "FINISHED", result
    assert (run / "discovery" / "competitor-candidates.json").read_bytes() == before[0]
    assert len(constructions) == len(transports) == 2
    assert [path for path, _ in transports[0].calls] == [PATHS["limits-and-usage"], PATHS["organic-competitors"]]
    assert transports[1].calls[0][0] == PATHS["limits-and-usage"]
    assert {domain(params["target"]) for _, params in transports[1].calls if "target" in params} == {"client.example", *NAMES}
    assert constructions == [{"exact_nonspam_row_budget": 10_000, "classification_profile": None}] * 2
    assert runtime.selected_competitors(run, spec.load(run)) == NAMES
    assert protocol.strict_json(run / "discovery" / "run-start.json") == protocol.strict_json(run / "pipeline" / "run-start.json")
    (run / peer_research.SEAL).unlink()
    with pytest.raises(LaunchError):
        runtime.selected_competitors(run, spec.load(run))


@pytest.mark.parametrize("target", ["research_response", "automatic_selection"])
def test_research_replacement_after_validation_is_not_blessed_by_session(monkeypatch, tmp_path, target):
    from linkscope.launch import peer_research
    from tests.test_peer_research import prepare

    constructions, transports = install_source(monkeypatch)
    collect_only(monkeypatch)
    run = tmp_path / "run"
    real_resolve = peer_research.resolve
    real_write = protocol.new_record

    def replace_after_validation(*args):
        result = real_resolve(*args)
        path = run / peer_research.RESPONSE
        row = json.loads(path.read_text())
        row["recommendations"][0]["rationale"] = "Replaced after validation."
        path.write_text(json.dumps(row))
        return result

    def replace_after_write(path, value):
        real_write(path, value)
        if path.name == "automatic-selection.json":
            changed = json.loads(path.read_text())
            changed["recommendations"][0]["rationale"] = "Replaced after selection write."
            path.write_text(json.dumps(changed))

    def host(state):
        if state["status"] == "WAITING_PEER_SELECTION":
            pool = protocol.strict_json(Path(state["candidate_checkpoint"]), max_bytes=4_194_304)
            _, _, payload = prepare(run, spec.load(run), pool)
            if target == "research_response":
                monkeypatch.setattr(peer_research, "resolve", replace_after_validation)
            else:
                monkeypatch.setattr(protocol, "new_record", replace_after_write)
            protocol.send(run, "select-peers", payload)

    result = session.automatic(seed(), run, key_reader=lambda: DUMMY_API_KEY, emit=host)
    assert result["status"] == "FAILED"
    assert len(constructions) == len(transports) == 1
    assert not (run / "pipeline-attempt.json").exists()


def test_research_does_not_bypass_collection_quota_or_collect_subjects(monkeypatch, tmp_path):
    from tests.test_peer_research import prepare

    constructions, transports = install_source(monkeypatch)
    collect_only(monkeypatch)
    run = tmp_path / "run"

    def host(state):
        if state["status"] == "WAITING_PEER_SELECTION":
            pool = protocol.strict_json(Path(state["candidate_checkpoint"]), max_bytes=4_194_304)
            _, _, payload = prepare(run, spec.load(run), pool)
            # Future collection source retains its normal quota gate.
            factory = ahrefs.AhrefsSource

            def deny_collection(**kwargs):
                source = factory(**kwargs)
                original = transports[-1].request

                def request(method, path, **arguments):
                    if path == PATHS["limits-and-usage"]:
                        transports[-1].calls.append((path, dict(arguments.get("params") or {})))
                        return HttpResponse(status_code=200, body={"limits_and_usage": {"units_limit_workspace": 1, "units_usage_workspace": 0}})
                    return original(method, path, **arguments)

                source._transport.request = request
                return source

            monkeypatch.setattr(ahrefs, "AhrefsSource", deny_collection)
            protocol.send(run, "select-peers", payload)

    result = session.automatic(seed(), run, key_reader=lambda: DUMMY_API_KEY, emit=host)
    assert result["status"] == "FAILED"
    assert len(constructions) == 2
    assert [path for path, _ in transports[1].calls] == [PATHS["limits-and-usage"]]
    assert not (run / "pipeline" / "raw.json").exists()


@pytest.mark.parametrize("quota", [
    {"limits_and_usage": {"units_limit_workspace": 1, "units_usage_workspace": 0}},
    {"limits_and_usage": {}},
])
def test_insufficient_or_unknown_quota_stops_once_and_spends_attempt(monkeypatch, tmp_path, quota):
    constructions, transports = install_source(monkeypatch, quota=quota)
    collect_only(monkeypatch)
    prompts = []
    result = session.automatic(seed(), tmp_path / "run", key_reader=lambda: prompts.append(1) or DUMMY_API_KEY)
    assert result["status"] == "FAILED" and len(prompts) == len(constructions) == 1
    assert [path for path, _ in transports[0].calls] == [PATHS["limits-and-usage"]]
    assert protocol.strict_json(tmp_path / "run" / "discovery-attempt.json")["started_paid_phase"] is True
    with pytest.raises(LaunchError):
        session.serve_prepared(tmp_path / "run", key_reader=lambda: pytest.fail("replay"))


@pytest.mark.parametrize("status", [401, 403])
def test_refused_credential_closes_without_second_prompt_or_retry(monkeypatch, tmp_path, status):
    constructions, transports = install_source(monkeypatch, fail=(PATHS["organic-competitors"], "client.example", status))
    prompts, states = [], []
    result = session.automatic(seed(), tmp_path / "run", key_reader=lambda: prompts.append(1) or DUMMY_API_KEY, emit=states.append)
    assert result["status"] == "FAILED" and len(prompts) == 1 and len(constructions) == 1
    assert [path for path, _ in transports[0].calls] == [PATHS["limits-and-usage"], PATHS["organic-competitors"]]
    scan_secret(tmp_path / "run", states)


def test_cancel_before_key_and_eof_never_reprompt_or_call_source(monkeypatch, tmp_path):
    monkeypatch.setattr(ahrefs, "AhrefsSource", lambda **_: pytest.fail("source"))
    states = []
    def host(state):
        states.append(state)
        if state["status"] == "WAITING_CONTEXT":
            protocol.send(tmp_path / "cancel", "cancel")
    result = session.automatic({"domain": "client.example"}, tmp_path / "cancel", key_reader=lambda: pytest.fail("key before resolved context"), emit=host)
    assert result["status"] == "CANCELLED"
    prompts = []
    def eof():
        prompts.append(1)
        raise EOFError(DUMMY_API_KEY)
    result = session.automatic(seed(), tmp_path / "eof", key_reader=eof)
    assert result["status"] == "FAILED" and prompts == [1]
    assert not (tmp_path / "eof" / "discovery-attempt.json").exists()


def test_client_only_context_resolves_before_single_hidden_input(monkeypatch, tmp_path):
    from tests.test_automatic_launch_selection import context_response
    constructions, _transports = install_source(monkeypatch)
    collect_only(monkeypatch)
    events = []
    run = tmp_path / "run"
    def host(state):
        events.append(state["status"])
        if state["status"] == "WAITING_CONTEXT":
            assert not constructions
            protocol.send(run, "resolve-context", context_response())
        elif state["status"] == "WAITING_PEER_SELECTION":
            protocol.send(run, "select-peers", recommend(protocol.strict_json(Path(state["candidate_checkpoint"]), max_bytes=4_194_304)))
    result = session.automatic({"domain": "client.example", "classification": "off", "output": "deterministic", "donor_reads": False},
                               run, key_reader=lambda: events.append("KEY_INPUT") or DUMMY_API_KEY, emit=host)
    assert result["status"] == "FINISHED"
    assert events.index("WAITING_CONTEXT") < events.index("KEY_INPUT") < events.index("DISCOVERING")
    assert events.count("KEY_INPUT") == 1
    assert all(row["status"] == "evidence_derived" for row in spec.load(run)["context"].values())


def test_invalid_selection_refuses_before_collection_metrics(monkeypatch, tmp_path):
    constructions, transports = install_source(monkeypatch)
    collect_only(monkeypatch)
    run = tmp_path / "run"
    def host(state):
        if state["status"] == "WAITING_PEER_SELECTION":
            response = recommend(protocol.strict_json(Path(state["candidate_checkpoint"]), max_bytes=4_194_304))
            response["client_domain"] = "foreign.example"
            protocol.send(run, "select-peers", response)
    result = session.automatic(seed(), run, key_reader=lambda: DUMMY_API_KEY, emit=host)
    assert result["status"] == "FAILED"
    assert len(constructions) == 1 and len(transports[0].calls) == 2
    assert not (run / "pipeline-attempt.json").exists()


def test_changed_request_during_hidden_input_refuses_before_source_or_attempt(monkeypatch, tmp_path):
    monkeypatch.setattr(ahrefs, "AhrefsSource", lambda **_: pytest.fail("changed request source"))
    run = tmp_path / "run"
    def hidden():
        path = run / "launch-input.json"
        path.write_bytes(path.read_bytes() + b" ")
        return DUMMY_API_KEY
    result = session.automatic(seed(competitors=RIVALS), run, key_reader=hidden)
    assert result["status"] == "FAILED" and not (run / "pipeline-attempt.json").exists()


def test_cancel_at_paid_start_is_spent_but_does_not_call_source(monkeypatch, tmp_path):
    monkeypatch.setattr(ahrefs, "AhrefsSource", lambda **_: pytest.fail("cancelled source"))
    run = tmp_path / "run"
    def host(state):
        if state["status"] == "COLLECTING":
            protocol.send(run, "cancel")
    result = session.automatic(seed(competitors=RIVALS), run, key_reader=lambda: DUMMY_API_KEY, emit=host)
    assert result["status"] == "CANCELLED"
    assert protocol.strict_json(run / "pipeline-attempt.json")["started_paid_phase"] is True
    with pytest.raises(LaunchError):
        session.serve_prepared(run, key_reader=lambda: pytest.fail("cancel replay"))


def test_constructor_secret_exception_is_withheld_from_outputs_and_files(monkeypatch, tmp_path):
    def explode(**_kwargs):
        raise RuntimeError(DUMMY_API_KEY)
    monkeypatch.setattr(ahrefs, "AhrefsSource", explode)
    states = []
    result = session.automatic(seed(competitors=RIVALS), tmp_path / "run", key_reader=lambda: DUMMY_API_KEY, emit=states.append)
    assert result["status"] == "FAILED"
    scan_secret(tmp_path / "run", states)


def test_paid_phase_crash_receipt_blocks_restart_without_key_restore(monkeypatch, tmp_path):
    def crash(*_args, **_kwargs):
        raise SystemExit("synthetic process crash")
    monkeypatch.setattr(runtime, "inprocess_invoke", crash)
    run = tmp_path / "run"
    with pytest.raises(SystemExit):
        session.automatic(seed(competitors=RIVALS), run, key_reader=lambda: DUMMY_API_KEY)
    assert protocol.strict_json(run / "pipeline-attempt.json")["started_paid_phase"] is True
    with pytest.raises(LaunchError, match="already started"):
        session.serve_prepared(run, key_reader=lambda: pytest.fail("restart key"))


def test_no_terminal_returns_concrete_trusted_command_preserving_supplied_scope(monkeypatch, tmp_path):
    monkeypatch.setattr(security, "terminal_available", lambda: False)
    monkeypatch.setattr(security, "hidden_key", lambda: pytest.fail("echoed fallback"))
    result = session.automatic(seed(competitors=RIVALS, country_code="AE"), tmp_path / "run")
    assert result["status"] == "CAPABILITY_MISSING" and result["source_calls"] == 0
    assert result["trusted_native_argv"][-3:] == ["run", "--run", str(tmp_path / "run")]
    assert spec.load(tmp_path / "run")["country_code"] == "AE"
    assert not (tmp_path / "run" / "session.json").exists()


def prepared_protocol(tmp_path):
    run = spec.save(seed(version=2), tmp_path / "run")
    row = protocol.create(run, spec.load(run), "a" * 32)
    protocol.publish(row, 1, {"status": "WAITING_CONTEXT"})
    return run, row


def test_file_ipc_waits_for_closed_record_and_detaches_nested_scope(tmp_path):
    run, row = prepared_protocol(tmp_path)
    control = Path(row["control_directory"])
    command = dict(protocol.binding(row), sequence=1, action="continue", payload={})
    path = control / "command-0001.json"
    path.write_text(json.dumps(command))
    assert protocol.next_command(row, set()) is None
    Path(str(path) + ".ready").touch()
    assert protocol.next_command(row, set())[1] == command
    scope = {"subjects": ["client.example"]}
    result = protocol.publish(row, 2, {"status": "COLLECTING", "scope": scope})
    result["scope"]["subjects"].append("foreign.example")
    assert scope == {"subjects": ["client.example"]}
    assert protocol.status(run)["scope"] == scope


@pytest.mark.parametrize("action", ["resolve-context", "select-peers"])
def test_secret_or_endpoint_envelope_never_enters_ipc_files(tmp_path, action):
    run, row = prepared_protocol(tmp_path)
    value = {"domain": "client.example", "api_key": DUMMY_API_KEY, "endpoint": "https://foreign.example"}
    with pytest.raises(LaunchError):
        protocol.send(run, action, value)
    assert not list(Path(row["control_directory"]).glob("command-*.json"))
    scan_secret(run, [])


@pytest.mark.parametrize("case", ["foreign_request", "argv", "credentials", "endpoints", "duplicate_json", "hardlink", "symlink", "oversized"])
def test_strict_ipc_refuses_foreign_aliases_and_arbitrary_controls(tmp_path, case):
    run, row = prepared_protocol(tmp_path)
    if case in {"argv", "credentials", "endpoints"}:
        with pytest.raises(LaunchError):
            protocol.send(run, "continue", {case: "untrusted-data"})
        return
    command = dict(protocol.binding(row), sequence=1, action="continue", payload={})
    path = Path(row["control_directory"]) / "command-0001.json"
    if case == "foreign_request":
        command["request_sha256"] = "b" * 64
        protocol.new_record(path, command)
    elif case == "duplicate_json":
        path.write_text('{"sequence":1,"sequence":2}')
    elif case == "oversized":
        path.write_bytes(b"x" * (protocol.MAX_BYTES + 1))
    else:
        target = run / "foreign.json"
        protocol.new_record(target, command)
        if case == "hardlink":
            os.link(target, path)
        else:
            path.symlink_to(target)
    with pytest.raises(LaunchError):
        protocol.validate_command(row, path)


def test_incomplete_cached_prefix_cannot_resume_source_or_request_secret(monkeypatch, tmp_path):
    run, _row = prepared_protocol(tmp_path)
    monkeypatch.setattr(security, "hidden_key", lambda: pytest.fail("resume prompt"))
    monkeypatch.setattr(ahrefs, "AhrefsSource", lambda **_: pytest.fail("resume source"))
    with pytest.raises(LaunchError):
        runtime.continue_classification(run)


def test_offline_session_never_reads_key_or_constructs_source(monkeypatch, tmp_path):
    collect_only(monkeypatch)
    monkeypatch.setattr(security, "hidden_key", lambda: pytest.fail("offline prompt"))
    monkeypatch.setattr(ahrefs, "AhrefsSource", lambda **_: pytest.fail("offline source"))
    result = session.automatic(seed(source="manual", competitors=RIVALS), tmp_path / "run")
    assert result["status"] == "FINISHED", result
    assert protocol.strict_json(tmp_path / "run" / "pipeline-attempt.json")["started_paid_phase"] is False


def test_complete_collect_prefix_resumes_classify_without_source_or_key(monkeypatch, tmp_path):
    constructions, _transports = install_source(monkeypatch)
    collect_only(monkeypatch)
    result = session.automatic(seed(competitors=RIVALS), tmp_path / "run", key_reader=lambda: DUMMY_API_KEY)
    assert result["status"] == "FINISHED"
    outdir = tmp_path / "run" / "pipeline"
    raw = (outdir / "raw.json").read_bytes()
    clock = (outdir / "run-start.json").read_bytes()
    monkeypatch.setattr(ahrefs, "AhrefsSource", lambda **_: pytest.fail("resumed source"))
    monkeypatch.setattr(security, "hidden_key", lambda: pytest.fail("resumed key"))
    from linkscope.pipeline._session_runtime import session_runtime
    with session_runtime(run_start=protocol.strict_json(outdir / "run-start.json")):
        resumed = runner.run_pipeline("client.example", RIVALS, {"geo": "tier1", "vertical": "standard", "preflight_unknown": "refuse"},
                                      source="ahrefs", outdir=outdir, country_code="US", currency="USD",
                                      backlink_sample_limit=100, top_pages_limit=25, organic_keywords_limit=25,
                                      exact_nonspam_row_budget=10_000, rebuild_saved=True, force_from="classify", stop_after="classify")
    assert resumed.error is None, resumed.error
    assert resumed.ran == ("classify",) and len(constructions) == 1
    assert (outdir / "raw.json").read_bytes() == raw and (outdir / "run-start.json").read_bytes() == clock


def test_real_host_prefix_publishes_nonempty_jobs_and_source_free_continues(monkeypatch, tmp_path):
    """Actual lifecycle dependency required; no model worker or final narrative claim."""
    from contextlib import redirect_stdout, redirect_stderr
    import io
    from linkscope.pipeline import vendor_classification as vendor
    from linkscope.pipeline import _vendor_classification_jobs as jobs
    from tests.test_vendor_context_collection import ContextTransport, complete

    real_source = ahrefs.AhrefsSource
    constructions, transports, states, prompts = [], [], [], []
    early = []
    run = tmp_path / "run"
    queue = run / "pipeline" / ".classification-jobs"
    class EarlyTransport(ContextTransport):
        def request(self, method, path, **kwargs):
            if path == PATHS["organic-keywords"] and not early:
                until = time.monotonic() + 1
                while time.monotonic() < until:
                    if queue.is_dir():
                        state = jobs.snapshot(queue, compact=False)
                        if state["jobs"]:
                            early.append(state)
                            break
                    time.sleep(0.02)
            return super().request(method, path, **kwargs)
    def factory(*, api_key, **kwargs):
        assert api_key == DUMMY_API_KEY
        constructions.append(kwargs)
        transport = EarlyTransport()
        transports.append(transport)
        return real_source(transport=transport, api_key=api_key, retries=0, today=date(2026, 9, 15), **kwargs)
    def offline(args, **kwargs):
        output, errors = io.StringIO(), io.StringIO()
        assert args[2] in {"linkscope.pipeline.vendor_classification", "linkscope.pipeline"}
        main = vendor.main if args[2] == "linkscope.pipeline.vendor_classification" else __import__("linkscope.pipeline.__main__", fromlist=["main"]).main
        with redirect_stdout(output), redirect_stderr(errors):
            code = main(args[3:])
        return runtime.InvokeResult(code, output.getvalue(), errors.getvalue())
    monkeypatch.setattr(ahrefs, "AhrefsSource", factory)
    monkeypatch.setattr(runtime, "offline_invoke", offline)
    def host(state):
        states.append(state)
        if state["status"] == "WAITING_PEER_SELECTION":
            protocol.send(run, "select-peers", recommend(protocol.strict_json(Path(state["candidate_checkpoint"]), max_bytes=4_194_304)))
        elif state["status"] == "AWAITING_CLASSIFICATION_RESPONSE":
            protocol.send(run, "close")
    result = session.automatic(seed(classification="host"), run,
                               key_reader=lambda: prompts.append(1) or DUMMY_API_KEY, emit=host)
    assert result["status"] == "CANCELLED", result
    prefix = protocol.strict_json(run / "classification-prefix-result.json")
    assert prefix["status"] == "AWAITING_CLASSIFICATION_RESPONSE"
    assert constructions == [{"exact_nonspam_row_budget": 10_000, "classification_profile": "vendor-context-v1"}] * 2
    assert prompts == [1]
    assert early and early[0]["status"] == "collecting" and early[0]["actual_model_workers"] == 0
    field_counts = {len(params["select"].split(",")) for path, params in transports[1].calls if path == PATHS["all-backlinks"] and "root_name_source" in params.get("select", "")}
    assert field_counts == {13}
    collection = protocol.strict_json(run / "pipeline" / "run.json", max_bytes=4_194_304)
    preflights = [row for row in collection["log"]["records"] if row["event"] == "preflight"]
    assert preflights[0]["estimated_needed_units"] == 28_250
    handoff = run / "pipeline" / ".classification-handoff"
    complete(handoff)
    before = [len(transport.calls) for transport in transports]
    monkeypatch.setattr(ahrefs, "AhrefsSource", lambda **_: pytest.fail("source-free source"))
    monkeypatch.setattr(security, "hidden_key", lambda: pytest.fail("source-free key"))
    continued = runtime.continue_classification(run)
    assert continued["status"] != "FAILED", continued
    assert [len(transport.calls) for transport in transports] == before and len(constructions) == 2
    assert (run / "pipeline" / "vendor-classification-seal.json").is_file()
    scan_secret(run, states)


@pytest.mark.parametrize("surface", ["snippet", "primitive", "headers", "extra_body", "capture_metadata"])
def test_successful_source_reflection_refuses_before_raw_capture_or_early_packet(monkeypatch, tmp_path, surface):
    from contextlib import contextmanager
    from tests.test_vendor_context_collection import ContextTransport
    from linkscope.sources import vendor_link_context
    real_source = ahrefs.AhrefsSource
    constructed, closed, states = [], [], []
    class EchoSuccessTransport(ContextTransport):
        def __init__(self):
            changes = {"snippet_left": DUMMY_API_KEY} if surface == "snippet" else {"page_type_source": DUMMY_API_KEY} if surface == "primitive" else {}
            super().__init__(row_changes=changes)
        def request(self, method, path, **kwargs):
            response = super().request(method, path, **kwargs)
            if path == PATHS["all-backlinks"]:
                if surface == "headers":
                    response.headers["x-synthetic-reflection"] = DUMMY_API_KEY
                elif surface == "extra_body":
                    response.body["synthetic_reflection"] = DUMMY_API_KEY
            return response
    def factory(*, api_key, **kwargs):
        source = real_source(api_key=api_key, transport=EchoSuccessTransport(), retries=0,
                             today=date(2026, 9, 15), **kwargs)
        constructed.append(source)
        original_close = source.close
        def close():
            closed.append(id(source))
            original_close()
        source.close = close
        if surface == "capture_metadata":
            original = source._capture_classification_context
            @contextmanager
            def capture(**arguments):
                with original(**arguments) as receipt_capture:
                    snapshot = receipt_capture.snapshot
                    def reflected_snapshot():
                        value = snapshot()
                        if value:
                            value[0]["synthetic_metadata"] = DUMMY_API_KEY
                        return value
                    receipt_capture.snapshot = reflected_snapshot
                    yield receipt_capture
            source._capture_classification_context = capture
        return source
    monkeypatch.setattr(ahrefs, "AhrefsSource", factory)
    run = tmp_path / "run"
    result = session.automatic(seed(competitors=RIVALS, classification="host"), run,
                               key_reader=lambda: DUMMY_API_KEY, emit=states.append)
    assert result["status"] == "FAILED"
    assert closed == [id(source) for source in constructed]
    assert all(vendor_link_context.current_capture(source) is None for source in constructed)
    assert not any(thread.name == "classification-receipt-observer" for thread in threading.enumerate())
    assert not (run / "pipeline" / "raw.json").exists()
    assert not (run / "pipeline" / "vendor-context.json").exists()
    assert protocol.strict_json(run / "classification-prefix-result.json")["status"] == "FAILED"
    assert not (run / "classification-state.json").exists()
    scan_secret(run, states)


@pytest.mark.parametrize("surface", ["preflight", "preflight_json", "getter", "close"])
def test_source_preflight_getter_and_close_reflection_never_persists(monkeypatch, tmp_path, surface):
    real_source = ahrefs.AhrefsSource
    closed, states = [], []
    collect_only(monkeypatch)
    class ReflectingTransport(RecordingTransport):
        def request(self, method, path, **kwargs):
            response = super().request(method, path, **kwargs)
            if surface == "preflight_json" and path == PATHS["limits-and-usage"]:
                response.body["synthetic_reflection"] = DUMMY_API_KEY
            return response
    def factory(*, api_key, **kwargs):
        source = real_source(api_key=api_key, transport=ReflectingTransport(), retries=0,
                             today=date(2026, 9, 15), **kwargs)
        if surface == "preflight":
            source.limits_and_usage = lambda *args, **arguments: (_ for _ in ()).throw(RuntimeError(DUMMY_API_KEY))
        if surface == "getter":
            source.ledger.append({"error": DUMMY_API_KEY})
        original = source.close
        def close():
            closed.append(id(source))
            original()
            if surface == "close":
                raise RuntimeError(DUMMY_API_KEY)
        source.close = close
        return source
    monkeypatch.setattr(ahrefs, "AhrefsSource", factory)
    run = tmp_path / "run"
    result = session.automatic(seed(competitors=RIVALS), run, key_reader=lambda: DUMMY_API_KEY, emit=states.append)
    assert result["status"] == "FAILED"
    assert len(closed) == 1
    scan_secret(run, states)


@pytest.mark.parametrize("version", [3, True, False, 2.0, 2.5, None, "2", 1])
def test_explicit_unsupported_or_legacy_version_never_enters_ordinary_launch(monkeypatch, tmp_path, version):
    from linkscope.launch import cli
    path = tmp_path / "request.json"
    path.write_text(json.dumps(seed(version=version)))
    monkeypatch.setattr(cli.session, "automatic", lambda *_args, **_kwargs: pytest.fail("version reinterpretation"))
    monkeypatch.setattr(security, "ask", lambda *_args: pytest.fail("intake before version refusal"))
    assert cli.main(["automatic", "--input", str(path), "--outdir", str(tmp_path / "run")]) == 2
    assert not (tmp_path / "run").exists()


@pytest.mark.parametrize("action", ["cancel", "close"])
def test_pending_cancel_at_hidden_prompt_acquires_no_key_and_spends_no_attempt(monkeypatch, tmp_path, action):
    run = tmp_path / "run"
    def host(state):
        if state["status"] == "WAITING_HIDDEN_KEY":
            protocol.send(run, action)
    monkeypatch.setattr(ahrefs, "AhrefsSource", lambda **_: pytest.fail("cancelled constructor"))
    result = session.automatic(seed(competitors=RIVALS), run,
                               key_reader=lambda: pytest.fail("cancelled hidden input"), emit=host)
    assert result["status"] == "CANCELLED"
    assert not (run / "pipeline-attempt.json").exists()
