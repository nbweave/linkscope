# -*- coding: utf-8 -*-
"""Offline tests for tools.content_fetch against local fixture servers only.

Every host is a .test name that an injected resolver maps to 127.0.0.1, or to
a private address that the policy refuses. The address policy used here admits
loopback only, so no test can reach a real network. The default policy is
tested separately and refuses loopback before any connection.
"""

from __future__ import annotations

import dataclasses
import gzip
import json
import os
import shutil
import socket
import ssl
import subprocess
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import tools.content_fetch as cf
from tools.content_fetch import FetchLimits, Fetcher, run_pilot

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


# These tests need a loopback server. The gate's offline guard forbids any socket, so there
# they are skipped with this reason; run them without the guard:
#   .venv/bin/python -m pytest -q tests/fleet/test_content_fetch.py
pytestmark = pytest.mark.skipif(_loopback_blocked(), reason="loopback fixture server; blocked by the offline guard")


TARGET = "https://client.example/services"
PAGE_HTML = (f"<html><head><title>t</title></head><body><div class='comment'>"
             f"<a href='{TARGET}'>c</a></div></body></html>").encode()


class _Server:
    """A fixture server routing by Host header and path; records every request it receives."""

    def __init__(self, tls: ssl.SSLContext | None = None) -> None:
        self.routes: dict[tuple[str, str], dict[str, Any]] = {}
        self.seen: list[dict[str, Any]] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802
                host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
                owner.seen.append({"host": host, "path": self.path, "cookie": self.headers.get("Cookie"),
                                   "authorization": self.headers.get("Authorization"),
                                   "ua": self.headers.get("User-Agent"), "method": self.command,
                                   "accept": self.headers.get("Accept")})
                spec = owner.routes.get((host, self.path), {"status": 404, "body": b"missing"})
                if spec.get("stall"):
                    time.sleep(spec["stall"])
                self.send_response(spec.get("status", 200))
                for name, value in spec.get("headers", {}).items():
                    for one in value if isinstance(value, list) else [value]:  # a list repeats the header
                        self.send_header(name, one)
                body = spec.get("body", b"")
                if "trickle" not in spec:
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if "trickle" in spec:
                    for byte in body:
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                        time.sleep(spec["trickle"])
                elif self.command != "HEAD":
                    self.wfile.write(body)

            do_HEAD = do_GET  # noqa: N815

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        if tls is not None:
            self.httpd.socket = tls.wrap_socket(self.httpd.socket, server_side=True)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def url(self, host: str, path: str, scheme: str = "http") -> str:
        return f"{scheme}://{host}:{self.port}{path}"

    def route(self, host: str, path: str, **spec: Any) -> None:
        self.routes[(host, path)] = spec

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server() -> Any:
    srv = _Server()
    yield srv
    srv.close()


RESOLVE = {"donor.test": ["127.0.0.1"], "other.test": ["127.0.0.1"], "second.test": ["127.0.0.1"],
           "www.donor.test": ["127.0.0.1"], "a.test": ["127.0.0.1"], "b.test": ["127.0.0.1"],
           "shared.test": ["127.0.0.1"], **{f"o{n}.test": ["127.0.0.1"] for n in range(8)},
           "private.test": ["10.0.0.7"], "mixed.test": ["127.0.0.1", "10.0.0.8"]}


def _fetcher(**overrides: Any) -> Fetcher:
    limits = overrides.pop("limits", FetchLimits(max_requests=50, per_host_interval_s=0.0, total_s=5.0,
                                                 read_gap_s=2.0, connect_timeout_s=2.0))
    return Fetcher(limits, resolver=lambda host, _port: RESOLVE[host],
                   address_allowed=lambda address: address.is_loopback, **overrides)


def _page_route(srv: _Server, host: str = "donor.test", path: str = "/post", **spec: Any) -> str:
    srv.route(host, "/robots.txt", status=404)
    srv.route(host, path, headers={"Content-Type": "text/html; charset=utf-8"}, body=PAGE_HTML, **spec)
    return srv.url(host, path)


# ---- ordinary fetch -----------------------------------------------------------

def test_a_page_is_fetched_after_its_robots_and_counted_exactly(server: _Server) -> None:
    fetcher = _fetcher()
    result = fetcher.fetch_page(_page_route(server))
    assert result["outcome"] == "fetched" and result["body"] == PAGE_HTML
    assert [r["kind"] for r in fetcher.requests] == ["robots", "page"]
    assert fetcher.budget.used == len(server.seen) == 2


def test_robots_is_read_once_per_origin(server: _Server) -> None:
    url = _page_route(server)
    server.route("donor.test", "/second", headers={"Content-Type": "text/html"}, body=PAGE_HTML)
    fetcher = _fetcher()
    fetcher.fetch_page(url)
    fetcher.fetch_page(server.url("donor.test", "/second"))
    assert [s["path"] for s in server.seen] == ["/robots.txt", "/post", "/second"]


def test_requests_carry_no_cookie_or_credentials_and_a_fixed_agent(server: _Server) -> None:
    server.route("donor.test", "/robots.txt", status=404, headers={"Set-Cookie": "sid=s3cr3t"})
    server.route("donor.test", "/post", headers={"Content-Type": "text/html", "Set-Cookie": "sid=2"},
                 body=PAGE_HTML)
    _fetcher().fetch_page(server.url("donor.test", "/post"))
    assert all(s["cookie"] is None and s["authorization"] is None for s in server.seen)
    assert {s["ua"] for s in server.seen} == {cf.USER_AGENT}


# ---- robots.txt ----------------------------------------------------------------

def test_a_robots_disallow_means_no_page_request(server: _Server) -> None:
    server.route("donor.test", "/robots.txt", headers={"Content-Type": "text/plain"},
                 body=b"User-agent: *\nDisallow: /post\n")
    server.route("donor.test", "/post", body=PAGE_HTML)
    result = _fetcher().fetch_page(server.url("donor.test", "/post"))
    assert result["outcome"] == "robots_disallowed" and [s["path"] for s in server.seen] == ["/robots.txt"]


def test_a_robots_rule_for_this_agent_applies(server: _Server) -> None:
    server.route("donor.test", "/robots.txt", body=b"User-agent: LinkScopeFetcher\nDisallow: /\n")
    server.route("donor.test", "/post", body=PAGE_HTML)
    assert _fetcher().fetch_page(server.url("donor.test", "/post"))["outcome"] == "robots_disallowed"


