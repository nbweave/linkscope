# -*- coding: utf-8 -*-
"""F2 falsifier: the per-subject seam and its delivery (contract LIVE-DONOR-READS-20261004 s3, s9 Seam/Guard).

Written before the implementation, from the contract only. Offers must arrive
once per subject, after that subject's classification_backlinks call and (for
the client) before organic_keywords; delivery must not depend on a worker
inheriting a ContextVar; paid acquisition and raw.json must not change.
"""

from __future__ import annotations

import inspect
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from linkscope.collect import _subjects, _wave, engine
from linkscope.modules import collect as collect_facade
from linkscope.modules.collect import collect
from linkscope.network_guard import NetworkGuardDenied
from linkscope.pipeline.runner import run_pipeline
from linkscope.pipeline.status import ResultStatus
from linkscope.sources.ahrefs import PATHS
from linkscope.sources.fixture import FixtureSource
from tests.donor_read_fakes import (
    CLIENT,
    DAY,
    DONOR_READS_NAME,
    POLICY_ID,
    RIVALS,
    SUBJECTS,
    WAIT,
    EventLog,
    FetcherProbe,
    RecordingListener,
    RecordingTransport,
    SessionRecord,
    ahrefs_context_vars,
    canonical,
    fetch_module,
    hook_module,
    install_spy_session,
    live_source,
    pipeline_settings,
    settings_mapping,
    stable_document,
    subject_donor_rows,
)
from tests.offline_ahrefs import SocketBlockedError, block_sockets

NOW = datetime(2026, 9, 13, 12, 0, tzinfo=timezone.utc)


class ParallelFixture(FixtureSource):
    """A generic MetricSource that opts into the collection scheduler."""

    _collection_parallelism = 4


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("AHREFS_API_KEY", raising=False)
    with block_sockets():
        yield


def _collect_form() -> dict[str, Any]:
    form = settings_mapping()
    form.pop("tariff_targets")
    form.pop("horizon")
    return form


def _collect(transport: RecordingTransport, out: Path, *, run_id: str = "ldr-seam") -> Any:
    source = live_source(transport)
    result = collect(
        CLIENT, list(RIVALS), settings=_collect_form(), source=source,
        ahrefs_date=DAY, out_path=out, run_id=run_id, now=NOW,
    )
    return result, source


def _first(log: EventLog, *, path: str, target: str) -> int:
    return min(e["seq"] for e in log.of("paid") if e["path"] == path and e["target"] == target)


# ---- 3.2 shape: explicit, keyword-only plumbing ------------------------------

@pytest.mark.parametrize(
    "owner, name, parameter",
    [
        (engine, "_collect_subjects", "subject_rows"),
        (engine, "_collect_subject_job", "subject_rows"),
        (_wave, "run_collection_subject_wave", "donor_rows"),
        (_subjects, "collect_subject_job", "subject_rows"),
    ],
)
def test_new_seam_parameters_are_keyword_only_with_default_none(owner, name, parameter) -> None:
    signature = inspect.signature(getattr(owner, name))
    assert parameter in signature.parameters, f"{owner.__name__}.{name} lacks {parameter}="
    found = signature.parameters[parameter]
    assert found.kind is inspect.Parameter.KEYWORD_ONLY
    assert found.default is None


def test_public_collect_signature_is_unchanged() -> None:
    """Control (passes on the base): test_collect.py:445 pins this exact signature."""
    assert str(inspect.signature(collect_facade.collect)) == (
        "(domain: 'str', competitors: 'Sequence[str] | None' = None, "
        "settings: 'Mapping[str, Any] | None' = None, *, source: 'Any' = None, "
        "out_path: 'str | Path | None' = None, run_id: 'str | None' = None, "
        "ahrefs_date: 'date | str | None' = None, "
        "domain_ages: 'Mapping[str, Any] | None' = None, "
        "indexed_pages: 'Mapping[str, Any] | None' = None, "
        "site_structure: 'Any' = None, n_select: 'int | None' = None, "
        "now: 'datetime | None' = None) -> 'CollectResult'"
    )


def test_listening_sets_current_only_inside_the_block() -> None:
    hook = hook_module()
    listener = RecordingListener(EventLog())
    assert hook.current() is None
    with hook.listening(listener):
        assert hook.current() is listener
    assert hook.current() is None


# ---- 3.1 / 3.2 offers --------------------------------------------------------

