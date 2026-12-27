# -*- coding: utf-8 -*-
"""Falsifier for contract LIVE-DONOR-READS-20261004 section 12.1 (Q1, root seq 394): every parse a session causes runs
in a child owned by that session's ParserOwner, on the pipeline's actual path too. Written before the fix.

The session is built by the runner's own factory (linkscope.pipeline.runner._new_donor_session, so the production reader
and executor are the real ones; only the page fetcher is replaced, by the fake book, so no socket is opened). The
parser child is the real isolated worker process, except where a test stalls it on purpose: subprocess.Popen is
recorded, and for the cancel test its command is replaced by a sleeper so a parse is certainly in flight when the
session is cancelled. Every wait is bounded.

Assumptions beyond the contract's names (listed in the falsifier's report):
- the runner's page fetcher is the module-level linkscope.pipeline.runner._donor_fetcher, looked up when the session is
  built (monkeypatchable, as the session class is);
- a child the session owns is signalled with SIGKILL by cancel() and reaped by the thread that started it;
- an injected reader that declares a `parsers` keyword (or **kwargs) gets the session's linkscope.pagereads.dom_reading
  ParserOwner there; one that declares neither is called as in 5.4, without it.
"""

from __future__ import annotations

import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest

from linkscope.pagereads import dom_reading
from linkscope.pipeline import runner as runner_module
from linkscope.pipeline.deadline import RunDeadline
from tests import donor_read_session_fakes as fakes
from tests.donor_read_fakes import POLICY_ID, pipeline_settings
from tests.donor_read_session_fakes import (
    Book,
    FakeClock,
    call_with_timeout,
    comment,
    eligible_donors,
    field,
    html,
    new_session,
    offer,
    rows,
    snapshot,
    start_and_bind,
)

CLIENT = "client.example"
SLEEPER = [sys.executable, "-c", "import time; time.sleep(60)"]
WAIT = 15.0


class Launches:
    """Every subprocess.Popen made while installed; stall=True makes each child a sleeper that only a kill ends."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, stall: bool) -> None:
        self.procs: list[subprocess.Popen[bytes]] = []
        real, launches = subprocess.Popen, self

        class RecordingPopen(real):  # type: ignore[misc, valid-type]
            def __init__(self, args: Any, *rest: Any, **kwargs: Any) -> None:
                super().__init__(SLEEPER if stall else args, *rest, **kwargs)
                launches.procs.append(self)

        monkeypatch.setattr(subprocess, "Popen", RecordingPopen)

    def wait_for(self, count: int) -> None:
        end = time.monotonic() + WAIT
        while len(self.procs) < count:
            if time.monotonic() > end:
                pytest.fail(f"only {len(self.procs)} of {count} parser children were started")
            time.sleep(0.02)

    def kill_all(self) -> None:
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()


def _production_session(monkeypatch: pytest.MonkeyPatch, book: Book) -> Any:
    """The session exactly as run_pipeline builds it, with only the page fetcher replaced."""
    monkeypatch.setattr(runner_module, "_donor_fetcher", book.fetcher_factory)
    deadline = RunDeadline(duration=300.0)
    return runner_module._new_donor_session(deadline=deadline, cfg=pipeline_settings(POLICY_ID), subjects=[CLIENT])


def _offer_one(session: Any, donors: list[dict[str, Any]]) -> None:
    session.start()
    offer_one = session.bind_wave([CLIENT], threading.Event())
    assert offer_one is not None
    offer_one(0, CLIENT, snapshot(donors))


def test_a_cancel_kills_and_reaps_the_parse_of_the_production_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    launches = Launches(monkeypatch, stall=True)
    book = Book(FakeClock(1000.0), threads=1)
    donors = eligible_donors("owned", 1)
    book.pages[donors[0]["url_from"]] = fakes.Page(body=html(comment("https://client.example/services")))
    session = _production_session(monkeypatch, book)
    try:
        _offer_one(session, donors)
        launches.wait_for(1)
        proc = launches.procs[0]
        assert proc.poll() is None, "the stalled parser child ended on its own"
        session.cancel("test")
        end = time.monotonic() + 4.0
        while proc.poll() is None and time.monotonic() < end:
            time.sleep(0.02)
        survived = proc.poll() is None
    finally:
        launches.kill_all()
        call_with_timeout(session.close, "close()", timeout=40.0)
    assert not survived, "the parser child survived cancel(): the production parse is not owned by the session"
    assert proc.returncode == -signal.SIGKILL, proc.returncode
    assert session.accounting()["abandoned_threads"] == 0
    assert [p for p in launches.procs if p.poll() is None] == []


def test_the_production_reader_forwards_the_owner_to_the_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reader the pipeline uses accepts `parsers`: a closed owner starts no child at all (control; the wiring
    that must hand it the session's owner is the test above)."""
    launches = Launches(monkeypatch, stall=False)
    owner = dom_reading.ParserOwner()
    owner.close()
    reading = runner_module._donor_reader(
        html(comment("https://client.example/services")), "https://donor.example/p",
        ["https://client.example/services"], subject=CLIENT, final_url="https://donor.example/p",
        transport_encoding=None, left=lambda: 30.0, parsers=owner)
    assert launches.procs == []
    assert field(reading, "outcome") == "unavailable:cancelled", field(reading, "outcome")