@pytest.mark.parametrize(("status", "outcome"), [(404, "fetched"), (410, "fetched"), (401, "blocked"),
                                                 (403, "blocked"), (429, "blocked"), (500, "robots_unreachable"),
                                                 (503, "robots_unreachable")])
def test_robots_status_rules_follow_rfc_9309(server: _Server, status: int, outcome: str) -> None:
    server.route("donor.test", "/robots.txt", status=status)
    server.route("donor.test", "/post", headers={"Content-Type": "text/html"}, body=PAGE_HTML)
    assert _fetcher().fetch_page(server.url("donor.test", "/post"))["outcome"] == outcome
    if outcome != "fetched":
        assert [s["path"] for s in server.seen] == ["/robots.txt"]  # no page request after it


def _robots_chain(server: _Server, hosts: list[tuple[str, str]], rules: bytes | None = b"User-agent: *\n") -> None:
    """donor.test/robots.txt redirects through (host, path) hops; the last one answers with rules."""
    first = ("donor.test", "/robots.txt")
    for (host, path), (next_host, next_path) in zip([first, *hosts], hosts):
        server.route(host, path, status=301, headers={"Location": server.url(next_host, next_path)})
    if rules is not None:
        server.route(*hosts[-1], body=rules)


def test_robots_redirects_are_followed_across_hosts_and_apply_to_the_initial_origin(server: _Server) -> None:
    _robots_chain(server, [("other.test", "/robots.txt"), ("second.test", "/rules.txt")],
                  b"User-agent: *\nDisallow: /private\n")
    server.route("donor.test", "/post", headers={"Content-Type": "text/html"}, body=PAGE_HTML)
    fetcher = _fetcher()
    assert fetcher.fetch_page(server.url("donor.test", "/private"))["outcome"] == "robots_disallowed"
    assert fetcher.fetch_page(server.url("donor.test", "/post"))["outcome"] == "fetched"
    assert [(s["host"], s["path"]) for s in server.seen] == [
        ("donor.test", "/robots.txt"), ("other.test", "/robots.txt"), ("second.test", "/rules.txt"),
        ("donor.test", "/post")]  # the rules were read once, for donor.test, and never for the page's hosts
    assert fetcher.budget.used == 4


def test_five_robots_redirects_are_followed_and_a_sixth_is_unreachable(server: _Server) -> None:
    hops = [("donor.test", f"/r{i}.txt") for i in range(1, 6)]
    _robots_chain(server, hops)
    server.route("donor.test", "/post", headers={"Content-Type": "text/html"}, body=PAGE_HTML)
    assert _fetcher().fetch_page(server.url("donor.test", "/post"))["outcome"] == "fetched"
    server.seen.clear()
    server.route("donor.test", "/r5.txt", status=301, headers={"Location": server.url("donor.test", "/r6.txt")})
    server.route("donor.test", "/r6.txt", body=b"User-agent: *\n")
    assert _fetcher().fetch_page(server.url("donor.test", "/post"))["outcome"] == "robots_unreachable"
    assert len(server.seen) == 6 and all(s["path"] != "/post" for s in server.seen)


def test_a_robots_redirect_loop_is_unreachable(server: _Server) -> None:
    _robots_chain(server, [("other.test", "/robots.txt")], rules=None)
    server.route("other.test", "/robots.txt", status=302, headers={"Location": server.url("donor.test", "/robots.txt")})
    assert _fetcher().fetch_page(server.url("donor.test", "/post"))["outcome"] == "robots_unreachable"
    assert [(s["host"], s["path"]) for s in server.seen] == [("donor.test", "/robots.txt"), ("other.test", "/robots.txt")]


def test_a_robots_redirect_to_a_refused_address_or_an_unsafe_url_sends_no_page(server: _Server) -> None:
    _robots_chain(server, [("private.test", "/robots.txt")], rules=None)
    assert _fetcher().fetch_page(server.url("donor.test", "/post"))["outcome"] == "address_refused"
    assert [s["host"] for s in server.seen] == ["donor.test"]  # the private hop was never connected
    server.seen.clear()
    server.route("donor.test", "/robots.txt", status=301,
                 headers={"Location": f"http://user:pw@other.test:{server.port}/robots.txt"})
    # a location the URL rule refuses is named for what it is (fetch version 4), and still sends no page
    assert _fetcher().fetch_page(server.url("donor.test", "/post"))["outcome"] == "robots_redirect_unfollowable"
    assert [s["host"] for s in server.seen] == ["donor.test"]


def test_a_blocking_status_after_a_robots_redirect_blocks_the_initial_host(server: _Server) -> None:
    _robots_chain(server, [("other.test", "/robots.txt")], rules=None)
    server.route("other.test", "/robots.txt", status=403)
    fetcher = _fetcher()
    assert fetcher.fetch_page(server.url("donor.test", "/a"))["outcome"] == "blocked"
    assert fetcher.fetch_page(server.url("donor.test", "/b"))["outcome"] == "host_blocked"
    assert len(server.seen) == 2



def test_a_robots_hop_to_a_blocked_host_is_not_sent(server: _Server) -> None:
    server.route("other.test", "/robots.txt", status=404)
    server.route("other.test", "/a", status=429)
    fetcher = _fetcher()
    assert fetcher.fetch_page(server.url("other.test", "/a"))["outcome"] == "blocked"
    _robots_chain(server, [("other.test", "/rules.txt")])
    server.seen.clear()
    assert fetcher.fetch_page(server.url("donor.test", "/post"))["outcome"] == "robots_unreachable"
    assert [s["host"] for s in server.seen] == ["donor.test"]  # nothing further went to the blocked host


def test_a_robots_chain_leaves_the_hop_hosts_own_robots_unread(server: _Server) -> None:
    _robots_chain(server, [("other.test", "/donor-rules.txt")], b"User-agent: *\nDisallow: /\n")
    server.route("other.test", "/robots.txt", body=b"User-agent: *\n")
    server.route("other.test", "/post", headers={"Content-Type": "text/html"}, body=PAGE_HTML)
    fetcher = _fetcher()
    assert fetcher.fetch_page(server.url("donor.test", "/post"))["outcome"] == "robots_disallowed"
    server.seen.clear()
    assert fetcher.fetch_page(server.url("other.test", "/post"))["outcome"] == "fetched"
    assert [s["path"] for s in server.seen] == ["/robots.txt", "/post"]  # its own rules, read afresh