@pytest.mark.parametrize("parallel", [False, True], ids=["serial", "parallel"])
def test_offers_once_per_subject_with_published_index_and_canonical_rows(tmp_path: Path, parallel: bool) -> None:
    hook = hook_module()
    log = EventLog()
    transport = RecordingTransport(log, parallel=parallel)
    listener = RecordingListener(log)
    with hook.listening(listener):
        result, _ = _collect(transport, tmp_path / "raw.json")
    assert result.ok and result.document is not None
    assert listener.binds == [list(SUBJECTS)]
    offers = log.of("offer")
    assert sorted(offer["j"] for offer in offers) == [0, 1, 2, 3], "exactly one offer per subject"
    published = subject_donor_rows(json.loads((tmp_path / "raw.json").read_text(encoding="utf-8")))
    for offer in offers:
        domain, rows = published[offer["j"]]
        assert offer["domain"] == domain == SUBJECTS[offer["j"]]
        assert offer["rows"] == rows, "the snapshot is every donor dict, canonical JSON, in order"
        assert rows, "the healthy fixture gives every subject donors"


@pytest.mark.parametrize("parallel", [False, True], ids=["serial", "parallel"])
def test_offer_follows_classification_call_and_precedes_client_keywords(tmp_path: Path, parallel: bool) -> None:
    hook = hook_module()
    log = EventLog()
    transport = RecordingTransport(log, parallel=parallel)
    with hook.listening(RecordingListener(log)):
        result, _ = _collect(transport, tmp_path / "raw.json")
    assert result.ok
    offers = {offer["domain"]: offer["seq"] for offer in log.of("offer")}
    assert set(offers) == set(SUBJECTS)
    for subject in SUBJECTS:
        classified_at = _first(log, path=PATHS["all-backlinks"], target=subject)
        assert offers[subject] > classified_at, f"{subject} offered before its classification_backlinks call"
    assert offers[CLIENT] < _first(log, path=PATHS["organic-keywords"], target=CLIENT)
    assert offers[CLIENT] < _first(log, path=PATHS["anchors"], target=CLIENT)
    exact = [e["seq"] for e in log.of("paid") if e["exact"]]
    assert exact and max(offers.values()) < min(exact), "offers belong to the wave, before the exact phase"


def test_delivery_holds_with_a_scheduler_that_does_not_copy_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    hook = hook_module()
    original = engine._ordered_parallel_map
    used: list[str] = []

    def plain_map(function, items, *, max_workers, thread_name_prefix):  # noqa: ANN001, ANN202
        if thread_name_prefix != "ahrefs-subject":
            return original(function, items, max_workers=max_workers, thread_name_prefix=thread_name_prefix)
        used.append(thread_name_prefix)
        values = list(items)
        with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(values))),
                                thread_name_prefix="plain-subject") as pool:
            futures = [pool.submit(function, value) for value in values]  # no copy_context()
            return [future.result(timeout=WAIT) for future in futures]

    monkeypatch.setattr(engine, "_ordered_parallel_map", plain_map)
    log = EventLog()
    with hook.listening(RecordingListener(log)):
        # A generic opt-in source: AhrefsSource's own exact-run scope needs copied contexts, the seam must not.
        result = collect(CLIENT, list(RIVALS), settings=_collect_form(), source=ParallelFixture(),
                         ahrefs_date=DAY, out_path=tmp_path / "raw.json", run_id="ldr-seam", now=NOW)
    assert used == ["ahrefs-subject"], "the subject wave ran on the non-copying scheduler"
    assert result.ok
    assert sorted(offer["j"] for offer in log.of("offer")) == [0, 1, 2, 3]


