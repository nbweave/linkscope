# -*- coding: utf-8 -*-
"""Falsifier for contract LIVE-DONOR-READS-20261004, sections 11.2-11.3 end to end: DonorReadSession with a REAL
Fetcher against a loopback HTTP server and the REAL isolated parser. Written from the contract before the fix.

Every host is a .test name the injected resolver maps to 127.0.0.1, and the address policy admits loopback only, so
nothing can leave the machine. The run deadline is on a fake clock the test moves; the fetcher's own timeouts are
real. Like tests/fleet/test_content_fetch.py, these tests need a loopback server and are skipped under the
gate's offline guard; run them without it:
  uv run --frozen --offline --group content-evidence python -m pytest -q tests/fleet/test_donor_read_boundaries_loopback.py

Assumptions beyond the contract's names (listed in the falsifier's report):
- fetcher_factory(limits, should_stop=..., deadline_remaining=...) may return a real Fetcher built with the test's
  resolver and address policy; the per-host interval is set to 0 here so robots and page are not 5 s apart (every
  other limit is the policy's).
- The executor threads of default_executor_factory are named "donor-read..." (today's prefix); the test uses its
  own one-thread executor named "donor-read-test" so the pick order is deterministic.
- accounting() carries "abandoned_threads" (0 when every thread ended within close()'s bound).
"""

from __future__ import annotations

import dataclasses
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from linkscope.pagereads.fetch import Fetcher
from tests.donor_read_session_fakes import FakeClock, call_with_timeout, donor, dr, field, plan, snapshot


def _loopback_blocked() -> bool:
    """True under the gate's offline guard (tools/offline_tests.py), which blocks every bind."""
    probe = socket.socket()
    try:
        probe.bind(("127.0.0.1", 0))
    except (RuntimeError, OSError):
        return True
    finally:
        probe.close()
    return False


pytestmark = pytest.mark.skipif(_loopback_blocked(), reason="loopback fixture server; blocked by the offline guard")

C0 = 1000.0
CLIENT = "client.example"
TARGET = "https://client.example/services"
PAGE_HTML = (f"<!DOCTYPE html><html><head><meta charset=utf-8><title>t</title></head><body>"
             f"<div class='comment'><p>see <a href='{TARGET}'>them</a></p></div></body></html>").encode()
RESOLVE = {"stall.test": ["127.0.0.1"], "next.test": ["127.0.0.1"], "healthy.test": ["127.0.0.1"]}
GRACE_S = 2.0
LATE = "unavailable:donor_window_late"