@pytest.mark.skipif(shutil.which("openssl") is None, reason="needs the openssl command to make a test certificate")
def test_a_downgrade_after_an_https_hop_is_unfollowable(server: _Server, tmp_path: Path) -> None:
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out",
                    str(cert), "-days", "2", "-subj", "/CN=other.test", "-addext", "subjectAltName=DNS:other.test"],
                   check=True, capture_output=True)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(cert, key)
    secure = _Server(tls=server_ctx)
    try:
        server.route("donor.test", "/robots.txt", status=301,
                     headers={"Location": secure.url("other.test", "/robots.txt", "https")})
        secure.route("other.test", "/robots.txt", status=301,
                     headers={"Location": server.url("second.test", "/robots.txt")})
        server.route("second.test", "/robots.txt", body=b"User-agent: *\n")
        fetcher = _fetcher(ssl_context=ssl.create_default_context(cafile=str(cert)))
        assert fetcher.fetch_page(server.url("donor.test", "/post"))["outcome"] == "robots_redirect_unfollowable"
        assert [s["host"] for s in server.seen] == ["donor.test"] and [s["host"] for s in secure.seen] == ["other.test"]
    finally:
        secure.close()

def test_the_budget_stops_a_robots_chain_mid_way(server: _Server, tmp_path: Path) -> None:
    _robots_chain(server, [("other.test", "/robots.txt"), ("second.test", "/robots.txt")])
    fetcher = _fetcher(limits=FetchLimits(max_requests=2, per_host_interval_s=0.0))
    summary = run_pilot([{"id": "a", "url_from": server.url("donor.test", "/post"), "targets": [TARGET]}],
                        tmp_path / "out", fetcher)
    assert summary["stopped_at_cap"] is True and summary["physical_requests"] == len(server.seen) == 2


def _fail_fsync_of(monkeypatch: pytest.MonkeyPatch, name: str, nth: int) -> None:
    seen, real = {"n": 0}, cf.os.fsync

    def fsync(fd: int) -> None:
        if os.readlink(f"/proc/self/fd/{fd}").endswith("/" + name):
            seen["n"] += 1
            if seen["n"] == nth:
                raise OSError(28, "No space left on device")
        real(fd)

    monkeypatch.setattr(cf.os, "fsync", fsync)


