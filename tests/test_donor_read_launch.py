# -*- coding: utf-8 -*-
"""F2 falsifier: consent, launch and host continuation (contract LIVE-DONOR-READS-20261004 s7.1, s7.3, s9).

Written before the implementation, from the contract only. The canonical
children run in this process (``runtime.invoke`` replaced by an in-process
dispatcher), so spies on the source factory, the page fetcher and the session
see the child's work. The vendor is the offline recorded transport; the page
side is an injected fetcher that never touches a socket.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from linkscope.launch import runtime, security, spec
from linkscope.launch.inputs import LaunchError
from linkscope.pipeline import runner as runner_module
from tests.donor_read_fakes import (
    CLIENT,
    DONOR_READS_NAME,
    POLICY_ID,
    RIVALS,
    STAGE_FILES,
    TARGETS,
    FetcherProbe,
    RecordingTransport,
    SessionRecord,
    fetch_module,
    file_hashes,
    find_values,
    in_process_invoke,
    install_spy_session,
    live_source,
    plan_module,
    policy_sha,
    sessions_module,
    write_author_response,
)
from tests.offline_ahrefs import DUMMY_API_KEY, block_sockets

NEW_NOTICE = "Only the public donor reads described under donor_reads; no other site fetches"


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


def inputs(**changes: Any) -> dict[str, Any]:
    value = dict(domain=CLIENT, geo="tier1", vertical="standard", source="fixture",
                 output="deterministic", competitors=list(RIVALS))
    value.update(changes)
    return value


def live_inputs(**changes: Any) -> dict[str, Any]:
    value = inputs(source="ahrefs", country_code="US", backlink_sample_limit=100,
                   top_pages_limit=25, organic_keywords_limit=25, exact_nonspam_row_budget=10)
    value.update(changes)
    return value


def approve(monkeypatch: pytest.MonkeyPatch, scopes: list[dict[str, Any]] | None = None) -> None:
    def authorize(scope: dict[str, Any]) -> security.Permit:
        if scopes is not None:
            scopes.append(scope)
        return security.Permit(spec.fingerprint(scope), security.time.monotonic())

    monkeypatch.setattr(security, "authorize", authorize)
    monkeypatch.setattr(security, "hidden_key", lambda: pytest.fail("key prompt"))
    monkeypatch.setenv("AHREFS_API_KEY", DUMMY_API_KEY)


def numbers(value: Any) -> set[float]:
    return {item for item in find_values(value, lambda v: isinstance(v, (int, float)) and not isinstance(v, bool))}


def has_flag(args: list[str], name: str) -> bool:
    return any(item == name or item.startswith(name + "=") for item in args)


# ---- 7.1 consent ------------------------------------------------------------------

@pytest.mark.parametrize("output, reserve", [("deterministic", 30), ("host", 200)])
def test_live_spec_defaults_to_reads_on_and_preflight_shows_the_whole_scope(
    tmp_path: Path, output: str, reserve: int,
) -> None:
    extra = {"tariff_targets": dict(TARGETS)} if output == "host" else {}
    run = spec.save(live_inputs(output=output, **extra), tmp_path / "run")
    loaded = spec.load(run)
    scope = runtime.preflight(loaded, run, list(RIVALS))
    block = scope["donor_reads"]
    strings = find_values(block, lambda v: isinstance(v, str))
    assert POLICY_ID in strings and policy_sha() in strings
    assert find_values(block, lambda v: isinstance(v, (list, tuple)) and list(v) == [CLIENT, *RIVALS]), \
        "the approved subject set, client first"
    assert "no page bytes kept" in json.dumps(block, ensure_ascii=False).lower()
    assert reserve in numbers(block), "R for this run"
    assert NEW_NOTICE in scope["notice"] and "No site fetches" not in scope["notice"]
    args = runtime.pipeline_arguments(loaded, run, list(RIVALS), tmp_path / "out")
    assert f"--donor-reads={POLICY_ID}" in args
    assert f"--donor-reads-policy-sha256={policy_sha()}" in args


def test_explicit_opt_out_drops_the_flags(tmp_path: Path) -> None:
    run = spec.save(live_inputs(donor_reads=False), tmp_path / "run")
    args = runtime.pipeline_arguments(spec.load(run), run, list(RIVALS), tmp_path / "out")
    assert not has_flag(args, "--donor-reads") and not has_flag(args, "--donor-reads-policy-sha256")


@pytest.mark.parametrize("route", ["fixture", "manual", "saved_from"])
def test_donor_reads_true_on_an_offline_or_saved_spec_is_a_launch_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str,
) -> None:
    approve(monkeypatch)
    monkeypatch.setattr(runtime, "invoke", lambda *a, **k: pytest.fail("child started"))
    if route == "saved_from":
        saved = tmp_path / "saved"
        saved.mkdir()
        for name in ("raw.json", "run-manifest.json"):
            (saved / name).write_text("{}", encoding="utf-8")
        value = live_inputs(saved_from=str(saved), donor_reads=True)
    else:
        value = inputs(source=route, donor_reads=True)
    with pytest.raises(LaunchError) as caught:
        run = spec.save(value, tmp_path / "run")
        runtime.start(run)
    assert "Unknown launch fields" not in str(caught.value), "donor_reads must be a known field"


@pytest.mark.parametrize("route", ["fixture", "manual", "saved_from"])
def test_offline_and_saved_specs_never_request_donor_reads(tmp_path: Path, route: str) -> None:
    """Control (passes on the base and must keep passing): 3.3 routes carry no reads."""
    if route == "saved_from":
        saved = tmp_path / "saved"
        saved.mkdir()
        for name in ("raw.json", "run-manifest.json"):
            (saved / name).write_text("{}", encoding="utf-8")
        value = live_inputs(saved_from=str(saved))
    else:
        value = inputs(source=route)
    run = spec.save(value, tmp_path / "run")
    loaded = spec.load(run)
    args = runtime.pipeline_arguments(loaded, run, list(RIVALS), tmp_path / "out")
    assert not has_flag(args, "--donor-reads")
    assert "donor_reads" not in runtime.preflight(loaded, run, list(RIVALS))


def _mutated_policy(policy: Any) -> Any:
    import dataclasses

    if isinstance(policy, dict):
        return {**policy, "falsifier_probe": 1}
    if dataclasses.is_dataclass(policy):
        for field in dataclasses.fields(policy):
            value = getattr(policy, field.name)
            if isinstance(value, int) and not isinstance(value, bool):
                return dataclasses.replace(policy, **{field.name: value + 1})
    raise AssertionError(f"cannot mutate POLICY of type {type(policy).__name__}")


def test_preflight_fingerprint_changes_when_the_policy_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = plan_module()
    run = spec.save(live_inputs(), tmp_path / "run")
    loaded = spec.load(run)
    before = runtime.preflight(loaded, run, list(RIVALS))
    sha_before = policy_sha()
    monkeypatch.setattr(plan, "POLICY", _mutated_policy(plan.POLICY))
    after = runtime.preflight(loaded, run, list(RIVALS))
    assert policy_sha() != sha_before
    assert sha_before in find_values(before["donor_reads"], lambda v: isinstance(v, str))
    assert policy_sha() in find_values(after["donor_reads"], lambda v: isinstance(v, str))
    assert spec.fingerprint(after) != spec.fingerprint(before)


def test_authorization_and_attempt_receipt_carry_the_policy_sha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    scopes: list[dict[str, Any]] = []
    approve(monkeypatch, scopes)
    children: list[list[str]] = []

    def child(args: list[str], **kwargs: Any) -> Any:
        children.append(args)
        return 0, json.dumps({"status": "REQUIRES_REVIEW", "generation_passed": False, "codes": [],
                              "report": None, "provisional_report": None, "error": None,
                              "withheld_reasons": []})

    monkeypatch.setattr(runtime, "invoke", child)
    run = spec.save(live_inputs(), tmp_path / "run")
    runtime.start(run)
    assert len(scopes) == 1 and "donor_reads" in scopes[0], "AUTHORIZE covers the read scope"
    assert f"--donor-reads-policy-sha256={policy_sha()}" in children[0]
    receipt = json.loads((run / "pipeline-attempt.json").read_text(encoding="utf-8"))
    assert policy_sha() in find_values(receipt, lambda v: isinstance(v, str))


# ---- 7.3 host continuation through runtime.start / finish ----------------------------

class Spies:
    """Counts the source factory, the page fetcher and session construction from a moment on."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, record: SessionRecord | None) -> None:
        self.monkeypatch = monkeypatch
        self.record = record
        self.sources: list[Any] = []
        self.fetchers: list[Any] = []

    def source_factory(self, transport: RecordingTransport) -> None:
        def resolve(source: Any, **kwargs: Any) -> Any:
            self.sources.append(source)
            return live_source(transport, budget=int(kwargs.get("exact_nonspam_row_budget") or 10))

        self.monkeypatch.setattr(runner_module, "resolve_source", resolve)

    def page_fetcher(self) -> None:
        fetch = fetch_module()
        self.monkeypatch.setattr(fetch.Fetcher, "__init__",
                                 lambda instance, *a, **k: self.fetchers.append("Fetcher"))