def test_without_a_listener_bind_is_never_called(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hook = hook_module()
    monkeypatch.setattr(hook, "bind", lambda *a, **k: pytest.fail("bind called with no listener (3.3)"))
    result, _ = _collect(RecordingTransport(parallel=True), tmp_path / "raw.json")
    assert result.ok


# ---- 3.2: paid acquisition is unchanged ---------------------------------------

@pytest.mark.parametrize("parallel", [False, True], ids=["serial", "parallel"])
def test_paid_calls_call_log_telemetry_and_raw_bytes_equal_reads_off(tmp_path: Path, parallel: bool) -> None:
    hook = hook_module()
    off_transport = RecordingTransport(parallel=parallel)
    off, off_source = _collect(off_transport, tmp_path / "off.json")
    log = EventLog()
    on_transport = RecordingTransport(log, parallel=parallel)
    with hook.listening(RecordingListener(log)):
        on, on_source = _collect(on_transport, tmp_path / "on.json")
    assert len(log.of("offer")) == len(SUBJECTS), "the listener must actually be offered rows"
    if parallel:
        key = lambda call: (call[0], canonical(call[1]))  # noqa: E731
        assert sorted(map(key, on_transport.calls)) == sorted(map(key, off_transport.calls))
        for subject in SUBJECTS:
            per = lambda calls: [key(c) for c in calls if c[1].get("target") == subject]  # noqa: E731
            assert per(on_transport.calls) == per(off_transport.calls)
    else:
        assert on_transport.calls == off_transport.calls
    assert [row.to_dict() for row in on_source.ledger] == [row.to_dict() for row in off_source.ledger]
    assert on.call_log == off.call_log
    assert (tmp_path / "on.json").read_bytes() == (tmp_path / "off.json").read_bytes()


# ---- 3.2: bind/offer never raise into collection --------------------------------

def test_a_failing_offer_is_swallowed_and_marks_the_listener(tmp_path: Path) -> None:
    hook = hook_module()
    off, _ = _collect(RecordingTransport(), tmp_path / "off.json")
    log = EventLog()
    listener = RecordingListener(log, fail_on=lambda j, domain: j == 1)
    with hook.listening(listener):
        on, _ = _collect(RecordingTransport(log), tmp_path / "on.json")
    assert on.ok and on.status is off.status
    assert (tmp_path / "on.json").read_bytes() == (tmp_path / "off.json").read_bytes()
    assert any(offer["j"] == 1 for offer in log.of("offer"))
    marks = [call for call in log.of("listener_call") if "offer_failed" in (call["name"] + repr(call["args"]))]
    assert marks, "an offer failure must mark the session discarded:offer_failed"


def test_a_failing_bind_is_swallowed(tmp_path: Path) -> None:
    hook = hook_module()
    off, _ = _collect(RecordingTransport(), tmp_path / "off.json")

    class BrokenBind(RecordingListener):
        def bind_wave(self, domains, abort_event):  # noqa: ANN001, ANN201
            self.log.add("bind", domains=list(domains))
            raise RuntimeError("synthetic bind failure")

    log = EventLog()
    with hook.listening(BrokenBind(log)):
        on, _ = _collect(RecordingTransport(log), tmp_path / "on.json")
    assert log.of("bind"), "bind must have been attempted"
    assert on.ok and (tmp_path / "on.json").read_bytes() == (tmp_path / "off.json").read_bytes()


def test_a_base_exception_in_offer_propagates(tmp_path: Path) -> None:
    hook = hook_module()

    class Stop(BaseException):
        pass

    class Raising(RecordingListener):
        def offer(self, *args, **kwargs):  # noqa: ANN002, ANN003, ANN201
            super().offer(*args, **kwargs)
            raise Stop()

    log = EventLog()
    with hook.listening(Raising(log)):
        with pytest.raises(Stop):
            _collect(RecordingTransport(log), tmp_path / "raw.json")
    assert log.of("offer")


# ---- pipeline route: reads on equals reads off on the paid side ------------------

def _pipeline(tmp: Path, transport: RecordingTransport, *, reads: bool, **kwargs: Any) -> Any:
    cfg = pipeline_settings(POLICY_ID if reads else None)
    return run_pipeline(
        CLIENT, list(RIVALS), cfg, outdir=tmp, source=live_source(transport),
        run_id="ldr-route", **kwargs,
    )


@pytest.mark.parametrize("parallel", [False, True], ids=["serial", "parallel"])
def test_pipeline_reads_on_keeps_paid_calls_telemetry_and_raw_equal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parallel: bool,
) -> None:
    record = SessionRecord()
    install_spy_session(monkeypatch, record)
    off_t = RecordingTransport(parallel=parallel, spam_only=True)
    off = _pipeline(tmp_path / "off", off_t, reads=False, stop_after="classify")
    on_t = RecordingTransport(record.log, parallel=parallel, spam_only=True)
    on = _pipeline(tmp_path / "on", on_t, reads=True, stop_after="classify")
    assert len(record.constructions) == 1, "reads on: one session for collect+classify"
    assert sorted(o["j"] for o in record.offers()) == [0, 1, 2, 3]
    assert on.status is off.status and on.ran == off.ran
    if parallel:
        key = lambda call: (call[0], canonical(call[1]))  # noqa: E731
        assert sorted(map(key, on_t.calls)) == sorted(map(key, off_t.calls))
    else:
        assert on_t.calls == off_t.calls
    external = lambda result: [  # noqa: E731
        {k: v for k, v in row.items() if k not in {"ts", "elapsed_ms", "run_id"}}
        for row in result.log.records() if row.get("event") == "external_call"
    ]
    assert external(on) == external(off)
    for name in ("raw.json", "classified.json"):
        assert stable_document(tmp_path / "on" / name) == stable_document(tmp_path / "off" / name)
    assert not (tmp_path / "off" / DONOR_READS_NAME).exists()