def test_a_journal_failure_stops_a_robots_chain_before_the_next_hop(server: _Server, tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    _robots_chain(server, [("other.test", "/robots.txt"), ("second.test", "/robots.txt")])
    _fail_fsync_of(monkeypatch, "requests.jsonl", 3)  # lines: robots sending, done, then the hop's sending
    summary = run_pilot([{"id": "a", "url_from": server.url("donor.test", "/post"), "targets": [TARGET]}],
                        tmp_path / "out", _fetcher())
    assert summary["record_write_failed"] is True
    assert summary["physical_requests"] == len(server.seen) == 1


# ---- redirects -----------------------------------------------------------------

def test_a_same_origin_redirect_is_followed_and_counted(server: _Server) -> None:
    server.route("donor.test", "/robots.txt", status=404)
    server.route("donor.test", "/old", status=301, headers={"Location": "/post"})
    server.route("donor.test", "/post", headers={"Content-Type": "text/html"}, body=PAGE_HTML)
    fetcher = _fetcher()
    result = fetcher.fetch_page(server.url("donor.test", "/old"))
    assert result["outcome"] == "fetched" and result["hops"] == 1
    assert result["final_url"].endswith("/post") and fetcher.budget.used == 3


@pytest.mark.parametrize(("location", "move"), [("http://other.test:{port}/post", "other_host"),
                                                ("http://donor.test:1/post", "other_port")])
def test_a_redirect_off_the_origin_is_recorded_not_followed(server: _Server, location: str, move: str) -> None:
    server.route("donor.test", "/robots.txt", status=404)
    server.route("donor.test", "/old", status=302, headers={"Location": location.format(port=server.port)})
    result = _fetcher().fetch_page(server.url("donor.test", "/old"))
    assert result == {"outcome": "redirect_not_followed", "move": move, "hops": 0}  # the default shape, unchanged
    tagged = _fetcher(record_redirects=True).fetch_page(server.url("donor.test", "/old"))
    assert tagged == {"outcome": "redirect_not_followed", "move": move, "redirect_class": move, "hops": 0}
    assert {s["host"] for s in server.seen} == {"donor.test"}


def test_a_token_bearing_redirect_is_never_followed_or_recorded(server: _Server, tmp_path: Path) -> None:
    server.route("donor.test", "/robots.txt", status=404)
    server.route("donor.test", "/old", status=302, headers={"Location": "/post?session=s3cr3t"})
    fetcher = _fetcher()
    run_pilot([{"id": "p1", "url_from": server.url("donor.test", "/old"), "targets": [TARGET]}],
              tmp_path / "out", fetcher)
    results = json.loads((tmp_path / "out" / "results.json").read_text())
    assert results["pages"][0]["outcome"] == "redirect_unsafe"
    assert "s3cr3t" not in (tmp_path / "out" / "requests.jsonl").read_text()
    assert "s3cr3t" not in json.dumps(results)


def test_redirect_chains_stop_after_three_hops(server: _Server) -> None:
    server.route("donor.test", "/robots.txt", status=404)
    for n in range(5):
        server.route("donor.test", f"/r{n}", status=307, headers={"Location": f"/r{n + 1}"})
    fetcher = _fetcher()
    result = fetcher.fetch_page(server.url("donor.test", "/r0"))
    assert result["outcome"] == "too_many_redirects" and result["hops"] == 3
    assert [s["path"] for s in server.seen] == ["/robots.txt", "/r0", "/r1", "/r2", "/r3"]


# ---- addresses -----------------------------------------------------------------

@pytest.mark.parametrize("host", ["private.test", "mixed.test"])
def test_a_host_with_any_refused_address_gets_no_request(server: _Server, host: str) -> None:
    fetcher = _fetcher()
    result = fetcher.fetch_page(server.url(host, "/post"))
    assert result["outcome"] == "address_refused" and fetcher.budget.used == 0 and server.seen == []


def test_each_redirect_hop_is_resolved_and_checked_again(server: _Server) -> None:
    server.route("donor.test", "/robots.txt", status=404)
    server.route("donor.test", "/old", status=302, headers={"Location": "/post"})
    server.route("donor.test", "/post", headers={"Content-Type": "text/html"}, body=PAGE_HTML)
    answers = iter([["127.0.0.1"], ["127.0.0.1"], ["10.0.0.9"]])  # rebinding after the first page request
    fetcher = Fetcher(FetchLimits(max_requests=10, per_host_interval_s=0.0), resolver=lambda *_: next(answers),
                      address_allowed=lambda a: a.is_loopback)
    result = fetcher.fetch_page(server.url("donor.test", "/old"))
    assert result["outcome"] == "address_refused" and [s["path"] for s in server.seen] == ["/robots.txt", "/old"]


def test_the_connection_goes_to_the_pinned_address_not_the_name(server: _Server,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    real = socket.create_connection
    targets: list[tuple[str, int]] = []

    def spy(address: tuple[str, int], *args: object, **kwargs: object) -> socket.socket:
        targets.append(address)
        return real(address, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", spy)
    _fetcher().fetch_page(_page_route(server))
    assert targets and all(host == "127.0.0.1" for host, _ in targets)
    assert {s["host"] for s in server.seen} == {"donor.test"}  # the Host header keeps the name


# ---- body limits ---------------------------------------------------------------

def test_a_body_over_the_cap_is_refused(server: _Server) -> None:
    limits = FetchLimits(max_requests=5, per_host_interval_s=0.0, max_body_bytes=1000)
    server.route("donor.test", "/robots.txt", status=404)
    server.route("donor.test", "/big", headers={"Content-Type": "text/html"}, body=b"x" * 5000)
    assert _fetcher(limits=limits).fetch_page(server.url("donor.test", "/big"))["outcome"] == "too_large"


def test_a_compressed_body_is_capped_on_its_decompressed_size(server: _Server) -> None:
    limits = FetchLimits(max_requests=5, per_host_interval_s=0.0, max_body_bytes=100_000)
    bomb = gzip.compress(b"<p>" + b"a" * 50_000_000)
    server.route("donor.test", "/robots.txt", status=404)
    server.route("donor.test", "/bomb", headers={"Content-Type": "text/html", "Content-Encoding": "gzip"}, body=bomb)
    assert len(bomb) < 100_000
    assert _fetcher(limits=limits).fetch_page(server.url("donor.test", "/bomb"))["outcome"] == "too_large"


def test_received_bytes_are_bounded_even_when_compression_expands(server: _Server) -> None:
    packed = gzip.compress(os.urandom(1000))  # incompressible: the compressed body is the longer one
    assert len(packed) > 1011
    limits = FetchLimits(max_requests=5, per_host_interval_s=0.0, max_body_bytes=1010)
    server.route("donor.test", "/robots.txt", status=404)
    server.route("donor.test", "/n", headers={"Content-Type": "text/html", "Content-Encoding": "gzip"}, body=packed)
    fetcher = _fetcher(limits=limits, body_ledger=cf.ByteLedger(10_000))
    assert fetcher.fetch_page(server.url("donor.test", "/n"))["outcome"] == "too_large"
    assert fetcher.requests[-1]["received_bytes"] == 1011  # cap + 1, the byte that shows the overrun, never more


# ---- the run's body ledger (opt-in) -------------------------------------------

def test_a_byte_ledger_reserves_whole_reads_and_takes_back_the_unused_part() -> None:
    ledger = cf.ByteLedger(100)
    assert ledger.reserve(60) and not ledger.reserve(41) and ledger.refused == 1
    ledger.settle(60, 25)
    assert (ledger.left, ledger.charged) == (75, 25)
    ledger.settle(0, 5)  # never more than was reserved
    assert (ledger.left, ledger.charged) == (75, 25)
    for bad in (-1, 1.5, True, "100"):
        with pytest.raises(ValueError):
            cf.ByteLedger(bad)  # type: ignore[arg-type]


def test_a_body_ledger_charges_what_each_read_used(server: _Server) -> None:
    robots = b"User-agent: *\nAllow: /\n"
    server.route("donor.test", "/robots.txt", headers={"Content-Type": "text/plain"}, body=robots)
    server.route("donor.test", "/x", headers={"Content-Type": "text/html"}, body=PAGE_HTML)
    ledger = cf.ByteLedger(10_000_000)
    fetcher = _fetcher(body_ledger=ledger)
    assert fetcher.fetch_page(server.url("donor.test", "/x"))["outcome"] == "fetched"
    assert ledger.charged == len(robots) + len(PAGE_HTML) and ledger.left == ledger.total - ledger.charged
    assert [r["received_bytes"] for r in fetcher.requests] == [len(robots), len(PAGE_HTML)]


def test_a_robots_read_the_ledger_cannot_cover_sends_no_page(server: _Server) -> None:
    server.route("donor.test", "/robots.txt", headers={"Content-Type": "text/plain"}, body=b"User-agent: *\nAllow: /\n")
    server.route("donor.test", "/x", headers={"Content-Type": "text/html"}, body=PAGE_HTML)
    ledger = cf.ByteLedger(1000)  # less than max_robots_bytes + 1: the read is not made
    fetcher = _fetcher(body_ledger=ledger)
    assert fetcher.fetch_page(server.url("donor.test", "/x"))["outcome"] == "robots_budget_exhausted"
    assert [s["path"] for s in server.seen] == ["/robots.txt"] and (ledger.refused, ledger.charged) == (1, 0)
    assert fetcher.requests[0]["outcome"] == "body_budget_exhausted" and fetcher.requests[0]["bytes"] == 0


def test_a_4xx_robots_needs_no_body_and_a_page_body_the_ledger_cannot_cover_is_not_read(server: _Server) -> None:
    server.route("donor.test", "/robots.txt", status=404, body=b"missing")
    server.route("donor.test", "/x", headers={"Content-Type": "text/html"}, body=PAGE_HTML)
    ledger = cf.ByteLedger(0)
    fetcher = _fetcher(body_ledger=ledger)
    assert fetcher.fetch_page(server.url("donor.test", "/x"))["outcome"] == "body_budget_exhausted"
    assert [s["path"] for s in server.seen] == ["/robots.txt", "/x"]  # 404 robots: allowed, as without a ledger
    assert (ledger.refused, ledger.charged) == (2, 0)


def test_without_a_ledger_records_are_as_before(server: _Server) -> None:
    _page_route(server)
    fetcher = _fetcher()
    assert fetcher.fetch_page(server.url("donor.test", "/post"))["outcome"] == "fetched"
    assert all("received_bytes" not in r for r in fetcher.requests)


class _CountingResponse:
    """A response body served from memory that counts every byte handed out by read1."""

    def __init__(self, body: bytes, encoding: str | None = None) -> None:
        self.body, self.at, self.encoding, self.length = body, 0, encoding, None
        self.handed = 0

    def getheader(self, name: str, default: Any = None) -> Any:
        return self.encoding if name == "Content-Encoding" and self.encoding else default

    def read1(self, size: int) -> bytes:
        piece = self.body[self.at:self.at + size]
        self.at += len(piece)
        self.handed += len(piece)
        return piece


class _Sink:
    def __init__(self) -> None:
        self.fed = 0

    def feed(self, part: bytes) -> bool:
        self.fed += len(part)
        return True


def test_a_streamed_body_takes_at_most_cap_plus_one_bytes_from_http_client() -> None:
    response, sink = _CountingResponse(b"x" * 300_000), _Sink()
    outcome, fed, received = _fetcher()._stream_body(response, 100_000, sink)
    assert outcome == "truncated" and fed == received == sink.fed == 100_000
    assert response.handed == 100_001  # the one byte that shows the overrun, never a whole 64 KiB read


def test_a_streamed_compressed_body_inflates_at_most_cap_plus_one_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    inflated: list[int] = []
    real = zlib.decompressobj

    class Counting:
        def __init__(self, *args: Any) -> None:
            self.inner = real(*args)

        def decompress(self, data: bytes, max_length: int = 0) -> bytes:
            out = self.inner.decompress(data, max_length)
            inflated.append(len(out))
            return out

        def __getattr__(self, name: str) -> Any:
            return getattr(self.inner, name)

    monkeypatch.setattr(cf.zlib, "decompressobj", Counting)
    response, sink = _CountingResponse(gzip.compress(b"\0" * 5_000_000), "gzip"), _Sink()
    outcome, fed, _received = _fetcher()._stream_body(response, 1_000, sink)
    assert outcome == "truncated" and fed == sink.fed == 1_000
    assert sum(inflated) <= 1_001  # not up to STREAM_STEP (1 MiB) past the cap


def test_without_a_ledger_an_incompressible_gzip_body_under_the_cap_is_fetched_as_before(server: _Server) -> None:
    packed = gzip.compress(os.urandom(1000))
    limits = FetchLimits(max_requests=5, per_host_interval_s=0.0, max_body_bytes=1010)
    server.route("donor.test", "/robots.txt", status=404)
    server.route("donor.test", "/n", headers={"Content-Type": "text/html", "Content-Encoding": "gzip"}, body=packed)
    assert len(packed) > 1011 and _fetcher(limits=limits).fetch_page(server.url("donor.test", "/n"))["outcome"] == \
        "fetched"


def test_a_ledger_refusal_is_not_kept_as_the_origin_s_robots_verdict(server: _Server) -> None:
    server.route("donor.test", "/robots.txt", headers={"Content-Type": "text/plain"}, body=b"User-agent: *\nAllow: /\n")
    server.route("donor.test", "/x", headers={"Content-Type": "text/html"}, body=PAGE_HTML)
    server.route("donor.test", "/y", headers={"Content-Type": "text/html"}, body=PAGE_HTML)
    ledger = cf.ByteLedger(1000)
    fetcher = _fetcher(body_ledger=ledger)
    assert fetcher.fetch_page(server.url("donor.test", "/x"))["outcome"] == "robots_budget_exhausted"
    ledger.left = 10_000_000  # the other workers' reservations came back
    assert fetcher.fetch_page(server.url("donor.test", "/y"))["outcome"] == "fetched"
    assert [s["path"] for s in server.seen] == ["/robots.txt", "/robots.txt", "/y"]


def test_a_read_that_raises_mid_body_keeps_its_whole_reservation_charged(server: _Server,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    server.route("donor.test", "/robots.txt", headers={"Content-Type": "text/plain"}, body=b"User-agent: *\n")
    ledger = cf.ByteLedger(10_000_000)
    fetcher = _fetcher(body_ledger=ledger)

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("connection reset mid-body")

    monkeypatch.setattr(fetcher, "_read_body", broken)
    assert fetcher.fetch_page(server.url("donor.test", "/x"))["outcome"] == "robots_unreachable"
    assert ledger.charged == fetcher.limits.max_robots_bytes + 1 and ledger.left == ledger.total - ledger.charged


def test_a_gzip_page_under_the_cap_is_decoded(server: _Server) -> None:
    server.route("donor.test", "/robots.txt", status=404)
    server.route("donor.test", "/gz", headers={"Content-Type": "text/html", "Content-Encoding": "gzip"},
                 body=gzip.compress(PAGE_HTML))
    assert _fetcher().fetch_page(server.url("donor.test", "/gz"))["body"] == PAGE_HTML


def test_an_unsupported_encoding_is_refused(server: _Server) -> None:
    server.route("donor.test", "/robots.txt", status=404)
    server.route("donor.test", "/br", headers={"Content-Type": "text/html", "Content-Encoding": "br"}, body=b"x")
    assert _fetcher().fetch_page(server.url("donor.test", "/br"))["outcome"] == "unsupported_encoding"


def test_only_html_is_kept(server: _Server) -> None:
    server.route("donor.test", "/robots.txt", status=404)
    server.route("donor.test", "/img", headers={"Content-Type": "image/png"}, body=b"\x89PNG")
    result = _fetcher().fetch_page(server.url("donor.test", "/img"))
    assert result == {"outcome": "not_html", "hops": 0}


def test_a_slow_trickle_hits_the_total_limit(server: _Server) -> None:
    limits = FetchLimits(max_requests=5, per_host_interval_s=0.0, total_s=0.6, read_gap_s=2.0)
    server.route("donor.test", "/robots.txt", status=404)
    server.route("donor.test", "/slow", headers={"Content-Type": "text/html"}, body=b"x" * 40, trickle=0.05)
    start = time.monotonic()
    result = _fetcher(limits=limits).fetch_page(server.url("donor.test", "/slow"))
    assert result["outcome"] == "total_timeout" and time.monotonic() - start < 3


def test_a_stalled_server_hits_the_read_gap_limit(server: _Server) -> None:
    limits = FetchLimits(max_requests=5, per_host_interval_s=0.0, read_gap_s=0.5)
    server.route("donor.test", "/robots.txt", status=404)
    server.route("donor.test", "/stall", headers={"Content-Type": "text/html"}, body=b"x", stall=2.0)
    assert _fetcher(limits=limits).fetch_page(server.url("donor.test", "/stall"))["outcome"] == "timeout"


# ---- blocking, budget and pacing -------------------------------------------------

@pytest.mark.parametrize("status", [401, 403, 429])
def test_a_blocking_answer_stops_all_requests_to_that_host(server: _Server, status: int) -> None:
    server.route("donor.test", "/robots.txt", status=404)
    server.route("donor.test", "/a", status=status)
    server.route("donor.test", "/b", headers={"Content-Type": "text/html"}, body=PAGE_HTML)
    fetcher = _fetcher()
    assert fetcher.fetch_page(server.url("donor.test", "/a"))["outcome"] == "blocked"
    assert fetcher.fetch_page(server.url("donor.test", "/b"))["outcome"] == "host_blocked"
    assert [s["path"] for s in server.seen] == ["/robots.txt", "/a"]


def test_the_request_cap_stops_the_run_and_matches_what_was_sent(server: _Server, tmp_path: Path) -> None:
    first = _page_route(server, "donor.test", "/p1")
    second = _page_route(server, "second.test", "/p2")
    fetcher = _fetcher(limits=FetchLimits(max_requests=3, per_host_interval_s=0.0))
    summary = run_pilot([{"id": "a", "url_from": first, "targets": [TARGET]},
                         {"id": "b", "url_from": second, "targets": [TARGET]},
                         {"id": "c", "url_from": first, "targets": [TARGET]}], tmp_path / "out", fetcher)
    assert summary["physical_requests"] == len(server.seen) == 3 and summary["stopped_at_cap"] is True
    assert summary["outcomes"] == {"fetched": 1, "not_run_budget": 2}


def test_requests_to_one_host_are_spaced(server: _Server) -> None:
    now = [100.0]
    waits: list[float] = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        now[0] += seconds

    fetcher = Fetcher(FetchLimits(max_requests=10, per_host_interval_s=5.0), resolver=lambda *_: ["127.0.0.1"],
                      address_allowed=lambda a: a.is_loopback, clock=lambda: now[0], sleep=sleep)
    fetcher.fetch_page(_page_route(server))
    assert waits == [5.0]  # robots then the page, on the same host


def test_a_page_without_a_usable_target_sends_nothing(server: _Server, tmp_path: Path) -> None:
    url = _page_route(server)
    summary = run_pilot([{"id": "a", "url_from": url, "targets": []},
                         {"id": "b", "url_from": url, "targets": ["https://client.example/p?token=x"]}],
                        tmp_path / "out", _fetcher())
    assert summary["outcomes"] == {"no_target": 2} and server.seen == []


# ---- retention -------------------------------------------------------------------

def test_a_run_keeps_html_hash_and_evidence_in_a_new_directory(server: _Server, tmp_path: Path) -> None:
    url = _page_route(server)
    out = tmp_path / "out"
    summary = run_pilot([{"id": "p1", "url_from": url, "targets": [TARGET]}], out, _fetcher())
    results = json.loads((out / "results.json").read_text())
    page = results["pages"][0]
    assert summary["outcomes"] == {"fetched": 1} and page["hypothesis"]["hypothesis"] == "crowd"
    assert (out / "pages" / "p1.html").read_bytes() == PAGE_HTML
    import hashlib

    assert page["sha256"] == hashlib.sha256(PAGE_HTML).hexdigest()
    log = [json.loads(line) for line in (out / "requests.jsonl").read_text().splitlines()]
    assert [(r["kind"], r["phase"]) for r in log] == [("robots", "sending"), ("robots", "done"),
                                                       ("page", "sending"), ("page", "done")]
    with pytest.raises(FileExistsError):
        run_pilot([], out, _fetcher())
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(FileExistsError):
        run_pilot([], empty, _fetcher())


def test_a_charset_from_the_header_reaches_the_extractor(server: _Server, tmp_path: Path) -> None:
    target = "https://client.example/услуги"
    body = f"<html><body><div class='comment'><a href='{target}'>x</a></div></body></html>".encode("cp1251")
    server.route("donor.test", "/robots.txt", status=404)
    server.route("donor.test", "/ru", headers={"Content-Type": "text/html; charset=windows-1251"}, body=body)
    run_pilot([{"id": "ru", "url_from": server.url("donor.test", "/ru"), "targets": [target]}],
              tmp_path / "out", _fetcher())
    page = json.loads((tmp_path / "out" / "results.json").read_text())["pages"][0]
    assert page["evidence"]["status"] == "found"


# ---- TLS -------------------------------------------------------------------------

@pytest.mark.skipif(shutil.which("openssl") is None, reason="needs the openssl command to make a test certificate")
def test_https_connects_to_the_pinned_address_with_sni_and_verification(tmp_path: Path) -> None:
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out",
                    str(cert), "-days", "2", "-subj", "/CN=donor.test", "-addext", "subjectAltName=DNS:donor.test"],
                   check=True, capture_output=True)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(cert, key)
    srv = _Server(tls=server_ctx)
    try:
        srv.route("donor.test", "/robots.txt", status=404)
        srv.route("donor.test", "/post", headers={"Content-Type": "text/html"}, body=PAGE_HTML)
        trusting = ssl.create_default_context(cafile=str(cert))
        fetcher = _fetcher(ssl_context=trusting)
        assert fetcher.fetch_page(srv.url("donor.test", "/post", "https"))["outcome"] == "fetched"
        untrusting = _fetcher()  # the system trust store does not know the test certificate
        assert untrusting.fetch_page(srv.url("donor.test", "/post", "https"))["outcome"] == "robots_unreachable"
    finally:
        srv.close()


# ---- plan only, no network ---------------------------------------------------------

# ---- review of 37f39c3 -----------------------------------------------------------

class _RawServer:
    """A loopback server that runs a raw callable on each accepted connection."""

    def __init__(self, behaviour: Any) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.connections = 0

        def serve() -> None:
            while True:
                try:
                    conn, _ = self.sock.accept()
                except OSError:
                    return
                self.connections += 1
                threading.Thread(target=self._run, args=(behaviour, conn), daemon=True).start()

        threading.Thread(target=serve, daemon=True).start()

    @staticmethod
    def _run(behaviour: Any, conn: socket.socket) -> None:
        try:
            behaviour(conn, conn.recv(65536))
        except OSError:
            pass
        finally:
            conn.close()

    def close(self) -> None:
        self.sock.close()


def _flood_continue(conn: socket.socket, _request: bytes) -> None:
    for _ in range(400):
        conn.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
        time.sleep(0.05)


def _drip_headers(conn: socket.socket, _request: bytes) -> None:
    conn.sendall(b"HTTP/1.1 200 OK\r\n")
    for _ in range(400):
        conn.sendall(b"X-A: b\r\n")
        time.sleep(0.05)


@pytest.mark.parametrize("behaviour", [_flood_continue, _drip_headers])
def test_the_total_limit_holds_while_headers_never_finish(behaviour: Any) -> None:
    raw = _RawServer(behaviour)
    try:
        limits = FetchLimits(max_requests=5, per_host_interval_s=0.0, total_s=1.0, read_gap_s=2.0)
        fetcher = _fetcher(limits=limits)
        start = time.monotonic()
        result = fetcher.fetch_page(f"http://donor.test:{raw.port}/p")
        assert time.monotonic() - start < 4
        assert result["outcome"] == "robots_unreachable"
        assert fetcher.requests[0]["outcome"] == "total_timeout"
    finally:
        raw.close()


def test_a_utf8_location_is_followed_as_its_percent_encoded_form() -> None:
    requested: list[bytes] = []

    def behaviour(conn: socket.socket, request: bytes) -> None:
        requested.append(request.split(b"\r\n", 1)[0])
        if request.startswith(b"GET /old "):
            conn.sendall("HTTP/1.1 301 Moved\r\nLocation: /\u0441\u0442\r\nContent-Length: 0\r\n\r\n".encode())
        else:
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: %d\r\n\r\n"
                         % len(PAGE_HTML) + PAGE_HTML)

    raw = _RawServer(behaviour)
    try:
        fetcher = _fetcher()
        fetcher._robots[("http", "donor.test", raw.port)] = "allowed_all"
        result = fetcher.fetch_page(f"http://donor.test:{raw.port}/old")
        assert result["outcome"] == "fetched" and result["hops"] == 1
        assert requested == [b"GET /old HTTP/1.1", b"GET /%D1%81%D1%82 HTTP/1.1"]
    finally:
        raw.close()


def test_a_robots_file_with_a_bom_is_read(server: _Server) -> None:
    server.route("donor.test", "/robots.txt", body=b"\xef\xbb\xbfUser-agent: *\nDisallow: /\n")
    server.route("donor.test", "/post", body=PAGE_HTML)
    assert _fetcher().fetch_page(server.url("donor.test", "/post"))["outcome"] == "robots_disallowed"


def test_one_page_failure_never_loses_the_log_or_the_other_pages(server: _Server, tmp_path: Path,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    first = _page_route(server, "donor.test", "/p1")
    second = _page_route(server, "second.test", "/p2")
    calls = {"n": 0}
    real = cf.extract_link_evidence

    def flaky(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("extractor failed")
        return real(*args, **kwargs)

    monkeypatch.setattr(cf, "extract_link_evidence", flaky)
    summary = run_pilot([{"id": "a", "url_from": first, "targets": [TARGET]},
                         {"id": "b", "url_from": second, "targets": [TARGET]}], tmp_path / "out", _fetcher())
    assert summary["outcomes"] == {"error": 1, "fetched": 1}
    log = (tmp_path / "out" / "requests.jsonl").read_text().splitlines()
    assert len([line for line in log if '"done"' in line]) == len(server.seen) == 4


def test_page_ids_are_checked_before_any_request(server: _Server, tmp_path: Path) -> None:
    url = _page_route(server)
    for pages in ([{"id": "a", "url_from": url, "targets": [TARGET]}] * 2,
                  [{"id": "../x", "url_from": url, "targets": [TARGET]}]):
        with pytest.raises(ValueError):
            run_pilot(pages, tmp_path / "out", _fetcher())
    assert server.seen == [] and not (tmp_path / "out").exists()


def test_a_robots_file_over_the_cap_is_read_up_to_the_cap(server: _Server) -> None:
    limits = FetchLimits(max_requests=5, per_host_interval_s=0.0, max_robots_bytes=100)
    server.route("donor.test", "/robots.txt", body=b"User-agent: *\nDisallow: /post\n" + b"#" * 5000)
    server.route("donor.test", "/post", body=PAGE_HTML)
    assert _fetcher(limits=limits).fetch_page(server.url("donor.test", "/post"))["outcome"] == "robots_disallowed"


def test_an_endless_tail_after_a_gzip_stream_is_unsupported_coding_at_its_first_byte() -> None:
    compressed = gzip.compress(PAGE_HTML)

    def behaviour(conn: socket.socket, request: bytes) -> None:
        if request.startswith(b"GET /robots.txt"):
            conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
            return
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Encoding: gzip\r\n\r\n" + compressed)
        for _ in range(200):  # an endless tail after the stream, until the client hangs up
            conn.sendall(b"\0" * 1024)
            time.sleep(0.02)

    raw = _RawServer(behaviour)
    try:
        limits = FetchLimits(max_requests=5, per_host_interval_s=0.0, total_s=3.0)
        start = time.monotonic()
        result = _fetcher(limits=limits).fetch_page(f"http://donor.test:{raw.port}/p")
        assert "body" not in result and result["outcome"] == "unsupported_coding" and time.monotonic() - start < 2
    finally:
        raw.close()


def test_a_page_is_requested_in_its_exact_form(server: _Server) -> None:
    _page_route(server)
    fetcher = _fetcher()
    result = fetcher.fetch_page(f"http://DONOR.test:{server.port}/p%6Fst")
    assert result["outcome"] == "fetched" and [s["path"] for s in server.seen] == ["/robots.txt", "/post"]


def test_data_after_a_gzip_stream_is_unsupported_coding_and_not_buffered(server: _Server) -> None:
    server.route("donor.test", "/robots.txt", status=404)
    server.route("donor.test", "/tail", headers={"Content-Type": "text/html", "Content-Encoding": "gzip"},
                 body=gzip.compress(PAGE_HTML) + b"\0" * 3_000_000)
    fetcher = _fetcher(body_ledger=cf.ByteLedger(100_000_000))
    result = fetcher.fetch_page(server.url("donor.test", "/tail"))
    assert "body" not in result and result["outcome"] == "unsupported_coding"
    assert fetcher.requests[-1]["bytes"] == 0 and fetcher.requests[-1]["received_bytes"] < 200_000


def test_a_gzip_stream_that_exactly_fills_its_transport_is_fetched(server: _Server) -> None:
    server.route("donor.test", "/robots.txt", status=404)
    server.route("donor.test", "/whole", headers={"Content-Type": "text/html", "Content-Encoding": "gzip"},
                 body=gzip.compress(PAGE_HTML))
    result = _fetcher().fetch_page(server.url("donor.test", "/whole"))
    assert result["outcome"] == "fetched" and result["body"] == PAGE_HTML


def test_a_deflate_page_is_decoded(server: _Server) -> None:
    server.route("donor.test", "/robots.txt", status=404)
    server.route("donor.test", "/df", headers={"Content-Type": "text/html", "Content-Encoding": "deflate"},
                 body=zlib.compress(PAGE_HTML))
    assert _fetcher().fetch_page(server.url("donor.test", "/df"))["body"] == PAGE_HTML


# ---- review of e939b9d -----------------------------------------------------------

def _stall_server() -> tuple[socket.socket, int, list[Any]]:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    held: list[Any] = []

    def accept() -> None:
        try:
            while True:
                held.append(listener.accept())  # accept, then never answer
        except OSError:
            return

    threading.Thread(target=accept, daemon=True).start()
    return listener, listener.getsockname()[1], held


def test_the_total_limit_holds_during_a_stalled_tls_handshake() -> None:
    listener, port, _held = _stall_server()
    try:
        limits = FetchLimits(max_requests=3, per_host_interval_s=0.0, total_s=1.0, read_gap_s=6.0)
        fetcher = _fetcher(limits=limits)
        start = time.monotonic()
        result = fetcher.fetch_page(f"https://donor.test:{port}/p")
        assert time.monotonic() - start < 3
        assert result["outcome"] == "robots_unreachable" and fetcher.requests[0]["outcome"] == "total_timeout"
    finally:
        listener.close()


@pytest.mark.skipif(shutil.which("openssl") is None, reason="needs the openssl command to make a test certificate")
def test_the_total_limit_holds_for_tls_headers_that_never_end(tmp_path: Path) -> None:
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out",
                    str(cert), "-days", "2", "-subj", "/CN=donor.test", "-addext", "subjectAltName=DNS:donor.test"],
                   check=True, capture_output=True)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(cert, key)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)

    def serve() -> None:
        try:
            conn, _ = listener.accept()
            tls = server_ctx.wrap_socket(conn, server_side=True)
            tls.recv(65536)
            tls.sendall(b"HTTP/1.1 200 OK\r\n")
            for _ in range(200):
                tls.sendall(b"X-A: b\r\n")
                time.sleep(0.05)
        except OSError:
            return

    threading.Thread(target=serve, daemon=True).start()
    try:
        limits = FetchLimits(max_requests=3, per_host_interval_s=0.0, total_s=1.0, read_gap_s=6.0)
        fetcher = _fetcher(limits=limits, ssl_context=ssl.create_default_context(cafile=str(cert)))
        start = time.monotonic()
        fetcher.fetch_page(f"https://donor.test:{listener.getsockname()[1]}/p")
        assert time.monotonic() - start < 3 and fetcher.requests[0]["outcome"] == "total_timeout"
    finally:
        listener.close()