# ---- the session hands its owner to a reader that takes it; a reader that cannot take it still works --------------


def _run_with_reader(reader: Callable[..., Any]) -> tuple[Any, Any]:
    book = Book(FakeClock(1000.0), threads=1)
    donors = eligible_donors("reader", 1)
    book.pages[donors[0]["url_from"]] = fakes.Page(body=html(comment("https://client.example/services")))
    book.reader = reader  # type: ignore[method-assign]  # the session's `reader` (5.1)
    run = new_session(book, [CLIENT], reserve_s=30.0)
    start_and_bind(run)
    offer(run, 0, donors)
    try:
        result = call_with_timeout(run.session.join, "join()", timeout=60.0)
    finally:
        call_with_timeout(run.session.close, "close()", timeout=40.0)
    return result, run


def test_an_injected_reader_with_a_parsers_keyword_gets_the_sessions_owner() -> None:
    seen: list[Any] = []

    def reader(body: bytes, url_from: str, targets: Any, *, subject: str, final_url: Any,
               transport_encoding: Any, left: Callable[[], float], parsers: Any = None) -> Any:
        seen.append(parsers)
        return dom_reading.read_whole_document(body, url_from, targets, subject=subject, final_url=final_url,
                                               transport_encoding=transport_encoding, left=left, parsers=parsers)

    result, _run = _run_with_reader(reader)
    assert len(seen) == 1 and isinstance(seen[0], dom_reading.ParserOwner), seen
    assert field(rows(result)[0], "outcome") == "read_whole"


def test_an_injected_reader_with_var_keywords_gets_the_sessions_owner() -> None:
    seen: list[dict[str, Any]] = []

    def reader(body: bytes, url_from: str, targets: Any, **kwargs: Any) -> Any:
        seen.append(dict(kwargs))
        return dom_reading.read_whole_document(body, url_from, targets, **kwargs)

    result, _run = _run_with_reader(reader)
    assert len(seen) == 1 and isinstance(seen[0].get("parsers"), dom_reading.ParserOwner), seen
    assert field(rows(result)[0], "outcome") == "read_whole"


def test_an_injected_reader_without_parsers_or_var_keywords_keeps_the_5_4_call() -> None:
    """Control (compatibility): this reader would raise TypeError on an unexpected `parsers` keyword."""
    calls: list[str] = []

    def reader(body: bytes, url_from: str, targets: Any, *, subject: str, final_url: Any,
               transport_encoding: Any, left: Callable[[], float]) -> Any:
        calls.append(subject)
        return dom_reading.read_whole_document(body, url_from, targets, subject=subject, final_url=final_url,
                                               transport_encoding=transport_encoding, left=left)

    result, run = _run_with_reader(reader)
    assert calls == [CLIENT]
    assert field(rows(result)[0], "outcome") == "read_whole", rows(result)
    assert run.session.accounting()["reason"] is None  # not discarded as read_error:TypeError