def _host_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: dict[str, Any], *,
               record: SessionRecord | None, factory_calls: list[str] | None) -> dict[str, Any]:
    approve(monkeypatch)
    children: list[list[str]] = []
    monkeypatch.setattr(runtime, "invoke", in_process_invoke(children))
    spies = Spies(monkeypatch, record)
    spies.source_factory(RecordingTransport())
    if record is not None:
        fetch = fetch_module()

        def unavailable() -> None:
            raise fetch.DeadlineReached()

        def overrides(original: dict[str, Any]) -> dict[str, Any]:
            def fetcher_factory(*args: Any, **kwargs: Any) -> Any:
                assert factory_calls is not None
                factory_calls.append("page")
                return FetcherProbe(unavailable)
            return {"fetcher_factory": fetcher_factory}

        install_spy_session(monkeypatch, record, overrides=overrides)
    run = spec.save(value, tmp_path / "run")
    started = runtime.start(run)
    outdir = run / "pipeline"
    handoff = outdir / ".narrative-handoff"
    state = {
        "run": run, "outdir": outdir, "started": started, "children": children, "spies": spies,
        "stages": file_hashes(outdir, STAGE_FILES),
        "clock": (outdir / "run-start.json").read_bytes(),
        "manifest": json.loads((outdir / "run-manifest.json").read_text(encoding="utf-8")),
        "constructions": 0 if record is None else len(record.constructions),
        "start_sources": list(spies.sources),
    }
    write_author_response(handoff)
    spies.sources.clear()
    if record is not None:
        spies.page_fetcher()
    state["finished"] = runtime.finish(run)
    return state