def test_a_status_line_before_a_stall_is_not_trusted() -> None:
    def behaviour(conn: socket.socket, _request: bytes) -> None:
        conn.sendall(b"HTTP/1.1 301 Moved\r\nLocation: /next\r\n")
        time.sleep(3)

    raw = _RawServer(behaviour)
    try:
        limits = FetchLimits(max_requests=5, per_host_interval_s=0.0, total_s=1.0, read_gap_s=6.0)
        fetcher = _fetcher(limits=limits)
        fetcher._robots[("http", "donor.test", raw.port)] = "allowed_all"
        result = fetcher.fetch_page(f"http://donor.test:{raw.port}/old")
        assert result["outcome"] == "total_timeout" and raw.connections == 1
    finally:
        raw.close()


def test_a_truncated_robots_file_drops_its_cut_last_line(server: _Server) -> None:
    text = b"User-agent: *\nDisallow: /\nAllow: /public\n"
    cap = text.index(b"/public") + 1  # the cut would leave "Allow: /"
    limits = FetchLimits(max_requests=5, per_host_interval_s=0.0, max_robots_bytes=cap)
    server.route("donor.test", "/robots.txt", body=text)
    server.route("donor.test", "/x", headers={"Content-Type": "text/html"}, body=PAGE_HTML)
    assert _fetcher(limits=limits).fetch_page(server.url("donor.test", "/x"))["outcome"] == "robots_disallowed"


