"""Independent tests-first host launch without user monetary inputs.

All domains, responses and workbooks are synthetic. The real offline pipeline,
narrative protocol and workbook builder execute in process through the wrapper's
existing child seam. No source/model/provider subprocess or credential is used.
The three-file package must run through tools/offline_tests.py.

Only adversarial continuation tests use an explicit admission bridge, allowing
them to reach finish on the old baseline. It normalizes the same no-money input
as deterministic and restores requested host output, introducing no targets or
budget. The public normalization/intake and complete wrapper round trip remain
unbridged. No private snapshot key or layout is assumed.
"""

from __future__ import annotations

from contextlib import contextmanager, redirect_stderr, redirect_stdout
from copy import deepcopy
from decimal import Decimal
import hashlib
import io
import json
import os
from pathlib import Path
import socket

import pytest

from linkscope.launch import cli as launch_cli
from linkscope.launch import runtime, security, spec
from linkscope.launch.inputs import LaunchError, read_json
from linkscope.narrative import cli as narrative_cli
from linkscope.narrative.constants import (
    CODE_OWNED_NOT_CLIENT_AGREEMENT, NARRATIVE_BUDGET_SECONDS, NARRATIVE_CALL_SECONDS,
    NARRATIVE_MAX_ATTEMPTS, NARRATIVE_RETRY_PAUSE_SECONDS,
)
from linkscope.narrative.evidence import build_evidence_packet
from linkscope.narrative.io import canonical_json_bytes
from linkscope.narrative.protocol import finalize_handoff, prepare_handoff, validate_handoff
from linkscope.narrative.providers import DisabledLiveProvider, FakeNarrativeProvider
from linkscope.pipeline import __main__ as pipeline_cli
from linkscope.pipeline import _admission, runner, tariff_delivery
from linkscope.pipeline.io import _tariffs_complete
from linkscope.pipeline.manifest import verify_stored_manifest_identity
from linkscope.pipeline.report_binding import UPSTREAM_JSON_NAMES, is_valid_bound_report
from linkscope.pipeline.settings import PipelineSettings
from linkscope.pipeline.status import ResultStatus


CLIENT = "client.example"
PEERS = ["rival-a.example", "rival-b.example", "rival-c.example"]
UPSTREAM = ("raw.json", "classified.json", "analysis.json", "tariffs.json", "forecast.json", "plan.json")
EXACT = {"starter": "500.00", "standard": "550.00", "growth": "600.00", "scale": "650.00"}
ROOT = Path(__file__).resolve().parents[1]


def _forbidden(*args, **kwargs):
    raise AssertionError("Forbidden source, provider, key, network or child work")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    # Replace the environment object, without inspecting any of its contents.
    # Canonical argparse may inspect locale names in this empty test mapping.
    monkeypatch.setattr(os, "environ", {})
    monkeypatch.setattr(socket.socket, "connect", _forbidden)
    monkeypatch.setattr(socket, "create_connection", _forbidden)
    monkeypatch.setattr(security, "hidden_key", _forbidden)
    monkeypatch.setattr(security, "authorize", _forbidden)
    monkeypatch.setattr(DisabledLiveProvider, "generate", _forbidden)

    @contextmanager
    def empty_child_environment(*, live=False, **kwargs):
        assert live is False
        yield {}, lambda value: value

    monkeypatch.setattr(security, "child_environment", empty_child_environment)