# ---- 3.2: no Ahrefs ContextVar in a donor-read thread --------------------------

def test_donor_read_threads_see_no_ahrefs_context_and_start_runs_in_the_pipeline_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetch = fetch_module()
    seen: list[dict[str, Any]] = []
    lock = threading.Lock()

    def deadline_reached() -> None:
        raise fetch.DeadlineReached()

    def factory_override(original: dict[str, Any]) -> dict[str, Any]:
        def fetcher_factory(*args: Any, **kwargs: Any) -> Any:
            with lock:
                seen.append({"thread": threading.current_thread().name, "vars": ahrefs_context_vars()})
            return FetcherProbe(deadline_reached)
        return {"fetcher_factory": fetcher_factory}

    record = SessionRecord()
    install_spy_session(monkeypatch, record, overrides=factory_override)
    pipeline_thread = threading.current_thread().name
    result = _pipeline(tmp_path, RecordingTransport(record.log, parallel=True), reads=True,
                       stop_after="classify")
    assert record.start_threads == [pipeline_thread]
    assert record.start_context == [dict.fromkeys(record.start_context[0], None)]
    assert seen, "eligible fixture rows must be dispatched to a fetcher"
    for item in seen:
        assert item["vars"] == dict.fromkeys(item["vars"], None), item
        assert not item["thread"].startswith("ahrefs-subject") and item["thread"] != pipeline_thread
    assert result.status is not ResultStatus.FAILED


# ---- 5.2 / 9 Guard: a guard denial in a donor-read thread fails the run ---------

@pytest.mark.parametrize("error", [NetworkGuardDenied, SocketBlockedError], ids=["guard", "socket-block"])
def test_a_guard_denial_in_a_donor_read_thread_fails_the_run_and_is_never_a_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[BaseException],
) -> None:
    def deny() -> None:
        raise error() if error is SocketBlockedError else error("Offline test guard blocked socket.connect")

    record = SessionRecord()
    install_spy_session(
        monkeypatch, record,
        overrides=lambda original: {"fetcher_factory": lambda *a, **k: FetcherProbe(deny)},
    )
    try:
        result = _pipeline(tmp_path, RecordingTransport(record.log, parallel=True), reads=True,
                           stop_after="classify")
    except (NetworkGuardDenied, SocketBlockedError):
        result = None  # the denial propagated: the run failed loudly
    assert record.offers(), "rows must have been offered"
    assert result is None or result.status is ResultStatus.FAILED
    assert not (tmp_path / "classified.json").exists()
    path = tmp_path / DONOR_READS_NAME
    if path.exists():
        text = path.read_text(encoding="utf-8")
        assert "Guard" not in text and "guard" not in text and "Network access" not in text


# ---- 2.5 / 3.3: importing the pipeline never loads the page fetcher's network stack ----------

_IMPORT_PROBE = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
from tests.offline_ahrefs import block_sockets
with block_sockets():
    import linkscope.pipeline.runner, linkscope.pipeline._execution, linkscope.pipeline._admission
    import linkscope.pipeline.donor_read_hook, linkscope.pipeline.donor_reads_record
    import linkscope.collect.engine, linkscope.modules.collect, linkscope.launch.runtime
forbidden = ("ssl", "http.client", "linkscope.pagereads.fetch", "linkscope.pipeline.donor_reads",
             "linkscope.pipeline.donor_read_plan", "html5lib")