def _assert_continuation(state: dict[str, Any]) -> None:
    started, finished, outdir = state["started"], state["finished"], state["outdir"]
    assert started["status"] == "AWAITING_HOST_RESPONSE", started
    assert finished["status"] != "FAILED", finished
    assert finished.get("report") or finished.get("provisional_report"), finished
    final = state["children"][-1]
    assert "--rebuild-saved" in final and "--force-from=report" in final
    assert file_hashes(outdir, STAGE_FILES) == state["stages"], "the six upstream stages are untouched"
    assert all(state["stages"][name] for name in STAGE_FILES)
    assert (outdir / "run-start.json").read_bytes() == state["clock"], "no clock reset"
    assert state["spies"].sources == [], "finish resolved a source"


def test_host_continuation_with_reads_off_is_network_free_and_keeps_upstream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Control (passes on the base): explicit opt-out where known, else the base spec."""
    value = live_inputs(output="host", tariff_targets=dict(TARGETS), donor_reads=False)
    try:
        spec.normalize(value)
    except LaunchError as exc:
        assert "Unknown launch fields" in str(exc)
        value.pop("donor_reads")
    state = _host_flow(tmp_path, monkeypatch, value, record=None, factory_calls=None)
    _assert_continuation(state)
    assert state["start_sources"] == ["ahrefs"]
    assert not (state["outdir"] / DONOR_READS_NAME).exists()


def test_host_continuation_with_reads_on_reads_at_start_and_carries_the_descriptor_at_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions_module()  # the session module must exist
    record = SessionRecord()
    factory_calls: list[str] = []
    value = live_inputs(output="host", tariff_targets=dict(TARGETS))
    state = _host_flow(tmp_path, monkeypatch, value, record=record, factory_calls=factory_calls)
    start_args = state["children"][0]
    assert f"--donor-reads={POLICY_ID}" in start_args and "--stop-after=plan" in start_args
    assert state["start_sources"] == ["ahrefs"]
    assert state["constructions"] == 1 and factory_calls, "start must read donors"
    assert (state["outdir"] / DONOR_READS_NAME).is_file()
    calls_at_start = len(factory_calls)
    _assert_continuation(state)
    final = state["children"][-1]
    assert f"--donor-reads={POLICY_ID}" in final
    assert f"--donor-reads-policy-sha256={policy_sha()}" in final
    assert len(record.constructions) == state["constructions"], "finish constructed a session"
    assert len(factory_calls) == calls_at_start and state["spies"].fetchers == []
    manifest = json.loads((state["outdir"] / "run-manifest.json").read_text(encoding="utf-8"))
    expected = {"policy_id": POLICY_ID, "policy_sha256": policy_sha()}
    assert state["manifest"]["input"]["settings"]["donor_reads"] == expected
    assert manifest["input"]["settings"]["donor_reads"] == expected
    assert manifest["fingerprint"] == state["manifest"]["fingerprint"]


def test_finish_of_a_reads_on_run_without_the_descriptor_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reads-off continuation of a reads-on bundle must refuse, never rebuild on the baseline."""
    record = SessionRecord()
    factory_calls: list[str] = []
    value = live_inputs(output="host", tariff_targets=dict(TARGETS))
    real_arguments = runtime.pipeline_arguments
    calls = {"n": 0}

    def drop_on_finish(*args: Any, **kwargs: Any) -> list[str]:
        calls["n"] += 1
        produced = real_arguments(*args, **kwargs)
        if calls["n"] == 1:
            return produced
        return [item for item in produced if not item.startswith("--donor-reads")]

    monkeypatch.setattr(runtime, "pipeline_arguments", drop_on_finish)
    state = _host_flow(tmp_path, monkeypatch, value, record=record, factory_calls=factory_calls)
    assert any(item.startswith("--donor-reads") for item in state["children"][0])
    assert state["finished"]["status"] == "FAILED"
    assert file_hashes(state["outdir"], STAGE_FILES) == state["stages"]
    assert state["spies"].sources == []
    assert not (state["outdir"] / "report.xlsx").exists()