@pytest.fixture
def canonical_children(monkeypatch):
    """Run real canonical CLI owners; only replace subprocess transport."""
    calls = []

    def invoke(args, *, env, redact, timeout=300):
        assert env == {}
        assert args[1] == "-m" and args[2] in {"linkscope.pipeline", "linkscope.narrative"}
        if timeout is None:
            outdir = next((Path(arg.split("=", 1)[1]) for arg in args if arg.startswith("--outdir=")), None)
            if outdir is None:
                handoff = Path(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--handoff=")))
                outdir = handoff.parent
            start = read_json(outdir / "run-start.json")
            assert start["version"] == "2.0.0" and start["deadline_unix"] is None
        else:
            assert 0 < timeout <= 300
        assert not any(arg.startswith(("--client-budget=", "--tariff-targets=")) for arg in args)
        calls.append(tuple(args))
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            target = pipeline_cli.main if args[2] == "linkscope.pipeline" else narrative_cli.main
            code = target(args[3:])
        return runtime.InvokeResult(code, output.getvalue(), errors.getvalue())

    monkeypatch.setattr(runtime, "invoke", invoke)
    return calls


def _seed(**changes):
    value = {"version": 1, "domain": CLIENT, "competitors": list(PEERS),
             "geo": "tier1", "vertical": "standard", "source": "fixture", "output": "host"}
    value.update(changes)
    return value


def _write(path, document):
    path.write_text(json.dumps(document, ensure_ascii=False, allow_nan=False), encoding="utf-8")


def _bytes(outdir):
    return {name: (outdir / name).read_bytes() for name in UPSTREAM}


def _values(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from _values(item)
    elif isinstance(value, list):
        for item in value:
            yield from _values(item)
    else:
        yield value


def _facts(outdir):
    docs = {name: read_json(outdir / name, max_bytes=4_194_304) for name in UPSTREAM}
    return canonical_json_bytes(build_evidence_packet(
        docs["analysis.json"], docs["tariffs.json"], docs["forecast.json"], docs["plan.json"],
        run_id=docs["analysis.json"]["run_id"],
    ))


def _write_host_fixture(handoff):
    identity = read_json(handoff / "identity.json")
    packet = read_json(handoff / "evidence.json", max_bytes=4_194_304)
    # This existing offline template creates model-shaped JSON, never a model
    # invocation. Response identity comes from the real prepared host handoff.
    response = FakeNarrativeProvider().generate(packet, identity)
    _write(handoff / "response.json", response)


def _pending(tmp_path, canonical_children):
    run = spec.save(_seed(), tmp_path / "run")
    result = runtime.start(run)
    assert result["status"] == "AWAITING_HOST_RESPONSE", result
    assert result["report"] is result["provisional_report"] is None
    assert result["client_approved"] is False
    assert [call[2] for call in canonical_children] == ["linkscope.pipeline", "linkscope.narrative"]
    outdir = run / "pipeline"
    handoff = outdir / ".narrative-handoff"
    assert all((outdir / name).is_file() for name in UPSTREAM)
    assert not (outdir / "report.xlsx").exists()
    assert not (run / "tariff-targets.json").exists()
    _write_host_fixture(handoff)
    return run, outdir, handoff


def _bridge_current_admission(monkeypatch):
    """Isolate byte-provenance tests from the independently tested intake gate."""
    original = spec.normalize

    def bridge(value, **kwargs):
        if isinstance(value, dict) and value.get("output") == "host" and not (
            "client_budget" in value or "tariff_targets" in value
        ):
            provisional = dict(value, output="deterministic")
            result = original(provisional, **kwargs)
            result["output"] = "host"
            return result
        return original(value, **kwargs)

    monkeypatch.setattr(spec, "normalize", bridge)


def _assert_no_money_approval(outdir):
    document = read_json(outdir / "tariffs.json", max_bytes=4_194_304)
    mapping = document["target_mapping"]
    assert mapping["mode"] == "competitor_proposal"
    assert mapping["complete"] is False
    assert mapping["target_input_sha256"] is None
    assert mapping["delivery_authority"] is False
    assert mapping["unresolved_decisions"] == []
    assert tariff_delivery.tariff_document_is_valid(document) is True
    assert _tariffs_complete(document) is False
    assert tariff_delivery.client_tariff_delivery_ready(document, None) is False
    assert document["settings"].get("client_budget") is None
    assert "tariff_targets" not in read_json(outdir / "raw.json", max_bytes=4_194_304)["settings"]
    return document


def _assert_finish_refuses_before_children(run, monkeypatch):
    children = []

    def refused_child(args, **kwargs):
        children.append(tuple(args))
        raise AssertionError("validate/finalize/report began before the upstream refusal")

    monkeypatch.setattr(runtime, "offline_invoke", refused_child)
    monkeypatch.setattr(runner, "resolve_source", _forbidden)
    with pytest.raises(LaunchError):
        runtime.finish(run)
    assert children == []
    assert not (run / "finish-result.json").exists()
    assert not (run / "pipeline" / "report.xlsx").exists()
    assert not (run / "pipeline" / "narrative.json").exists()


@pytest.mark.parametrize("mode", ["host", "fake"])
def test_no_budget_normalization_omits_operator_money_and_target_file(tmp_path, mode):
    data = _seed(output=mode)
    original = deepcopy(data)
    normalized = spec.normalize(data)
    assert data == original and normalized["output"] == mode
    assert "client_budget" not in normalized and "tariff_targets" not in normalized
    run = spec.save(data, tmp_path / mode)
    assert spec.load(run) == normalized
    assert not (run / "tariff-targets.json").exists()


@pytest.mark.parametrize("mode", [None, "host", "fake"])
def test_no_budget_intake_asks_neither_budget_nor_four_amounts(monkeypatch, capsys, mode):
    seed = _seed()
    if mode is None:
        seed.pop("output")
    else:
        seed["output"] = mode
    original = deepcopy(seed)
    monkeypatch.setattr(security, "ask", _forbidden)
    monkeypatch.setattr(runtime, "invoke", _forbidden)
    actual = launch_cli.intake(seed)
    assert actual["output"] == (mode or "host")
    assert "client_budget" not in actual and "tariff_targets" not in actual
    assert seed == original and capsys.readouterr().out == ""


@pytest.mark.parametrize("mode", ["host", "fake"])
def test_supplied_budget_without_exact_targets_still_refuses_before_source_or_key(monkeypatch, tmp_path, mode):
    monkeypatch.setattr(runner, "resolve_source", _forbidden)
    monkeypatch.setattr(runtime, "invoke", _forbidden)
    with pytest.raises(LaunchError):
        spec.save(_seed(output=mode, client_budget="500.00"), tmp_path / "run")
    assert not (tmp_path / "run").exists()


@pytest.mark.parametrize("mode", ["host", "fake"])
def test_supplied_budget_intake_keeps_existing_four_exact_questions(monkeypatch, capsys, mode):
    replies = iter(EXACT.values())
    prompts = []
    monkeypatch.setattr(security, "ask", lambda prompt: prompts.append(prompt) or next(replies))
    result = launch_cli.intake(_seed(output=mode, client_budget="500.00"))
    assert result["client_budget"] == "500.00" and result["tariff_targets"] == EXACT
    assert prompts == [name + " monetary target: " for name in EXACT]
    assert "not link counts or API spending limits" in capsys.readouterr().out


@pytest.mark.parametrize("mode", ["host", "fake"])
@pytest.mark.parametrize("with_budget", [False, True])
def test_supplied_exact_targets_and_their_saved_identity_stay_unchanged(monkeypatch, tmp_path, mode, with_budget):
    original = dict(EXACT)
    seed = _seed(output=mode, tariff_targets=original)
    if with_budget:
        seed["client_budget"] = "500.00"
    monkeypatch.setattr(security, "ask", _forbidden)
    result = launch_cli.intake(seed)
    assert result["tariff_targets"] == original
    run = spec.save(result, tmp_path / "run")
    assert spec.load(run)["tariff_targets"] == EXACT
    assert read_json(run / "tariff-targets.json") == EXACT
    assert original == EXACT


@pytest.mark.parametrize("as_mapping", [False, True])
@pytest.mark.parametrize("budget", [Decimal("500"), {"amount": 500}, 0, False])
def test_provisional_settings_eligibility_requires_explicit_absent_client_budget(as_mapping, budget):
    cfg = {"geo": "tier1", "vertical": "standard", "tariff_targets": None,
           "narrative_mode": "host", "delivery_level": "demo", "client_budget": budget}
    if not as_mapping:
        cfg = PipelineSettings(geo="tier1", vertical="standard", narrative_mode="host", client_budget=budget)
    assert tariff_delivery._provisional_settings_eligible(cfg) is False


@pytest.mark.parametrize("as_mapping", [False, True])
def test_provisional_settings_no_budget_positive_and_existing_boundaries(as_mapping):
    def settings(**changes):
        base = {"geo": "tier1", "vertical": "standard", "narrative_mode": "host",
                "tariff_targets": None, "client_budget": None, "delivery_level": "demo"}
        base.update(changes)
        return base if as_mapping else PipelineSettings(**base)
    assert tariff_delivery._provisional_settings_eligible(settings()) is True
    for change in ({"tariff_targets": EXACT}, {"delivery_level": "client"}, {"narrative_mode": "off"}):
        assert tariff_delivery._provisional_settings_eligible(settings(**change)) is False


def test_actual_no_money_prefix_host_finish_keeps_original_clock_six_bytes_and_provisional_workbook(
    tmp_path, monkeypatch, canonical_children,
):
    run, outdir, handoff = _pending(tmp_path, canonical_children)
    before = _bytes(outdir)
    clock = (outdir / "run-start.json").read_bytes()
    identity = read_json(handoff / "identity.json")
    start = read_json(outdir / "run-start.json")
    assert identity["invocation_id"] == start["invocation_id"]
    assert identity["started_unix"] == start["started_unix"]
    assert identity["clock_version"] == start["version"] == "2.0.0"
    assert identity["duration_seconds"] is None
    assert identity["deadline_unix"] is start["deadline_unix"] is None
    proposal = _assert_no_money_approval(outdir)
    assert spec.fingerprint(read_json(run / "host-state.json")) in list(
        _values(read_json(run / "pipeline-result.json"))
    ), "The write-once start result must anchor the complete host-state fingerprint"
    monkeypatch.setattr(runner, "resolve_source", _forbidden)
    final = runtime.finish(run)
    assert final["returncode"] == 0, final
    assert final["client_approved"] is False and final["report"] is None
    assert final["workbook_status"] == "PROVISIONAL_REQUIRES_REVIEW"
    assert final["withheld_reasons"]
    report = Path(final["provisional_report"])
    assert report == outdir / "report.xlsx" and is_valid_bound_report(report)
    assert _bytes(outdir) == before
    assert (outdir / "run-start.json").read_bytes() == clock
    assert _assert_no_money_approval(outdir) == proposal
    assert not (run / "tariff-targets.json").exists()
    assert canonical_children[-1][2] == "linkscope.pipeline"
    assert "--force-from=report" in canonical_children[-1] and "--rebuild-saved" in canonical_children[-1]
    assert "--narrative=host" in canonical_children[-1]
    assert [call[3] for call in canonical_children[2:4]] == ["validate", "finalize"]
    marker = read_json(outdir / "report-binding.json")
    assert marker["upstream_sha256"] == {name: hashlib.sha256(data).hexdigest() for name, data in before.items()}
    assert marker["narrative"]["provider"] == "host"
    narrative = read_json(outdir / "narrative.json")
    assert CODE_OWNED_NOT_CLIENT_AGREEMENT in narrative["blocks"]["risk"]
    assert verify_stored_manifest_identity(read_json(outdir / "run-manifest.json")) is True
    import openpyxl
    book = openpyxl.load_workbook(report, read_only=True)
    try:
        text = " ".join(str(cell.value) for sheet in book for row in sheet for cell in row if cell.value)
        assert CODE_OWNED_NOT_CLIENT_AGREEMENT in text
    finally:
        book.close()


@pytest.mark.parametrize("name", UPSTREAM)
@pytest.mark.parametrize("mutation", ["whitespace", "metadata"])
def test_all_six_unrepresented_byte_mutations_refuse_before_any_narrative_or_report_child(
    tmp_path, monkeypatch, canonical_children, name, mutation,
):
    _bridge_current_admission(monkeypatch)
    run, outdir, _ = _pending(tmp_path, canonical_children)
    path = outdir / name
    before = _bytes(outdir)
    facts = _facts(outdir)
    if mutation == "whitespace":
        path.write_bytes(path.read_bytes() + b"\n ")
    else:
        document = read_json(path, max_bytes=4_194_304)
        document["synthetic_unprojected_metadata"] = "fixture-only provenance drift"
        _write(path, document)
    assert path.read_bytes() != before[name]
    assert _facts(outdir) == facts, "Mutation must be absent from narrative facts"
    after_mutation = _bytes(outdir)
    _assert_finish_refuses_before_children(run, monkeypatch)
    assert _bytes(outdir) == after_mutation


@pytest.mark.parametrize("name", UPSTREAM)
@pytest.mark.parametrize("problem", ["missing", "symlink", "hardlink", "corrupt"])
def test_six_upstream_missing_aliased_or_corrupt_inputs_refuse_without_repair(
    tmp_path, monkeypatch, canonical_children, name, problem,
):
    _bridge_current_admission(monkeypatch)
    run, outdir, _ = _pending(tmp_path, canonical_children)
    path = outdir / name
    if problem == "missing":
        path.rename(outdir / f"preserved-{name}")
    elif problem == "symlink":
        preserved = tmp_path / f"preserved-{name}"
        path.rename(preserved)
        path.symlink_to(preserved)
    elif problem == "hardlink":
        (tmp_path / f"alias-{name}").hardlink_to(path)
    else:
        path.write_bytes(b"{synthetic corrupt json")
    original = {other: (outdir / other).read_bytes() for other in UPSTREAM if other != name}
    _assert_finish_refuses_before_children(run, monkeypatch)
    assert original == {other: (outdir / other).read_bytes() for other in UPSTREAM if other != name}
    if problem == "missing":
        assert not path.exists()
    elif problem == "symlink":
        assert path.is_symlink()
    elif problem == "hardlink":
        assert path.stat().st_nlink == 2
    else:
        assert path.read_bytes() == b"{synthetic corrupt json"


def test_oversized_upstream_refuses_before_validation_without_rewriting_it(tmp_path, monkeypatch, canonical_children):
    _bridge_current_admission(monkeypatch)
    run, outdir, _ = _pending(tmp_path, canonical_children)
    path = outdir / "raw.json"
    with path.open("r+b") as output:
        output.truncate(104_857_601)
    _assert_finish_refuses_before_children(run, monkeypatch)
    assert path.stat().st_size == 104_857_601


@pytest.mark.parametrize("record,mutation", [
    ("host-state.json", "metadata"), ("host-state.json", "empty"),
    ("pipeline-result.json", "empty"), ("pipeline-result.json", "missing"),
    ("pipeline-result.json", "corrupt"),
])
def test_host_state_snapshot_cannot_be_replaced_independently_of_write_once_start_result(
    tmp_path, monkeypatch, canonical_children, record, mutation,
):
    _bridge_current_admission(monkeypatch)
    run, outdir, _ = _pending(tmp_path, canonical_children)
    before = _bytes(outdir)
    path = run / record
    if mutation == "metadata":
        document = read_json(path)
        document["synthetic_untrusted_snapshot_replacement"] = True
        _write(path, document)
    elif mutation == "empty":
        _write(path, {})
    elif mutation == "missing":
        path.rename(run / f"preserved-{record}")
    else:
        path.write_bytes(b"{synthetic corrupt start-result")
    _assert_finish_refuses_before_children(run, monkeypatch)
    assert _bytes(outdir) == before


@pytest.mark.parametrize("binding", ["launch", "clock", "identity", "peers"])
def test_original_launch_clock_host_identity_and_peer_bindings_still_refuse(tmp_path, monkeypatch, canonical_children, binding):
    _bridge_current_admission(monkeypatch)
    run, outdir, handoff = _pending(tmp_path, canonical_children)
    if binding in {"launch", "peers"}:
        path = run / "launch-input.json"
        document = read_json(path)
        if binding == "launch":
            document["currency"] = "EUR"
        else:
            document["competitors"] = ["replacement.example", *PEERS[1:]]
    else:
        path = outdir / "run-start.json" if binding == "clock" else handoff / "identity.json"
        document = read_json(path)
        document["invocation_id"] = "f" * 32
    _write(path, document)
    _assert_finish_refuses_before_children(run, monkeypatch)


def test_foreign_host_state_cannot_replace_the_current_invocation(tmp_path, monkeypatch, canonical_children):
    _bridge_current_admission(monkeypatch)
    run, _, _ = _pending(tmp_path, canonical_children)
    foreign_root = tmp_path / "foreign"
    foreign_root.mkdir()
    canonical_children.clear()
    foreign, _, _ = _pending(foreign_root, canonical_children)
    assert (foreign / "host-state.json").read_bytes() != (run / "host-state.json").read_bytes()
    (run / "host-state.json").write_bytes((foreign / "host-state.json").read_bytes())
    _assert_finish_refuses_before_children(run, monkeypatch)


def test_expired_original_deadline_is_not_reset(tmp_path, monkeypatch, canonical_children):
    _bridge_current_admission(monkeypatch)

    def legacy_start(outdir, started_unix):
        record = {"version": "1.0.0", "invocation_id": "a" * 32,
                  "started_unix": started_unix, "deadline_unix": started_unix + 300.0}
        _write(outdir / "run-start.json", record)
        return record

    # Bind a retained finite clock before prepare and the write-once snapshot.
    monkeypatch.setattr(_admission, "write_run_start", legacy_start)
    run, outdir, _ = _pending(tmp_path, canonical_children)
    clock = (outdir / "run-start.json").read_bytes()
    start = read_json(outdir / "run-start.json")
    assert start["version"] == "1.0.0"
    assert start["deadline_unix"] == start["started_unix"] + 300.0
    expiry = start["deadline_unix"]
    monkeypatch.setattr(runtime.time, "time", lambda: expiry + 0.01)
    _assert_finish_refuses_before_children(run, monkeypatch)
    assert (outdir / "run-start.json").read_bytes() == clock


@pytest.mark.parametrize("custom", [False, True])
def test_existing_core_default_and_custom_handoff_report_suffix_keeps_provisional_contract(
    tmp_path, monkeypatch, custom,
):
    outdir = tmp_path / "pipeline"
    prefix = runner.run_pipeline(CLIENT, PEERS, geo="tier1", vertical="standard", source="fixture",
                                 outdir=outdir, stop_after="plan", delivery_level="demo")
    assert prefix.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}, prefix.error
    assert UPSTREAM_JSON_NAMES == UPSTREAM
    before, clock = _bytes(outdir), (outdir / "run-start.json").read_bytes()
    handoff = tmp_path / "custom-handoff" if custom else outdir / ".narrative-handoff"
    prepare_handoff(outdir, handoff, run_id=prefix.run_id, provider="host")
    _write_host_fixture(handoff)
    validate_handoff(handoff)
    finalize_handoff(outdir, handoff)
    monkeypatch.setattr(runner, "resolve_source", _forbidden)
    result = runner.run_pipeline(
        CLIENT, PEERS, geo="tier1", vertical="standard", source="fixture", outdir=outdir,
        force_from="report", rebuild_saved=True, narrative_mode="host", narrative_handoff=handoff,
        narrative_response=handoff / "response.json", delivery_level="demo",
    )
    assert result.status in {ResultStatus.SUCCESS, ResultStatus.SUCCESS_WITH_WARNINGS}, result.error
    assert result.ran == ("report",)
    assert result.report_path is None and result.provisional_report_path == outdir / "report.xlsx"
    assert is_valid_bound_report(outdir / "report.xlsx")
    assert _bytes(outdir) == before and (outdir / "run-start.json").read_bytes() == clock
    _assert_no_money_approval(outdir)


def test_narrative_and_global_allowances_are_the_existing_frozen_values():
    assert runtime.GLOBAL_DEADLINE_SECONDS == 300
    assert (NARRATIVE_BUDGET_SECONDS, NARRATIVE_CALL_SECONDS, NARRATIVE_MAX_ATTEMPTS,
            NARRATIVE_RETRY_PAUSE_SECONDS) == (60, 25, 2, 8)


@pytest.mark.parametrize("interruption,expected", [(EOFError, LaunchError), (KeyboardInterrupt, KeyboardInterrupt)])
def test_no_budget_intake_EOF_or_cancellation_starts_no_work(monkeypatch, tmp_path, interruption, expected):
    seed = _seed()
    seed.pop("geo")
    monkeypatch.setattr(security, "terminal_available", lambda: True)
    monkeypatch.setattr(runtime, "invoke", _forbidden)

    def interrupted_input(prompt):
        assert prompt.startswith("geo")
        raise interruption()

    monkeypatch.setattr("builtins.input", interrupted_input)
    with pytest.raises(expected):
        launch_cli.intake(seed)
    assert list(tmp_path.iterdir()) == []


def test_no_budget_omission_does_not_allow_foreign_fixture_subject(monkeypatch, tmp_path):
    _bridge_current_admission(monkeypatch)
    run = spec.save(_seed(domain="foreign-synthetic.invalid"), tmp_path / "run")
    monkeypatch.setattr(runtime, "invoke", _forbidden)
    with pytest.raises(LaunchError):
        runtime.start(run)
    assert not (run / "pipeline").exists()
    assert not (run / "pipeline-attempt.json").exists()


def test_old_saved_input_missing_output_is_not_repaired_or_prompted(monkeypatch, tmp_path):
    run = spec.save(_seed(output="deterministic"), tmp_path / "run")
    path = run / "launch-input.json"
    document = read_json(path)
    document.pop("output")
    _write(path, document)
    original = path.read_bytes()
    monkeypatch.setattr(security, "ask", _forbidden)
    monkeypatch.setattr(runtime, "invoke", _forbidden)
    with pytest.raises(LaunchError, match="Missing essentials: output"):
        runtime.start(run)
    assert path.read_bytes() == original
    assert not (run / "pipeline").exists()


def test_finished_no_budget_run_is_not_implicitly_retried(tmp_path, monkeypatch, canonical_children):
    _bridge_current_admission(monkeypatch)
    run, outdir, _ = _pending(tmp_path, canonical_children)
    monkeypatch.setattr(runner, "resolve_source", _forbidden)
    result = runtime.finish(run)
    assert result["returncode"] == 0 and result["provisional_report"]
    before = _bytes(outdir)
    workbook = (outdir / "report.xlsx").read_bytes()
    receipt = (run / "finish-result.json").read_bytes()
    monkeypatch.setattr(runtime, "offline_invoke", _forbidden)
    with pytest.raises(LaunchError, match="already finished"):
        runtime.finish(run)
    assert _bytes(outdir) == before
    assert (outdir / "report.xlsx").read_bytes() == workbook
    assert (run / "finish-result.json").read_bytes() == receipt


def _watch_prepare_boundary(monkeypatch, *, name=None, mutation=None):
    """Observe real through-plan bytes at the entry to the prepare child.

    The caller's existing canonical_children fixture still runs the actual
    narrative prepare. Only one upstream file changes; state, result, clock and
    identity records are never altered by this test seam.
    """
    original_invoke = runtime.invoke
    observations = []

    def watched_invoke(args, **kwargs):
        preparing = args[2] == "linkscope.narrative" and args[3] == "prepare"
        if preparing:
            outdir = Path(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--outdir=")))
            before = _bytes(outdir)
            clock = (outdir / "run-start.json").read_bytes()
            facts = _facts(outdir)
            if name is not None:
                path = outdir / name
                if mutation == "whitespace":
                    path.write_bytes(path.read_bytes() + b"\n ")
                else:
                    assert mutation == "metadata"
                    document = read_json(path, max_bytes=4_194_304)
                    document["synthetic_prepare_window_metadata"] = "fixture-only byte provenance drift"
                    _write(path, document)
            after = _bytes(outdir)
            assert _facts(outdir) == facts, "Prepare-window mutation must be absent from narrative facts"
            assert (outdir / "run-start.json").read_bytes() == clock
            observations.append({"before": before, "after": after, "outdir": outdir, "clock": clock})
        result = original_invoke(args, **kwargs)
        if preparing:
            assert result.returncode == 0, "The real unchanged-facts prepare must succeed as the fixture control"
        return result

    monkeypatch.setattr(runtime, "invoke", watched_invoke)
    return observations


@pytest.mark.parametrize("name", UPSTREAM)
@pytest.mark.parametrize("mutation", ["whitespace", "metadata"])
def test_upstream_byte_mutation_during_prepare_refuses_before_reusable_host_state(
    tmp_path, monkeypatch, canonical_children, name, mutation,
):
    # The bridge isolates the old launch admission blocker; it supplies no
    # money and does not change any prefix, prepare or snapshot implementation.
    _bridge_current_admission(monkeypatch)
    observations = _watch_prepare_boundary(monkeypatch, name=name, mutation=mutation)
    run = spec.save(_seed(), tmp_path / "run")
    with pytest.raises(LaunchError):
        runtime.start(run)
    assert len(observations) == 1
    observed = observations[0]
    assert observed["after"][name] != observed["before"][name]
    assert all(observed["before"][other] == observed["after"][other] for other in UPSTREAM if other != name)
    assert _bytes(observed["outdir"]) == observed["after"], "A refusal must preserve the mutated evidence"
    assert (observed["outdir"] / "run-start.json").read_bytes() == observed["clock"]
    assert not (run / "host-state.json").exists(), "Changed prefix bytes must not become reusable host state"
    assert not (run / "finish-result.json").exists()
    assert not (observed["outdir"] / "report.xlsx").exists()
    assert not (run / "tariff-targets.json").exists()


def test_unchanged_prepare_keeps_original_through_plan_bytes_for_source_free_finish(
    tmp_path, monkeypatch, canonical_children,
):
    _bridge_current_admission(monkeypatch)
    observations = _watch_prepare_boundary(monkeypatch)
    run, outdir, _ = _pending(tmp_path, canonical_children)
    assert len(observations) == 1
    observed = observations[0]
    assert observed["before"] == observed["after"] == _bytes(outdir)
    monkeypatch.setattr(runner, "resolve_source", _forbidden)
    result = runtime.finish(run)
    assert result["returncode"] == 0 and result["report"] is None
    assert result["client_approved"] is False
    assert result["provisional_report"] == str(outdir / "report.xlsx")
    assert is_valid_bound_report(outdir / "report.xlsx")
    assert _bytes(outdir) == observed["before"]
    assert (outdir / "run-start.json").read_bytes() == observed["clock"]
    _assert_no_money_approval(outdir)


def _watch_report_boundary(monkeypatch, *, name=None, mutation=None, phase="entry"):
    """Run the actual report child, changing a single stage at its boundary."""
    original_invoke = runtime.invoke
    observations = []

    def mutate(outdir):
        path = outdir / name
        if mutation == "whitespace":
            path.write_bytes(path.read_bytes() + b"\n ")
        else:
            assert mutation == "metadata"
            document = read_json(path, max_bytes=4_194_304)
            # Every canonical stage has this schema-valid metadata field; it
            # is absent from narrative facts and is not the invocation clock.
            assert "produced_at" in document
            assert document["produced_at"] != "2000-01-01T00:00:00Z"
            document["produced_at"] = "2000-01-01T00:00:00Z"
            _write(path, document)

    def watched_invoke(args, **kwargs):
        reporting = args[2] == "linkscope.pipeline" and "--force-from=report" in args
        if reporting:
            outdir = Path(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--outdir=")))
            before, facts = _bytes(outdir), _facts(outdir)
            if name is not None and phase == "entry":
                mutate(outdir)
                assert _facts(outdir) == facts
        result = original_invoke(args, **kwargs)
        if reporting:
            assert result.returncode == 0, "The actual report child must succeed as the publication control"
            report = outdir / "report.xlsx"
            assert report.is_file() and is_valid_bound_report(report)
            if name is not None and phase == "return":
                mutate(outdir)
                assert _facts(outdir) == facts
            observations.append({
                "before": before, "after": _bytes(outdir), "outdir": outdir,
                "diagnostics": {other: (outdir / other).read_bytes() for other in
                                ("run-manifest.json", "run-log.json", "narrative.json")
                                if (outdir / other).is_file()},
            })
        return result

    monkeypatch.setattr(runtime, "invoke", watched_invoke)
    return observations


def _spy_canonical_report_abort(monkeypatch, observations):
    """Keep real cleanup semantics and record whether cleanup follows the child."""
    from linkscope.pipeline import report_binding

    original_abort = report_binding.abort_report_artifacts
    calls = []

    def abort(report_path):
        calls.append({"path": Path(report_path), "after_report_child": bool(observations)})
        return original_abort(report_path)

    monkeypatch.setattr(report_binding, "abort_report_artifacts", abort)
    # Preserve the same public owner when the wrapper imported its facade by
    # name; the actual canonical cleanup still performs every filesystem edit.
    if getattr(runtime, "abort_report_artifacts", None) is original_abort:
        monkeypatch.setattr(runtime, "abort_report_artifacts", abort)
    return calls


@pytest.mark.parametrize("name", UPSTREAM)
@pytest.mark.parametrize("mutation", ["whitespace", "metadata"])
@pytest.mark.parametrize("phase", ["entry", "return"])
def test_upstream_drift_at_report_boundary_refuses_exposure_and_aborts_fresh_artifacts(
    tmp_path, monkeypatch, canonical_children, name, mutation, phase,
):
    _bridge_current_admission(monkeypatch)
    run, outdir, handoff = _pending(tmp_path, canonical_children)
    original = _bytes(outdir)
    protected = {path: path.read_bytes() for path in (
        run / "host-state.json", run / "pipeline-result.json", outdir / "run-start.json",
        handoff / "identity.json",
    )}
    observations = _watch_report_boundary(monkeypatch, name=name, mutation=mutation, phase=phase)
    cleanup = _spy_canonical_report_abort(monkeypatch, observations)
    monkeypatch.setattr(runner, "resolve_source", _forbidden)
    try:
        result = runtime.finish(run)
    except LaunchError:
        pass
    else:
        assert result["returncode"] != 0, "Report drift must not expose a successful child result"
        assert result["report"] is result["provisional_report"] is None
        assert result["client_approved"] is False
    assert len(observations) == 1
    observed = observations[0]
    assert observed["before"] == original
    assert observed["after"][name] != original[name]
    assert all(observed["after"][other] == original[other] for other in UPSTREAM if other != name)
    assert _bytes(outdir) == observed["after"], "Changed upstream evidence must never be restored or deleted"
    assert all(path.read_bytes() == data for path, data in protected.items())
    assert all((outdir / other).read_bytes() == data for other, data in observed["diagnostics"].items())
    assert any(call == {"path": outdir / "report.xlsx", "after_report_child": True} for call in cleanup)
    assert not (outdir / "report.xlsx").exists()
    assert not (outdir / "report-binding.json").exists()
    assert not (outdir / "report.xlsx.tmp").exists()
    assert not (outdir / "report-binding.json.tmp").exists()
    assert not is_valid_bound_report(outdir / "report.xlsx")


def test_unchanged_report_boundary_keeps_original_bytes_and_exposes_only_provisional_workbook(
    tmp_path, monkeypatch, canonical_children,
):
    _bridge_current_admission(monkeypatch)
    run, outdir, _ = _pending(tmp_path, canonical_children)
    before, clock = _bytes(outdir), (outdir / "run-start.json").read_bytes()
    observations = _watch_report_boundary(monkeypatch)
    monkeypatch.setattr(runner, "resolve_source", _forbidden)
    result = runtime.finish(run)
    assert result["returncode"] == 0 and result["report"] is None
    assert result["client_approved"] is False
    assert result["provisional_report"] == str(outdir / "report.xlsx")
    assert is_valid_bound_report(outdir / "report.xlsx")
    assert len(observations) == 1 and observations[0]["before"] == observations[0]["after"] == before
    assert _bytes(outdir) == before and (outdir / "run-start.json").read_bytes() == clock
    _assert_no_money_approval(outdir)