class _Server:
    """Routes by Host and path; records each request with its real arrival time. A "trickle" route declares its
    full Content-Length and then sends one byte every `trickle` seconds until done or the server closes."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], dict[str, Any]] = {}
        self.seen: list[tuple[float, str, str]] = []
        self.trickled: dict[str, int] = {}
        self.stop = threading.Event()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802
                host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
                owner.seen.append((time.monotonic(), host, self.path))
                spec = owner.routes.get((host, self.path), {"status": 404, "body": b"missing"})
                body = spec.get("body", b"")
                self.send_response(spec.get("status", 200))
                for name, value in spec.get("headers", {}).items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if "trickle" not in spec:
                    self.wfile.write(body)
                    return
                for byte in body:
                    if owner.stop.is_set():
                        return
                    try:
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                    except OSError:
                        return
                    owner.trickled[self.path] = owner.trickled.get(self.path, 0) + 1
                    owner.stop.wait(spec["trickle"])

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def url(self, host: str, path: str) -> str:
        return f"http://{host}:{self.port}{path}"

    def route(self, host: str, path: str, **spec: Any) -> None:
        self.routes[(host, path)] = spec

    def page(self, host: str, path: str = "/post", **spec: Any) -> str:
        self.route(host, "/robots.txt", status=404)
        self.route(host, path, **{"headers": {"Content-Type": "text/html; charset=utf-8"}, "body": PAGE_HTML, **spec})
        return self.url(host, path)

    def close(self) -> None:
        self.stop.set()
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server() -> Any:
    srv = _Server()
    yield srv
    srv.close()


def _factory(limits: Any, *, should_stop: Any = None, deadline_remaining: Any = None) -> Fetcher:
    return Fetcher(dataclasses.replace(limits, per_host_interval_s=0.0), resolver=lambda host, _port: RESOLVE[host],
                   address_allowed=lambda address: address.is_loopback, should_stop=should_stop,
                   deadline_remaining=deadline_remaining)


def _session(clock: FakeClock) -> tuple[Any, Any]:
    from linkscope.pipeline.deadline import RunDeadline

    deadline = RunDeadline(duration=300.0, clock=clock)
    session = dr().DonorReadSession(
        plan().POLICY, deadline=deadline, reserve_s=30.0, approved_subjects=[CLIENT], fetcher_factory=_factory,
        reader=None, executor_factory=lambda _n: ThreadPoolExecutor(1, thread_name_prefix="donor-read-test"),
        clock=clock)
    return session, deadline


def _worker_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.startswith("donor-read-test") and t.is_alive()]


def test_a_stalled_body_ends_at_stop_at_as_donor_window_late(server: _Server) -> None:
    stalled = server.page("stall.test", trickle=0.25, body=PAGE_HTML * 40)
    later = server.page("next.test")
    rows = [donor("stall.test", url=stalled, url_to=TARGET), donor("next.test", url=later, url_to=TARGET)]
    clock = FakeClock(C0)
    session, _deadline = _session(clock)
    session.start()
    bound = session.bind_wave([CLIENT], threading.Event())
    assert bound is not None
    bound(0, CLIENT, snapshot(rows))
    ends = time.monotonic() + 10.0
    while not server.trickled and time.monotonic() < ends:  # a page body is now trickling
        time.sleep(0.02)
    assert server.trickled, "no page body started"
    box: dict[str, Any] = {}
    joining = threading.Thread(target=lambda: box.setdefault("result", session.join()), daemon=True)
    joining.start()
    try:
        clock.set(C0 + 90.0)  # stop_at = S + 90 (S = C0; deadline_at - R = C0 + 270)
        stopped = time.monotonic()
        joining.join(GRACE_S)
        returned = not joining.is_alive()
    finally:
        if joining.is_alive():
            clock.set(C0 + 200.0)
            joining.join(30.0)
    assert returned, f"join() still waiting {GRACE_S} s after stop_at while a body was stalled"
    result = box["result"]
    outcome = {field(r, "donor_domain"): field(r, "outcome") for r in field(result, "rows")}
    # 11.4: the fetcher cut by the window (global time left) is donor_window; 11.3: a row still unfinished when
    # join() closes the window is donor_window_late. Which one wins here is a race; both are correct, nothing else.
    assert outcome["stall.test"] in {"unavailable:donor_window", LATE}, outcome
    assert field(result, "status") == "complete", field(result, "status")
    closing = threading.Thread(target=session.close, daemon=True)
    closing.start()
    closing.join(35.0)
    assert not closing.is_alive(), "close() did not return within CLOSE_WAIT_S"
    ends = time.monotonic() + 5.0
    while _worker_threads() and time.monotonic() < ends:
        time.sleep(0.05)
    assert _worker_threads() == [], "the stalled read's thread is still running after close()"
    assert session.accounting().get("abandoned_threads", 0) == 0, session.accounting()
    assert [s for s in server.seen if s[0] > stopped] == [], "a request reached the server after stop_at"


def test_a_healthy_page_is_read_whole_by_the_real_fetcher_and_parser(server: _Server) -> None:
    healthy = server.page("healthy.test")
    clock = FakeClock(C0)
    session, _deadline = _session(clock)
    session.start()
    bound = session.bind_wave([CLIENT], threading.Event())
    assert bound is not None
    bound(0, CLIENT, snapshot([donor("healthy.test", url=healthy, url_to=TARGET)]))
    result = call_with_timeout(session.join, "join()", timeout=30.0)
    call_with_timeout(session.close, "close()", timeout=40.0)
    assert [field(r, "outcome") for r in field(result, "rows")] == ["read_whole"], field(result, "rows")
    assert field(result, "status") == "complete"


# ---- a deterministic late row: a stalled REAL isolated parser still running at stop_at ------------------------------

EVIDENCE = (Path(__file__).resolve().parents[2] / "linkscope" / "pagereads" / "evidence.py").resolve()
# ~180 KB that html5lib's formatting-element reconstruction needs > 10 s for: the parse cannot end by itself before
# the test reaches stop_at, and nothing on the parser's path observes the session's stop.
SLOW_DOC = (b"<!DOCTYPE html><html><head><meta charset=utf-8></head><body>"
            + "".join("<b class=a{0}><i class=b{0}><u class=c{0}>t".format(i) for i in range(4000)).encode()
            + b"</body></html>")


def _parser_children() -> set[int]:
    me, found = os.getpid(), set()
    prefix = [os.fsencode(sys.executable), b"-I", os.fsencode(str(EVIDENCE)), b"--worker"]
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = (entry / "stat").read_text(encoding="ascii", errors="replace").rsplit(")", 1)[1].split()
            argv = (entry / "cmdline").read_bytes().split(b"\0")
            if int(fields[1]) == me and fields[0] != "Z" and argv[:len(prefix)] == prefix:
                found.add(int(entry.name))
        except (OSError, ValueError, IndexError):
            continue
    return found


@pytest.fixture
def popens(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    made: list[Any] = []
    real = subprocess.Popen

    class Recorded(real):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            made.append(self)

    monkeypatch.setattr(subprocess, "Popen", Recorded)
    return made


def test_a_parse_still_running_at_stop_at_is_exactly_donor_window_late(server: _Server, popens: list[Any]) -> None:
    from linkscope.pipeline.donor_reads_record import admitted_page_evidence

    slow = server.page("healthy.test", body=SLOW_DOC)
    row = donor("healthy.test", url=slow, url_to=TARGET)
    clock = FakeClock(C0)
    session, _deadline = _session(clock)
    known = _parser_children()
    session.start()
    bound = session.bind_wave([CLIENT], threading.Event())
    assert bound is not None
    bound(0, CLIENT, snapshot([row]))
    ends, child = time.monotonic() + 15.0, None
    while child is None and time.monotonic() < ends:
        child = next(iter(_parser_children() - known), None)
        time.sleep(0.02)
    assert child is not None, "the page was never handed to the parser"
    box: dict[str, Any] = {}
    joining = threading.Thread(target=lambda: box.setdefault("result", session.join()), daemon=True)
    joining.start()
    try:
        clock.set(C0 + 90.0)  # stop_at; the parse has at least ~9 s of its own 10 s limit left
        joining.join(GRACE_S)
        returned = not joining.is_alive()
        gone_by = time.monotonic() + GRACE_S
        while child in _parser_children() and time.monotonic() < gone_by:
            time.sleep(0.02)
        killed = child not in _parser_children()
    finally:
        if joining.is_alive():
            clock.set(C0 + 200.0)
            joining.join(30.0)
        call_with_timeout(session.close, "close()", timeout=40.0)
        if child in _parser_children():
            os.kill(child, 9)  # test cleanup of a child the code left running
    assert returned, f"join() still waiting {GRACE_S} s after stop_at while the parse ran"
    assert killed, "the session's own parser was still running after stop_at"
    owned = [p for p in popens if p.pid == child]
    assert owned and owned[0].returncode is not None, "the session's parser was not reaped"
    try:
        os.waitpid(child, os.WNOHANG)
        reaped = False
    except ChildProcessError:
        reaped = True
    assert reaped, "the session's parser was left a zombie"
    result = box["result"]
    assert field(result, "status") == "complete", field(result, "status")
    assert [field(r, "outcome") for r in field(result, "rows")] == [LATE], field(result, "rows")
    raw = {"client": {"domain": CLIENT, "donors": [row]}, "competitors": []}
    assert admitted_page_evidence(result, raw)[0] == {}
