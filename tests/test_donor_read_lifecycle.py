# -*- coding: utf-8 -*-
"""F2 falsifier: session lifecycle, cancel and final match (contract LIVE-DONOR-READS-20261004 s6, s9).

Written before the implementation, from the contract only. The session is
replaced through ``linkscope.pipeline.donor_reads.DonorReadSession``: a pure
recorder on failure paths (it must be cancelled once and never joined) and a
recording subclass of the real session on success paths.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from linkscope.collect import engine
from linkscope.pipeline import runner as runner_module
from linkscope.pipeline.deadline import RunDeadline
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.status import ResultStatus
from linkscope.sources.ahrefs import PATHS
from tests.donor_read_fakes import (
    CLIENT,
    DONOR_READS_NAME,
    POLICY_ID,
    RIVALS,
    SUBJECTS,
    WAIT,
    EventLog,
    FakeClock,
    FetcherProbe,
    RecordingTransport,
    SessionRecord,
    fetch_module,
    find_values,
    install_fake_session,
    install_spy_session,
    live_source,
    pipeline_settings,
    plan_module,
    sha256_bytes,
    stable_document,
)
from tests.offline_ahrefs import block_sockets


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


def _run(tmp: Path, transport: RecordingTransport, *, reads: bool, competitors: Any = RIVALS,
         **kwargs: Any) -> Any:
    cfg = pipeline_settings(POLICY_ID if reads else None)
    try:
        return run_pipeline(
            CLIENT, None if competitors is None else list(competitors), cfg, outdir=tmp,
            source=live_source(transport), run_id="ldr-life", **kwargs,
        )
    except Exception as exc:  # noqa: BLE001 - compared as an outcome, reads on vs off
        return exc


def _outcome(result: Any, outdir: Path) -> dict[str, Any]:
    files = sorted(p.name for p in outdir.iterdir() if p.name != DONOR_READS_NAME) if outdir.exists() else []
    if isinstance(result, BaseException):
        return {"raised": type(result).__name__, "message": str(result), "files": files}
    return {
        "status": result.status, "error": result.error, "failure": result.failure,
        "ran": result.ran, "skipped": result.skipped, "files": files,
    }


def _donor_reads(outdir: Path) -> dict[str, Any]:
    return json.loads((outdir / DONOR_READS_NAME).read_text(encoding="utf-8"))


def _has_rows(document: Any) -> bool:
    return bool(find_values(document, lambda v: isinstance(v, dict) and "outcome" in v))


def _mark_classify(monkeypatch: pytest.MonkeyPatch, log: EventLog, clock: Any = None) -> None:
    real = runner_module.run_classify

    def spy(*args: Any, **kwargs: Any) -> Any:
        log.add("classify", at=None if clock is None else clock())
        return real(*args, **kwargs)

    monkeypatch.setattr(runner_module, "run_classify", spy)


def _capture_deadlines(monkeypatch: pytest.MonkeyPatch, clock: Any = None, *,
                       duration: float | None = None) -> list[RunDeadline]:
    made: list[RunDeadline] = []

    def factory() -> RunDeadline:
        deadline = RunDeadline(duration=duration) if clock is None else RunDeadline(duration=duration, clock=clock)
        made.append(deadline)
        return deadline

    monkeypatch.setattr(runner_module, "RunDeadline", factory)
    return made


# ---- 6.1 construction, order and window reserve ------------------------------------

@pytest.mark.parametrize("narrative, reserve", [(False, 30), (True, 200)], ids=["R30", "R200-handoff"])
def test_session_is_built_started_joined_and_closed_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, narrative: bool, reserve: int,
) -> None:
    record = SessionRecord()
    install_spy_session(monkeypatch, record)
    deadlines = _capture_deadlines(monkeypatch)
    _mark_classify(monkeypatch, record.log)
    extra: dict[str, Any] = {"stop_after": "classify"}
    if narrative:
        extra["narrative_handoff"] = tmp_path / "handoff"
    result = _run(tmp_path / "out", RecordingTransport(record.log, spam_only=True), reads=True, **extra)
    assert not isinstance(result, BaseException) and result.status is not ResultStatus.FAILED, result
    assert len(record.constructions) == 1
    built = record.constructions[0]
    kwargs, args = built["kwargs"], built["args"]
    policy = kwargs.get("policy", args[0] if args else None)
    assert policy is plan_module().POLICY
    assert kwargs["deadline"] is deadlines[0], "the run's own deadline, never a new clock"
    assert kwargs["reserve_s"] == reserve
    assert list(kwargs["approved_subjects"]) == list(SUBJECTS)
    seq = {kind: [e["seq"] for e in record.log.of(kind)] for kind in
           ("start", "bind", "join", "classify", "close", "cancel", "paid")}
    assert len(seq["start"]) == 1 and seq["start"][0] < min(seq["paid"]), "start before any paid call"
    assert [e["domains"] for e in record.log.of("bind")] == [list(SUBJECTS)]
    assert len(seq["join"]) == 1 and max(seq["paid"]) < seq["join"][0] < seq["classify"][0]
    assert seq["cancel"] == [] and len(seq["close"]) >= 1
    assert (tmp_path / "out" / DONOR_READS_NAME).is_file()


def test_no_session_when_classify_is_not_planned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = SessionRecord()
    install_fake_session(monkeypatch, record)
    off = _run(tmp_path / "off", RecordingTransport(spam_only=True), reads=False, stop_after="collect")
    on = _run(tmp_path / "on", RecordingTransport(spam_only=True), reads=True, stop_after="collect")
    assert record.constructions == []
    assert _outcome(on, tmp_path / "on") == _outcome(off, tmp_path / "off")
    assert not (tmp_path / "on" / DONOR_READS_NAME).exists()


# ---- 6.2 every cancel trigger ---------------------------------------------------------

def _trigger(name: str, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], dict[str, Any]]:
    """Transport options and run options that make collection fail in the named way."""
    if name == "subject_failure":
        return {"failure": (PATHS["all-backlinks"], RIVALS[1], 500)}, {}
    if name == "refused_wave":
        return {"failure": (PATHS["domain-rating"], CLIENT, 401)}, {}
    if name == "exact_phase_failure":
        return {"failure": (PATHS["refdomains"], RIVALS[1], 401)}, {}
    if name == "write_error":
        def refuse(*args: Any, **kwargs: Any) -> Any:
            raise OSError(28, "No space left on device")
        monkeypatch.setattr(engine, "_write_json", refuse)
        return {}, {}
    if name == "discovery_stop":
        return {}, {"competitors": None}
    if name == "after_stage_deadline":
        clock = FakeClock()
        _capture_deadlines(monkeypatch, clock, duration=300.0)
        real = runner_module.run_collect

        def late(*args: Any, **kwargs: Any) -> Any:
            value = real(*args, **kwargs)
            clock.advance(400.0)
            return value

        monkeypatch.setattr(runner_module, "run_collect", late)
        return {}, {}
    raise AssertionError(name)


TRIGGERS = (
    "subject_failure", "refused_wave", "exact_phase_failure", "write_error",
    "discovery_stop", "after_stage_deadline",
)


@pytest.mark.parametrize("parallel", [False, True], ids=["serial", "parallel"])
@pytest.mark.parametrize("trigger", TRIGGERS)
def test_each_cancel_trigger_cancels_once_and_the_run_fails_as_with_reads_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trigger: str, parallel: bool,
) -> None:
    record = SessionRecord()
    install_fake_session(monkeypatch, record)
    transport_options, run_options = _trigger(trigger, monkeypatch)
    off_t = RecordingTransport(parallel=parallel, **transport_options)
    off = _run(tmp_path / "off", off_t, reads=False, **run_options)
    assert record.constructions == [], "reads off constructs no session"
    if trigger == "after_stage_deadline":
        transport_options, run_options = _trigger(trigger, monkeypatch)
    on_t = RecordingTransport(record.log, parallel=parallel, **transport_options)
    on = _run(tmp_path / "on", on_t, reads=True, **run_options)

    expected = _outcome(off, tmp_path / "off")
    assert expected.get("status", ResultStatus.FAILED) is ResultStatus.FAILED or "raised" in expected
    assert _outcome(on, tmp_path / "on") == expected
    assert not (tmp_path / "on" / DONOR_READS_NAME).exists()
    if not parallel:
        assert on_t.calls == off_t.calls, "paid calls are unchanged by the session"
    constructed = len(record.constructions)
    if trigger != "discovery_stop":
        assert constructed == 1, "reads on with collect+classify planned must build the session"
    if constructed:
        cancels = record.log.of("cancel")
        assert len(cancels) == 1 and cancels[0]["reason"] == "collect_failed"
        assert record.log.of("join") == []
        assert len(record.log.of("start")) == 1
        assert not any(offer["after_cancel"] for offer in record.log.of("offer"))
        assert record.log.of("close"), "close_pages() closes the session too"


def test_exact_phase_failure_cancels_after_every_offer_arrived(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = SessionRecord()
    install_fake_session(monkeypatch, record)
    transport = RecordingTransport(record.log, failure=(PATHS["refdomains"], RIVALS[1], 401))
    result = _run(tmp_path, transport, reads=True)
    assert not isinstance(result, BaseException) and result.status is ResultStatus.FAILED
    offers = record.log.of("offer")
    cancels = record.log.of("cancel")
    assert sorted(o["j"] for o in offers) == [0, 1, 2, 3]
    assert len(cancels) == 1 and max(o["seq"] for o in offers) < cancels[0]["seq"]
    assert not (tmp_path / DONOR_READS_NAME).exists()


# ---- 6.3 final match: any mismatch discards everything ----------------------------------

def _discarded(outdir: Path, reason_prefix: str = "discarded:") -> dict[str, Any]:
    document = _donor_reads(outdir)
    assert str(document.get("status", "")).startswith(reason_prefix), document.get("status")
    assert not _has_rows(document), "a discarded record carries no rows"
    raw_sha = sha256_bytes((outdir / "raw.json").read_bytes())
    assert raw_sha in find_values(document, lambda v: isinstance(v, str)), "the raw.json sha is recorded"
    return document


def test_row_mutation_after_the_seam_discards_all(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = engine._enrich_collection_profiles

    def mutate(launch: Any, wave: Any, scratch: Any) -> None:
        real(launch, wave, scratch)
        wave.profiles[2]["donors"][0]["anchor_text_probe"] = "changed after the seam"

    monkeypatch.setattr(engine, "_enrich_collection_profiles", mutate)
    off = _run(tmp_path / "off", RecordingTransport(spam_only=True), reads=False, stop_after="classify")
    record = SessionRecord()
    install_spy_session(monkeypatch, record)
    on = _run(tmp_path / "on", RecordingTransport(record.log, spam_only=True), reads=True,
              stop_after="classify")
    assert _outcome(on, tmp_path / "on") == _outcome(off, tmp_path / "off")
    _discarded(tmp_path / "on")
    for name in ("raw.json", "classified.json"):
        assert stable_document(tmp_path / "on" / name) == stable_document(tmp_path / "off" / name)


def test_a_failing_offer_discards_all_and_classify_runs_on_the_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    off = _run(tmp_path / "off", RecordingTransport(spam_only=True), reads=False, stop_after="classify")
    record = SessionRecord()
    install_spy_session(monkeypatch, record, failing_offer=lambda j, domain: j == 2)
    on = _run(tmp_path / "on", RecordingTransport(record.log, spam_only=True), reads=True,
              stop_after="classify")
    assert any(o["j"] == 2 for o in record.offers())
    assert _outcome(on, tmp_path / "on") == _outcome(off, tmp_path / "off")
    assert _discarded(tmp_path / "on")["status"] == "discarded:offer_failed"
    assert stable_document(tmp_path / "on" / "classified.json") == stable_document(
        tmp_path / "off" / "classified.json")


def test_a_disk_memory_raw_mismatch_discards_all(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = runner_module.run_collect

    def tamper(*args: Any, **kwargs: Any) -> Any:
        raw, error = real(*args, **kwargs)
        if raw is not None:
            dest = Path(kwargs["dest"])
            document = json.loads(dest.read_text(encoding="utf-8"))
            document["competitors"][0]["donors"] = document["competitors"][0]["donors"][1:]
            dest.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        return raw, error

    monkeypatch.setattr(runner_module, "run_collect", tamper)
    off = _run(tmp_path / "off", RecordingTransport(spam_only=True), reads=False, stop_after="classify")
    record = SessionRecord()
    install_spy_session(monkeypatch, record)
    on = _run(tmp_path / "on", RecordingTransport(record.log, spam_only=True), reads=True,
              stop_after="classify")
    assert _outcome(on, tmp_path / "on") == _outcome(off, tmp_path / "off")
    _discarded(tmp_path / "on")
    assert stable_document(tmp_path / "on" / "classified.json") == stable_document(
        tmp_path / "off" / "classified.json")


# ---- 9 clock/overlap: one full-report fake-clock run ------------------------------------

def _overlap_run(tmp: Path, monkeypatch: pytest.MonkeyPatch, *, reserve: int) -> dict[str, Any]:
    fetch = fetch_module()
    clock = FakeClock(1000.0)
    deadlines = _capture_deadlines(monkeypatch, clock, duration=300.0)
    record = SessionRecord()
    dispatched = threading.Event()
    wave_done = threading.Event()
    waited = threading.Event()
    problems: list[str] = []
    times: dict[str, list[float]] = {"dispatch": [], "wave": [], "classify": []}
    client_arrival = 185.0 if reserve == 30 else 30.0

    def before(path: str, params: dict[str, Any]) -> None:
        target = params.get("target")
        if "where" in params or target not in (CLIENT, *RIVALS):
            return
        if target == RIVALS[-1] and not waited.is_set():
            waited.set()
            dispatched.wait(timeout=WAIT)  # staggered: the last subject starts after the first dispatch
        clock.advance(client_arrival if (target == CLIENT and path == PATHS["all-backlinks"]) else 1.0)
        times["wave"].append(clock())

    def fetcher_factory(*args: Any, **kwargs: Any) -> Any:
        times["dispatch"].append(clock())
        dispatched.set()
        should_stop = kwargs.get("should_stop")
        if not callable(should_stop) or not callable(kwargs.get("deadline_remaining")):
            problems.append("fetcher_factory lacks should_stop/deadline_remaining (5.2)")

        def occupy() -> None:
            wave_done.wait(timeout=WAIT)
            for _ in range(4000):
                if callable(should_stop) and should_stop():
                    break
                clock.advance(0.5)
                time.sleep(0.0005)
            raise fetch.DeadlineReached()

        return FetcherProbe(occupy)

    install_spy_session(monkeypatch, record,
                        overrides=lambda original: {"fetcher_factory": fetcher_factory, "clock": clock})
    real_collect = runner_module.run_collect

    def collect_then_signal(*args: Any, **kwargs: Any) -> Any:
        try:
            return real_collect(*args, **kwargs)
        finally:
            wave_done.set()

    real_classify = runner_module.run_classify

    def classify_at(*args: Any, **kwargs: Any) -> Any:
        times["classify"].append(clock())
        return real_classify(*args, **kwargs)

    monkeypatch.setattr(runner_module, "run_collect", collect_then_signal)
    monkeypatch.setattr(runner_module, "run_classify", classify_at)
    extra: dict[str, Any] = {}
    if reserve == 200:
        extra = {"narrative_handoff": tmp / "handoff", "stop_after": "plan"}
    result = _run(tmp / "out", RecordingTransport(record.log, before=before), reads=True, **extra)
    return {"result": result, "times": times, "problems": problems, "deadline": deadlines[0],
            "record": record, "out": tmp / "out"}


@pytest.mark.parametrize("reserve", [30, 200], ids=["R30", "R200"])
def test_full_report_overlap_reads_start_before_the_wave_ends_and_classify_keeps_the_reserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reserve: int,
) -> None:
    run = _overlap_run(tmp_path, monkeypatch, reserve=reserve)
    result, times = run["result"], run["times"]
    assert run["problems"] == []
    assert not isinstance(result, BaseException), result
    assert result.status is not ResultStatus.FAILED, result.error
    assert times["dispatch"], "eligible rows must be dispatched"
    assert min(times["dispatch"]) < max(times["wave"]), "reads start before the last subject finishes"
    assert len(times["classify"]) == 1
    deadline_at = run["deadline"].deadline_at
    assert times["classify"][0] <= deadline_at - reserve + 3.0, (times["classify"], deadline_at)
    assert _donor_reads(run["out"]).get("status") == "complete"


# ---- 5.5 (ruling A): donor-reads.json only after classify is ACCEPTED -----------------------

@pytest.mark.parametrize("failure", ["after_stage_deadline", "classify_raises"])
def test_no_donor_reads_record_when_classify_fails_after_the_join(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    from linkscope.pipeline.stages import PipelineError

    clock = FakeClock()
    _capture_deadlines(monkeypatch, clock, duration=300.0 if failure == "after_stage_deadline" else None)
    record = SessionRecord()
    install_spy_session(monkeypatch, record)
    real = runner_module.run_classify

    def failing_classify(*args: Any, **kwargs: Any) -> Any:
        record.log.add("classify")
        if failure == "classify_raises":
            raise PipelineError("synthetic classify failure")
        value = real(*args, **kwargs)
        clock.advance(400.0)  # past deadline_at while classify runs: classify:after-stage refuses it
        return value

    monkeypatch.setattr(runner_module, "run_classify", failing_classify)
    result = _run(tmp_path, RecordingTransport(record.log, spam_only=True), reads=True,
                  stop_after="classify")
    assert record.log.of("join") and record.log.of("classify"), "the join ran before classify"
    assert isinstance(result, BaseException) or result.status is ResultStatus.FAILED
    assert not (tmp_path / DONOR_READS_NAME).exists(), "neither a complete nor a partial record"
    assert not (tmp_path / "classified.json").exists()


# ---- 6.2 (rulings B, C): the cancel path's RunLog accounting and a kept denial ------------------

ACCOUNTING = {"requests": 7, "bytes": 12345, "in_flight": 2}


def _install_counting_session(monkeypatch: pytest.MonkeyPatch, record: SessionRecord, *,
                              denial: BaseException | None = None) -> None:
    fake = install_fake_session(monkeypatch, record)

    class CountingSession(fake):  # type: ignore[misc, valid-type]
        """A session that has sent 7 requests (12345 bytes, 2 in flight) when it is cancelled."""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.denial = denial

        def accounting(self) -> dict[str, Any]:
            record.log.add("accounting")
            return {**ACCOUNTING, "reason": "collect_failed" if self.cancelled else None}

    from tests.donor_read_fakes import sessions_module

    monkeypatch.setattr(sessions_module(), "DonorReadSession", CountingSession)


def _donor_entries(result: Any) -> list[dict[str, Any]]:
    return [row for row in result.log.records() if row.get("event") == "donor_reads"]


def test_cancel_logs_the_session_accounting_counts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = SessionRecord()
    _install_counting_session(monkeypatch, record)
    transport = RecordingTransport(record.log, failure=(PATHS["all-backlinks"], RIVALS[1], 500))
    result = _run(tmp_path, transport, reads=True)
    assert not isinstance(result, BaseException) and result.status is ResultStatus.FAILED
    assert len(record.log.of("cancel")) == 1
    entries = _donor_entries(result)
    assert len(entries) == 1, entries
    assert {key: entries[0].get(key) for key in ACCOUNTING} == ACCOUNTING
    assert "http" not in json.dumps(entries[0]), "counts only, never a URL"
    assert not (tmp_path / DONOR_READS_NAME).exists()


def test_cancel_with_a_kept_guard_denial_logs_it_and_keeps_the_collect_failure_primary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from linkscope.network_guard import NetworkGuardDenied

    failure = (PATHS["all-backlinks"], RIVALS[1], 500)
    off = _run(tmp_path / "off", RecordingTransport(failure=failure), reads=False)
    record = SessionRecord()
    _install_counting_session(monkeypatch, record,
                              denial=NetworkGuardDenied("Offline test guard blocked socket.connect"))
    on = _run(tmp_path / "on", RecordingTransport(record.log, failure=failure), reads=True)
    assert not isinstance(on, BaseException), on
    assert on.status is ResultStatus.FAILED and on.error == off.error, "the collect failure stays primary"
    logged = [row for row in on.log.records() if "NetworkGuardDenied" in json.dumps(row, ensure_ascii=False)]
    assert logged, "the denial a read met is logged on the cancel path"
    assert all(row.get("event") == "donor_reads" or "donor" in json.dumps(row) for row in logged)