def test_a_robots_status_before_a_stall_is_not_trusted() -> None:
    def behaviour(conn: socket.socket, _request: bytes) -> None:
        conn.sendall(b"HTTP/1.1 404 Not Found\r\n")
        time.sleep(3)

    raw = _RawServer(behaviour)
    try:
        limits = FetchLimits(max_requests=5, per_host_interval_s=0.0, total_s=1.0, read_gap_s=6.0)
        result = _fetcher(limits=limits).fetch_page(f"http://donor.test:{raw.port}/p")
        assert result["outcome"] == "robots_unreachable" and raw.connections == 1
    finally:
        raw.close()


@pytest.mark.parametrize(("body", "outcome"), [
    (b"User-agent: *\rDisallow: /\rAllow: /public\r", "robots_disallowed"),   # CR-only lines are cut at a CR
    (b"User-agent: * Disallow: / " + b"x" * 200, "robots_unreachable"),          # no line break to cut at
])
def test_a_truncated_robots_file_is_cut_only_at_a_line_break(server: _Server, body: bytes, outcome: str) -> None:
    cap = body.index(b"/public") + 1 if b"/public" in body else 50
    limits = FetchLimits(max_requests=5, per_host_interval_s=0.0, max_robots_bytes=cap)
    server.route("donor.test", "/robots.txt", body=body)
    server.route("donor.test", "/x", headers={"Content-Type": "text/html"}, body=PAGE_HTML)
    assert _fetcher(limits=limits).fetch_page(server.url("donor.test", "/x"))["outcome"] == outcome