print(json.dumps(sorted(name for name in forbidden if name in sys.modules)))
"""


def test_importing_pipeline_collection_and_launch_loads_no_page_fetch_stack() -> None:
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    completed = subprocess.run(
        [sys.executable, "-B", "-c", _IMPORT_PROBE, str(root)], cwd=root,
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    assert json.loads(completed.stdout.strip().splitlines()[-1]) == []


# ---- 6.4 (ruling E): reads-on refusals load no fetcher network stack ---------------------------

_REFUSAL_PROBE = r"""
import io, json, sys
from contextlib import redirect_stderr, redirect_stdout
sys.path.insert(0, sys.argv[1])
outdir, case = sys.argv[2], sys.argv[3]
from tests.offline_ahrefs import block_sockets
report = {}
with block_sockets():
    from linkscope.pipeline.manifest import settings_descriptor
    from linkscope.pipeline.runner import run_pipeline
    from linkscope.pipeline.settings import parse_pipeline_settings

    def cfg():
        value = parse_pipeline_settings({"geo": "tier1", "vertical": "standard"})
        value.donor_reads = "donor-read-v1"
        return value

    if case == "fixture":
      try:
        result = run_pipeline("client.example", ["rival-a.example", "rival-b.example", "rival-c.example"],
                              cfg(), outdir=outdir + "/fixture", source="fixture")
        report["fixture"] = {"status": result.status.value, "error": result.error}
      except BaseException as exc:
        report["fixture"] = {"raised": type(exc).__name__, "message": str(exc)[:300]}
      report["after_fixture"] = sorted(n for n in ("ssl", "http.client", "linkscope.pagereads.fetch") if n in sys.modules)
    if case == "cli":
      from linkscope.pipeline.__main__ import main
      argv = ["--domain=client.example", "--competitors=rival-a.example,rival-b.example,rival-c.example",
              "--outdir=" + outdir + "/cli", "--geo=west", "--vertical=white", "--source=ahrefs",
              "--country-code=US", "--backlink-sample-limit=100", "--top-pages-limit=25",
              "--organic-keywords-limit=25", "--donor-reads=donor-read-v1",
              "--donor-reads-policy-sha256=" + "0" * 64]
      out, err = io.StringIO(), io.StringIO()
      try:
          with redirect_stdout(out), redirect_stderr(err):
              code = main(argv)
          report["cli"] = {"code": code, "text": (out.getvalue() + err.getvalue())[-600:]}
      except SystemExit as exc:
          report["cli"] = {"code": exc.code, "text": (out.getvalue() + err.getvalue())[-600:]}
      except BaseException as exc:
          report["cli"] = {"raised": type(exc).__name__, "message": str(exc)[:300]}
      report["after_cli"] = sorted(n for n in ("ssl", "http.client", "linkscope.pagereads.fetch") if n in sys.modules)
    if case == "descriptor":
      try:
        report["descriptor"] = settings_descriptor(cfg()).get("donor_reads")
      except BaseException as exc:
        report["descriptor"] = {"raised": type(exc).__name__}
      report["after_descriptor"] = sorted(
          n for n in ("ssl", "http.client", "linkscope.pagereads.fetch") if n in sys.modules)
print(json.dumps(report, default=str))
"""


def _refusal_probe(tmp_path: Path, case: str) -> dict[str, Any]:
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    completed = subprocess.run(
        [sys.executable, "-B", "-c", _REFUSAL_PROBE, str(root), str(tmp_path), case], cwd=root,
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_a_refused_reads_on_fixture_run_loads_no_fetch_stack(tmp_path: Path) -> None:
    report = _refusal_probe(tmp_path, "fixture")
    assert report["fixture"].get("status") == "FAILED", report["fixture"]
    assert report["fixture"]["error"] and "ssl" not in report["fixture"]["error"]
    assert report["after_fixture"] == []


def test_a_cli_policy_sha_mismatch_is_refused_without_the_fetch_stack(tmp_path: Path) -> None:
    report = _refusal_probe(tmp_path, "cli")
    assert "raised" not in report["cli"], report["cli"]
    assert report["cli"]["code"] not in (0, None)
    assert "ImportError" not in report["cli"]["text"] and "TypeError" not in report["cli"]["text"]
    assert "unrecognized arguments" not in report["cli"]["text"], "the flags must be known to the parser"
    assert not (tmp_path / "cli" / "raw.json").exists()
    assert report["after_cli"] == []


def test_the_reads_on_descriptor_loads_no_fetch_stack(tmp_path: Path) -> None:
    report = _refusal_probe(tmp_path, "descriptor")
    assert isinstance(report["descriptor"], dict) and report["descriptor"].get("policy_id") == POLICY_ID, report
    assert report["after_descriptor"] == []
